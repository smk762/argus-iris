"""vramstoker-agent's FastAPI app: a polled snapshot, Prometheus metrics, and allow-listed container actions.

Serves :9110: ``/snapshot``, ``/metrics``, ``/health`` and ``POST /containers/{name}/{start|stop|restart}``.
The agent token is ``VRAMSTOKER_AGENT_TOKEN``, or the one in the file ``VRAMSTOKER_AGENT_TOKEN_FILE`` names (ADR-0029).
Container actions need it and the agent's own ``VRAMSTOKER_AGENT_CONTAINERS`` allowlist.
``VRAMSTOKER_AGENT_MANAGE_LABEL`` opts this host in to also allowing containers labelled ``vramstoker.manage=true``.
``/snapshot``'s ``inventory`` (compose labels and published ports) is returned only to the broker→agent token
(the read token of :mod:`vramstoker.agent_read`, or ``VRAMSTOKER_AGENT_TOKEN`` itself). With no token set it is returned
only to a caller on this machine that asks over loopback (ADR-0027), and omitted for everyone else: Prometheus scrapes
``/metrics``, not the snapshot. Publish the port on a monitoring network or behind a loopback proxy. With ``VRAMSTOKER_BROKER_URL`` set the agent announces its node.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import os
import socket
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import structlog
from argus_cortex import utc_now
from argus_cortex.auth import check_bearer
from argus_cortex.service import DependencyCheck, install_health
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest
from prometheus_client.core import GaugeMetricFamily

import vramstoker
from vramstoker import agent_read, guards
from vramstoker.agent import procfs
from vramstoker.agent.docker import DEFAULT_SOCKET, MANAGE_LABEL, ContainerInfo, DockerClient, DockerError, label_true
from vramstoker.agent.nvml import NvmlSampler, Sample
from vramstoker.agent.tracker import ProcessTracker
from vramstoker.legacy import HEALTH_SERVICE, with_old_metric_names
from vramstoker.models import (
    SNAPSHOT_VERSION,
    ActionResult,
    ContainerAction,
    ContainerEntry,
    ContainerMemory,
    GpuProcess,
    NodeSnapshot,
)
from vramstoker.token_file import TokenFileRefused, read_token

log = structlog.get_logger("vramstoker.agent")


def _csv(raw: str) -> frozenset[str]:
    return frozenset(x.strip() for x in raw.split(",") if x.strip())


@dataclass
class AgentSettings:
    node: str = field(default_factory=socket.gethostname)
    poll_s: float = 5.0
    token: str | None = None  # broker→agent token; unset disables container actions
    containers: frozenset[str] = frozenset()  # containers the broker may start/stop/restart
    docker_socket: str = DEFAULT_SOCKET
    proc_root: Path = Path("/proc")
    cgroup_root: Path = Path("/sys/fs/cgroup")
    idle_util_pct: int = 5
    # Also let the broker act on containers that carry this label set to true (vramstoker.manage=true), as set in the
    # service's own compose file on this host. Off unless VRAMSTOKER_AGENT_MANAGE_LABEL is set: the label is the host's
    # decision, never the broker's or a manifest's.
    manage_label: str | None = None
    # Announce this node to the broker (POST /nodes, authenticated with the agent token), so a new GPU host needs no
    # broker config: VRAMSTOKER_BROKER_URL, plus VRAMSTOKER_AGENT_URL when the broker cannot reach the agent at the address it
    # sees the announcement come from.
    broker_url: str | None = None
    advertise_url: str | None = None
    port: int = 9110
    gpu: int = 0
    announce_s: float = 60.0

    def manages(self, name: str, labels: dict[str, str]) -> bool:
        return name in self.containers or (self.manage_label is not None and label_true(labels, self.manage_label))

    @classmethod
    def from_env(cls) -> AgentSettings:
        env = os.environ.get
        return cls(
            node=env("VRAMSTOKER_AGENT_NODE") or socket.gethostname(),
            poll_s=float(env("VRAMSTOKER_AGENT_POLL_S", "5")),
            token=(env("VRAMSTOKER_AGENT_TOKEN") or "").strip() or _token_from_file(env("VRAMSTOKER_AGENT_TOKEN_FILE")),
            containers=_csv(env("VRAMSTOKER_AGENT_CONTAINERS", "")),
            docker_socket=env("VRAMSTOKER_AGENT_DOCKER_SOCKET", DEFAULT_SOCKET),
            proc_root=Path(env("VRAMSTOKER_AGENT_PROC", "/proc")),
            cgroup_root=Path(env("VRAMSTOKER_AGENT_CGROUP_ROOT", "/sys/fs/cgroup")),
            idle_util_pct=int(env("VRAMSTOKER_AGENT_IDLE_UTIL_PCT", "5")),
            manage_label=_label_setting(env("VRAMSTOKER_AGENT_MANAGE_LABEL", "")),
            broker_url=(env("VRAMSTOKER_BROKER_URL") or "").rstrip("/") or None,
            advertise_url=(env("VRAMSTOKER_AGENT_URL") or "").rstrip("/") or None,
            port=int(env("VRAMSTOKER_AGENT_PORT", "9110")),
            gpu=int(env("VRAMSTOKER_AGENT_GPU", "0")),
        )


def _token_from_file(name: str | None) -> str | None:
    """The token in VRAMSTOKER_AGENT_TOKEN_FILE. Without a usable one the agent still samples, and says why it does no more."""
    if not name or not name.strip():
        return None
    try:
        token = read_token(Path(name.strip()))
    except TokenFileRefused as exc:
        log.warning("agent_token_file_refused", reason=str(exc))
        return None
    if token is None:
        log.warning("agent_token_file_missing", path=name.strip(), effect="no container actions, no announcement")
    return token


def _label_setting(raw: str) -> str | None:
    """VRAMSTOKER_AGENT_MANAGE_LABEL: unset/0/false -> off; 1/true -> vramstoker.manage; anything else is the label key."""
    raw = raw.strip()
    if raw.lower() in ("", "0", "false", "no", "off"):
        return None
    return MANAGE_LABEL if raw.lower() in ("1", "true", "yes", "on") else raw


class ContainerNotAllowed(PermissionError):
    """The container is neither allow-listed nor labelled for management on this agent."""


class Agent:
    """Owns the sampler, tracker and container lookups; :meth:`poll_once` produces a :class:`NodeSnapshot`."""

    def __init__(
        self,
        settings: AgentSettings,
        *,
        sample: Callable[[], Sample] | None = None,
        docker: DockerClient | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self._sampler = None if sample else NvmlSampler()
        self._sample = sample or self._sampler.sample  # type: ignore[union-attr]
        self.docker = docker or DockerClient(settings.docker_socket)
        self._clock = clock
        self.tracker = ProcessTracker(settings.idle_util_pct)
        self._containers: dict[str, ContainerInfo | None] = {}  # container id -> info (None: not found)
        self._pid_cgroup: dict[int, tuple[str | None, str | None]] = {}  # pid -> (container id, cgroup path)
        self.snapshot: NodeSnapshot | None = None
        self.last_poll_monotonic: float | None = None
        self.docker_error: str | None = None
        self._poll_docker_error: str | None = None  # this poll's, published to docker_error when it ends

    async def aclose(self) -> None:
        await self.docker.aclose()
        if self._sampler:
            self._sampler.close()

    async def _container(self, cid: str) -> ContainerInfo | None:
        # One Docker lookup per new container ID, cached, rather than `docker top` on every container per new PID.
        if cid not in self._containers:
            try:
                self._containers[cid] = await self.docker.inspect(cid)
            except DockerError as exc:
                self._poll_docker_error = str(exc)
                return None  # not cached: retry next poll
        return self._containers[cid]

    def _cgroup_of(self, pid: int) -> tuple[str | None, str | None]:
        # Re-read every poll: a PID reused by another process between samples must not keep the old container.
        text = procfs.read_cgroup(self.settings.proc_root, pid)
        if text:
            self._pid_cgroup[pid] = (procfs.container_id_from_cgroup(text), procfs.cgroup_v2_path(text))
            return self._pid_cgroup[pid]
        # A read that raced the process's start is retried next poll; keep the last good mapping meanwhile.
        return self._pid_cgroup.get(pid, (None, None))

    async def poll_once(self) -> NodeSnapshot:
        self._poll_docker_error = None
        sample = await asyncio.to_thread(self._sample)
        now, wall = self._clock(), utc_now()
        if sample.error:
            # Keep the trackers as they were: an NVML hiccup should not reset every process's idle time.
            tracked = []
            log.warning("nvml_sample_failed", error=sample.error)
        else:
            tracked = self.tracker.update(sample, now=now, wall=wall)

        if not sample.error:  # nor the caches: with no processes to go by, every lookup would be redone next poll
            for gone in set(self._pid_cgroup) - {t.pid for t in tracked}:
                del self._pid_cgroup[gone]

        processes: list[GpuProcess] = []
        cgroups: dict[str, str] = {}  # container name -> cgroup path, for anon memory
        for t in tracked:
            cid, cg_path = self._cgroup_of(t.pid)
            info = await self._container(cid) if cid else None
            if info and cg_path:
                cgroups.setdefault(info.name, cg_path)
            processes.append(
                GpuProcess(
                    pid=t.pid,
                    gpu=t.gpu,
                    vram_mb=t.vram_mb,
                    container=info.name if info else None,
                    container_id=cid,
                    service=info.service if info else None,
                    sm_util_pct=t.sm_util_pct,
                    first_seen=t.first_seen,
                    idle_s=round(t.idle_s(now), 1),
                )
            )
        if not sample.error:
            for stale in set(self._containers) - {p.container_id for p in processes if p.container_id}:
                del self._containers[stale]

        # Allow-listed containers matter even with nothing on the GPU (ComfyUI holding offloaded weights in RAM).
        for name in sorted(self.settings.containers - set(cgroups)):
            try:
                info = await self.docker.inspect(name)
            except DockerError as exc:
                self._poll_docker_error = str(exc)
                continue
            if info and info.running and info.pid:
                text = procfs.read_cgroup(self.settings.proc_root, info.pid)
                path = procfs.cgroup_v2_path(text) if text else None
                if path:
                    cgroups[name] = path

        inventory: list[ContainerEntry] | None = None
        try:
            inventory = [
                entry.model_copy(update={"managed": self.settings.manages(entry.name, labels)})
                for entry, labels in await self.docker.list()
            ]
        except DockerError as exc:
            self._poll_docker_error = str(exc)

        containers = []
        for name, path in sorted(cgroups.items()):
            anon = procfs.read_anon_mb(self.settings.cgroup_root, path)
            if anon is not None:
                containers.append(ContainerMemory(container=name, anon_mb=anon))

        self.snapshot = NodeSnapshot(
            node=self.settings.node,
            taken_at=wall,
            agent_version=vramstoker.__version__,
            gpus=sample.gpus,
            processes=processes,
            host=procfs.read_host_memory(self.settings.proc_root / "meminfo"),
            containers=containers,
            nvml_error=sample.error,
            docker_error=self._poll_docker_error,
            inventory=inventory,
        )
        self.last_poll_monotonic = now
        self.docker_error = self._poll_docker_error  # a Docker failure is reported only while it lasts
        return self.snapshot

    async def allowed(self, name: str) -> bool:
        """The broker may act on *name*: allow-listed, or labelled for it where the agent opted in to the label."""
        if name in self.settings.containers:
            return True
        if self.settings.manage_label is None:
            return False
        try:
            info = await self.docker.inspect(name)  # the label as it is now, not as the last poll saw it
        except DockerError:
            return False
        return info is not None and self.settings.manages(info.name, info.labels)

    async def announce(self, client: httpx.AsyncClient) -> bool:
        """Tell the broker this node exists (POST /nodes). False when the broker refused or could not be reached."""
        s = self.settings
        body = {"name": s.node, "agent_url": s.advertise_url, "port": s.port, "gpu": s.gpu}
        try:
            resp = await client.post(
                f"{s.broker_url}/nodes", json=body, headers={"Authorization": f"Bearer {s.token}"}, timeout=10.0
            )
        except httpx.HTTPError as exc:
            log.warning(
                "announce_failed", broker=s.broker_url, error=f"{type(exc).__name__}: {exc}"
            )  # a timeout has no text
            return False
        if resp.status_code >= 400:
            log.warning("announce_refused", broker=s.broker_url, status=resp.status_code, detail=resp.text[:200])
            return False
        return True

    async def act(self, name: str, action: ContainerAction) -> ActionResult:
        """Run *action* on *name*, which must pass :meth:`allowed` here, next to the Docker call, whoever the caller."""
        if not await self.allowed(name):
            raise ContainerNotAllowed(f"container {name!r} is not on this agent's allowlist")
        try:
            outcome = await self.docker.act(name, action)
        except DockerError as exc:
            log.warning("container_action_failed", container=name, action=action.value, error=str(exc))
            return ActionResult(container=name, action=action, ok=False, detail=str(exc))
        log.info("container_action", container=name, action=action.value, outcome=outcome)
        return ActionResult(container=name, action=action, ok=True, detail=outcome)


class _SnapshotCollector:
    def __init__(self, agent: Agent) -> None:
        self.agent = agent

    def collect(self):
        snap = self.agent.snapshot
        node = self.agent.settings.node
        total = GaugeMetricFamily("vramstoker_agent_gpu_vram_total_mb", "Total VRAM", labels=["node", "gpu"])
        free = GaugeMetricFamily("vramstoker_agent_gpu_vram_free_mb", "Free VRAM (NVML)", labels=["node", "gpu"])
        util = GaugeMetricFamily("vramstoker_agent_gpu_util_pct", "GPU utilisation", labels=["node", "gpu"])
        pvram = GaugeMetricFamily(
            "vramstoker_agent_process_vram_mb",
            "VRAM per process",
            labels=["node", "gpu", "service", "container", "pid"],
        )
        pidle = GaugeMetricFamily(
            "vramstoker_agent_process_idle_seconds",
            "Seconds since the process last changed VRAM or used the GPU",
            labels=["node", "gpu", "service", "container", "pid"],
        )
        ram = GaugeMetricFamily("vramstoker_agent_host_ram_available_mb", "Host MemAvailable", labels=["node"])
        anon = GaugeMetricFamily(
            "vramstoker_agent_container_anon_mb", "Container anonymous memory (cgroup)", labels=["node", "container"]
        )
        up = GaugeMetricFamily("vramstoker_agent_nvml_up", "1 when the last NVML sample succeeded", labels=["node"])
        if snap:
            up.add_metric([node], 0.0 if snap.nvml_error else 1.0)
            for g in snap.gpus:
                total.add_metric([node, str(g.index)], g.total_mb)
                free.add_metric([node, str(g.index)], g.free_mb)
                if g.util_pct is not None:
                    util.add_metric([node, str(g.index)], g.util_pct)
            for p in snap.processes:
                labels = [node, str(p.gpu), p.service or "", p.container or "", str(p.pid)]
                pvram.add_metric(labels, p.vram_mb)
                pidle.add_metric(labels, p.idle_s)
            if snap.host:
                ram.add_metric([node], snap.host.available_mb)
            for c in snap.containers:
                anon.add_metric([node, c.container], c.anon_mb)
        yield from with_old_metric_names((total, free, util, pvram, pidle, ram, anon, up))


def _is_loopback(host: str | None) -> bool:
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def _from_this_machine(request: Request) -> bool:
    """Whether a program on this machine asked for itself: connected from a loopback address, by a loopback name, with
    nothing saying it was forwarded. The name turns away a browser here whose page's DNS name was rebound to loopback."""
    if request.client is None or any(h in request.headers for h in ("forwarded", "x-forwarded-for", "x-real-ip")):
        return False
    try:
        name = urlsplit("//" + request.headers.get("host", "")).hostname
    except ValueError:
        return False
    return _is_loopback(request.client.host) and (name == "localhost" or _is_loopback(name))


def create_app(settings: AgentSettings | None = None, *, agent: Agent | None = None, poll: bool = True) -> FastAPI:
    settings = settings or (agent.settings if agent else AgentSettings.from_env())
    agent = agent or Agent(settings)
    registry = CollectorRegistry(auto_describe=False)
    registry.register(_SnapshotCollector(agent))

    async def _poller() -> None:
        while True:
            try:
                await agent.poll_once()
            except Exception:  # noqa: BLE001 - keep polling; the failure is logged
                log.exception("agent_poll_failed")
            await asyncio.sleep(settings.poll_s)

    async def _announcer() -> None:
        async with httpx.AsyncClient() as client:
            while True:
                try:
                    await agent.announce(client)
                except Exception:  # noqa: BLE001 - keep announcing; the failure is logged
                    log.exception("agent_announce_failed")
                await asyncio.sleep(settings.announce_s)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(_poller(), name="vramstoker-agent-poll") if poll else None
        announcing = bool(poll and settings.broker_url and settings.token)
        announcer = asyncio.create_task(_announcer(), name="vramstoker-agent-announce") if announcing else None
        log.info(
            "agent_started",
            node=settings.node,
            poll_s=settings.poll_s,
            actions="enabled"
            if settings.token
            else "disabled (no VRAMSTOKER_AGENT_TOKEN or VRAMSTOKER_AGENT_TOKEN_FILE)",
            containers=sorted(settings.containers),
            manage_label=settings.manage_label,
            broker=settings.broker_url if announcing else None,
        )
        try:
            yield
        finally:
            try:
                running = [t for t in (task, announcer) if t]
                for t in running:
                    t.cancel()
                for t, res in zip(running, await asyncio.gather(*running, return_exceptions=True), strict=True):
                    if isinstance(res, Exception):  # CancelledError is not one
                        log.error("agent_task_failed", task=t.get_name(), error=repr(res))
            finally:
                await agent.aclose()

    app = FastAPI(
        title="vramstoker-agent",
        version=vramstoker.__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    guards.install(app)
    app.state.agent = agent

    @app.get("/snapshot", response_model=NodeSnapshot)
    async def snapshot(request: Request, authorization: str | None = Header(default=None)) -> NodeSnapshot:
        # Inventory and published ports are a map of the host. They leave only with the broker→agent token.
        # With no token configured there is nothing to present, so they go only to a caller on this machine, which is
        # how a one-machine install's broker reads them (ADR-0027). /metrics stays open: a scrape needs no snapshot.
        authorized = bool(settings.token) and (
            check_bearer(authorization, agent_read.read_token(settings.token))
            or check_bearer(authorization, settings.token)
        )
        if settings.token and not authorized:
            raise HTTPException(401, "bad or missing bearer token", headers={"WWW-Authenticate": "Bearer"})
        if agent.snapshot is None:
            raise HTTPException(503, "no sample yet")
        if not authorized and not _from_this_machine(request):
            return agent.snapshot.model_copy(update={"inventory": None})
        return agent.snapshot

    # /health is argus-cortex's ServiceHealth, with the agent's own fields beside it. `status` keeps its meaning:
    # degraded until the first sample and while NVML fails (read from the last poll, so never cached), never 503.
    async def nvml_sampled() -> DependencyCheck:
        snap = agent.snapshot
        if snap is None:
            return DependencyCheck(ok=False, detail="no sample yet")
        return DependencyCheck(ok=not snap.nvml_error, detail="NVML error" if snap.nvml_error else None)

    def own_health() -> dict:
        snap = agent.snapshot
        age = None if agent.last_poll_monotonic is None else round(time.monotonic() - agent.last_poll_monotonic, 1)
        return {
            "node": settings.node,
            "last_poll_age_s": age,
            "nvml_error": snap.nvml_error if snap else None,
            "docker_error": agent.docker_error,
            "actions_enabled": bool(settings.token),
        }

    install_health(
        app,
        service=HEALTH_SERVICE,
        version=vramstoker.__version__,
        wire={"snapshot_version": SNAPSHOT_VERSION},
        checks={"nvml": nvml_sampled},
        extra=own_health,
        check_ttl_s=0,
    )

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    @app.post("/containers/{name}/{action}", response_model=ActionResult)
    async def container_action(
        name: str, action: ContainerAction, authorization: str | None = Header(default=None)
    ) -> ActionResult:
        if not settings.token:
            raise HTTPException(
                403,
                "container actions are disabled: no agent token (VRAMSTOKER_AGENT_TOKEN or VRAMSTOKER_AGENT_TOKEN_FILE)",
            )
        scheme, _, presented = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(presented.encode(), settings.token.encode()):
            raise HTTPException(401, "bad or missing bearer token", headers={"WWW-Authenticate": "Bearer"})
        try:
            result = await agent.act(name, action)
        except ContainerNotAllowed as exc:
            raise HTTPException(403, str(exc)) from exc
        if not result.ok:
            raise HTTPException(502, result.detail or "docker action failed")
        return result

    return app
