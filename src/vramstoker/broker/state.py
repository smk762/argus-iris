"""The broker's view of every node: agent snapshots and adapter readings composed into residents and a ledger.

Observe-only: nothing here admits, evicts or warms. Leases are kept in :class:`~vramstoker.broker.leases.LeaseBook`,
which the broker ticks every second and whose changes go out on the same subscriber queues as node changes. :func:`compose_node` is pure so the accounting can be tested
without a network.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import structlog
from argus_cortex import utc_now

from vramstoker import agent_read, declared
from vramstoker.broker.adapters import Adapter, ServiceReading, build_adapter
from vramstoker.broker.adapters.base import unreachable
from vramstoker.broker.adapters.openai_server import SLEEP_ROUTES
from vramstoker.broker.config import BrokerConfig, NodeConfig, ServiceConfig, report_only
from vramstoker.broker.directory import Directory, own_container_id
from vramstoker.broker.leases import LeaseBook, LeaseRecord
from vramstoker.broker.policy import Policy, unenforce
from vramstoker.broker.registry import Registry
from vramstoker.broker.residency import Residency
from vramstoker.broker.resident_facts import no_unload
from vramstoker.models import (
    GpuProcess,
    NodeLedger,
    NodeSnapshot,
    NodeState,
    Resident,
    ResidentSource,
    ServiceState,
)

log = structlog.get_logger("vramstoker.broker")


class UnknownNode(LookupError):
    """A node the broker does not (or no longer) know: forgotten through the registry while an action ran."""

    def __init__(self, name: str) -> None:
        super().__init__(f"no node {name!r}: it was forgotten")


TICK_S = 1.0
WAKE_WAIT_S = 60.0  # the longest a lease reply waits for its server to wake; the wake itself runs on
Event = tuple[str, NodeState | LeaseRecord]  # ("node", state) or ("lease", record), as the SSE stream names them


def _min_idle(procs: list[GpuProcess]) -> float | None:
    return min((p.idle_s for p in procs), default=None)


def _service_residents(
    node: str, svc: ServiceConfig, reading: ServiceReading, procs: list[GpuProcess]
) -> list[Resident]:
    base_id = f"{node}/{svc.id}"
    proc_mb = sum(p.vram_mb for p in procs)
    if reading.busy:
        idle = None
    elif reading.idle_s is not None:
        idle = reading.idle_s  # the service knows when it last served a request
    else:
        idle = _min_idle(procs)
    if svc.adapter == "ollama" and reading.models:
        return [
            Resident(
                id=f"{base_id}/{m.name}",
                node=node,
                service=svc.id,
                source=ResidentSource.OLLAMA,
                model=m.name,
                vram_mb=m.vram_mb,
                idle_s=idle,  # per process: Ollama does not say which model ran last
                busy=reading.busy,
                expires_at=m.expires_at,
                detail=m.detail,
            )
            for m in reading.models
        ]
    if not procs:
        return []  # nothing on the GPU (or no container configured to match it by)
    return [
        Resident(
            id=base_id,
            node=node,
            service=svc.id,
            source=ResidentSource(svc.adapter),
            vram_mb=proc_mb,
            idle_s=idle,
            busy=reading.busy,
            detail={"pids": sorted(p.pid for p in procs), **reading.detail},
        )
    ]


def compose_node(
    name: str,
    cfg: NodeConfig,
    services: list[tuple[ServiceConfig, ServiceReading]],
    snapshot: NodeSnapshot | None,
    *,
    agent_error: str | None = None,
    last_seen=None,
) -> NodeState:
    state = NodeState(
        name=name,
        agent_url=cfg.agent_url,
        reachable=snapshot is not None,
        last_seen=last_seen,
        error=agent_error or (snapshot.nvml_error if snapshot else None),
        nvml_error=snapshot.nvml_error if snapshot else None,
        docker_error=snapshot.docker_error if snapshot else None,
    )
    state.services = [
        ServiceState(
            id=svc.id,
            node=name,
            adapter=svc.adapter,
            base_url=svc.base_url,
            up=r.up,
            error=r.error,
            queue_running=r.queue_running,
            queue_pending=r.queue_pending,
            available=r.available,
        )
        for svc, r in services
    ]
    if snapshot is None:
        # No agent: Ollama still says what it holds, so keep those; everything else needs the agent's numbers.
        for svc, r in services:
            if svc.adapter == "ollama":
                state.residents.extend(_service_residents(name, svc, r, []))
        return state

    state.host = snapshot.host
    state.gpu = next((g for g in snapshot.gpus if g.index == cfg.gpu), None)
    procs = [p for p in snapshot.processes if p.gpu == cfg.gpu]

    anon = {c.container: c.anon_mb for c in snapshot.containers}
    claimed: set[int] = set()
    managed_mb = 0
    for svc, reading in services:
        mine = [p for p in procs if svc.container and p.container == svc.container]
        claimed.update(p.pid for p in mine)
        residents = _service_residents(name, svc, reading, mine)
        if svc.container in anon:
            for r in residents:
                r.host_ram_mb = anon[svc.container]
        if svc.adapter == "ollama" and reading.models:
            # The runner processes can hold more than the models' share (CUDA context, KV cache): count the larger.
            managed_mb += max(sum(r.vram_mb for r in residents), sum(p.vram_mb for p in mine))
        else:
            managed_mb += sum(r.vram_mb for r in residents)
        state.residents.extend(residents)

    # GPU processes no configured service claims: observed tenants (Immich, the desktop, strays).
    groups: dict[str, list[GpuProcess]] = {}
    for p in procs:
        if p.pid not in claimed:
            groups.setdefault(p.service or p.container or f"pid-{p.pid}", []).append(p)
    for key, group in sorted(groups.items()):
        state.residents.append(
            Resident(
                id=f"{name}/{key}",
                node=name,
                service=key,
                source=ResidentSource.PROCESS,
                vram_mb=sum(p.vram_mb for p in group),
                idle_s=_min_idle(group),
                detail={"pids": sorted(p.pid for p in group), "container": group[0].container},
            )
        )

    if state.gpu:
        g = state.gpu
        resident_mb = sum(r.vram_mb for r in state.residents)
        state.ledger = NodeLedger(
            total_mb=g.total_mb,
            free_mb=g.free_mb,
            reserve_mb=cfg.reserve_mb,
            headroom_mb=cfg.headroom_mb,
            resident_mb=resident_mb,
            unattributed_mb=max(0, g.used_mb - resident_mb),
            # The design's inequality (managed residents + reserve + headroom <= total), and NVML free as well,
            # which catches whatever vramstoker does not know about.
            admissible_mb=max(
                0, min(g.free_mb - cfg.headroom_mb, g.total_mb - cfg.reserve_mb - cfg.headroom_mb - managed_mb)
            ),
        )
    return state


def room_for_services(
    state: NodeState,
    cfg: NodeConfig,
    services: list[ServiceConfig],
    held: dict[str, Resident],
    peaks: dict[str, int],
    pinned: set[str],
) -> list[ServiceState]:
    """Mark each service on *state* that cannot fit beside what admission can never free (#40); return those.

    *held* maps each such resident (pinned, a dropped pin awaiting restore included; a process vramstoker has no adapter
    for; what an unloaded service keeps) to it as it holds the most, and *pinned* names the pinned ones. A service's
    need is the larger of its ``warm_mb`` and the most vramstoker has seen it hold; an Ollama service's is its ``warm_mb``
    only (unset: none), since what it takes depends on the model. What the service holds itself counts toward its need, not against its room. Pure.
    """
    if state.ledger is None:
        return []
    led = state.ledger
    base = led.total_mb - cfg.reserve_mb - cfg.headroom_mb
    led.pinned_mb = sum(r.vram_mb for rid, r in held.items() if rid in pinned)
    led.held_mb = sum(r.vram_mb for r in held.values())
    led.room_mb = max(0, base - led.held_mb)
    by_id = {s.id: s for s in services}
    crowded: list[ServiceState] = []
    for st in state.services:
        svc = by_id.get(st.id)
        if svc is None:
            continue
        seen = None if svc.adapter == "ollama" else peaks.get(f"{state.name}/{svc.id}")
        # The larger of the two: a warm_mb that understates what the service really takes (a second model loaded,
        # say) must not hide that it no longer fits.
        st.need_mb = max(svc.warm_mb or 0, seen or 0) or None
        if not st.need_mb:
            continue
        st.room_mb = max(0, base - sum(r.vram_mb for r in held.values() if r.service != svc.id))
        st.crowded_out = st.need_mb > st.room_mb
        if st.crowded_out:
            crowded.append(st)
    return crowded


def _volatile_free(state: NodeState) -> dict:
    """A node's state without the fields that change every poll, to tell real changes from ticks."""
    data = state.model_dump(mode="json", exclude={"last_seen"})
    for r in data["residents"]:
        r.pop("idle_s", None)
        if r.get("policy"):
            r["policy"] = {k: v for k, v in r["policy"].items() if k not in ("idle_s", "due_in_s")}
    if data.get("host"):
        data["host"].pop("available_mb", None)
    if data.get("gpu"):
        data["gpu"].pop("util_pct", None)
        data["gpu"].pop("power_w", None)
    return data


class Broker:
    def __init__(
        self, config: BrokerConfig, *, client: httpx.AsyncClient | None = None, policy: Policy | None = None
    ) -> None:
        self.config = config
        self.policy = policy or Policy()
        if report_only():  # also for a config and policy that did not come through load_config/load_policy
            config.admission = "observe"
            unenforce(self.policy)
        # What a confirmed eviction left each resident holding. Until it grows past that (a model loaded again) the
        # resident counts as evicted: ComfyUI keeps a few hundred MB after /free and says nothing about its models.
        self.residuals: dict[str, int] = {}
        # The most VRAM each resident has been seen holding, so a manual warm can tell whether it would fit.
        self.peaks: dict[str, int] = {}
        # External services admission stopped for room (evict_by: stop) -> the lease it was for. Residency warms each
        # again once no lease is active on its node and the node can admit it; a manual or idle-kill stop is not here.
        self.stopped: dict[str, str] = {}
        self._waking: dict[str, asyncio.Task[None]] = {}  # service id -> the wake running for it (ADR-0031)
        self.residency = Residency(self, self.policy)
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(config.agent_timeout_s))
        # Tenants' manifests and announced agents (registry.py): loaded before anything reads config.nodes/services,
        # since registered nodes and services join those same collections.
        state_dir = declared.STATE_DIR.get() or config.state_dir
        self.registry = Registry(config, state_dir=Path(state_dir) if state_dir else None)
        self.registry.load()
        self.registry.reconcile()
        self._adapters = {s.id: build_adapter(s) for s in config.services}
        self._read_failures: dict[str, str] = {}  # service id -> the unexpected error last logged for it
        self.directory = Directory(config, self._client, self_id=own_container_id())
        self.directory.rebuild(self.registry.inventory)
        self.nodes: dict[str, NodeState] = {
            name: NodeState(name=name, agent_url=cfg.agent_url, reachable=False) for name, cfg in config.nodes.items()
        }
        self._last_seen: dict[str, object] = {}
        # Each poll is numbered when it starts. A poll_once round and a refresh() after an action can overlap; the
        # slower one must not write its older reading over the newer one (an evicted resident back, old free VRAM).
        self._poll_seq = 0
        self._applied_seq: dict[str, int] = {}  # node -> number of the poll its state came from
        self._over_warm: set[str] = set()  # residents warned for holding more than their service's warm_mb
        self._crowded: dict[str, set[str]] = {}  # node -> services flagged crowded out
        self._fingerprints: dict[str, dict] = {}
        self._subscribers: set[asyncio.Queue[Event]] = set()
        self.dropped_events = 0  # events a slow subscriber did not have room for; the newest is kept
        self.polls = 0
        self.leases = LeaseBook(
            config,
            lambda: self.nodes,
            on_change=lambda rec: self._publish(("lease", rec.model_copy())),
            evict=self._start_eviction,
            pinned=self.residency.protected,
            policy=self.policy,
        )
        for reg in self.registry.tenants.values():
            self.leases.register(reg.manifest)
        self._tasks: set[asyncio.Task] = set()

    async def aclose(self) -> None:
        await self._client.aclose()

    def _read_headers(self, name: str, agent_url: str | None = None) -> dict[str, str]:
        """The read token for node *name*'s agent (ADR-0024), sent only where the agent token may go (ADR-0015)."""
        if not self.registry.agent_token_allowed(name, agent_url):
            return {}
        token = declared.AGENT_READ_TOKEN.get()
        if not token and (agent_token := declared.named(self.config.agent_token_env)):
            token = agent_read.read_token(agent_token)
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def _fetch_snapshot(self, name: str, cfg: NodeConfig) -> tuple[NodeSnapshot | None, str | None]:
        try:
            headers = self._read_headers(name, cfg.agent_url)
            resp = await self._client.get(f"{cfg.agent_url}/snapshot", headers=headers)
            if resp.status_code == 401:
                how = (
                    f"the broker's {self.config.agent_token_env} is not this agent's"
                    if headers
                    else f"the broker sends it none: set {self.config.agent_token_env} on the broker, and for a node "
                    "added from Manage set VRAMSTOKER_BROKER_URL on the agent so it announces itself, and VRAMSTOKER_AGENT_URL "
                    "to exactly the address you added"
                )
                return None, f"the agent wants a token (401): {how}"
            resp.raise_for_status()
            return NodeSnapshot.model_validate(resp.json()), None
        except Exception as exc:  # noqa: BLE001 - HTTP, JSON and validation failures all mean "agent unusable"
            return None, f"{type(exc).__name__}: {exc}"[:300]

    async def _read_node(self, name: str, cfg: NodeConfig) -> tuple[NodeState, int]:
        """Poll a node, numbered before the first await so _apply can tell which of two overlapping polls is newer."""
        self._poll_seq += 1
        seq = self._poll_seq
        return await self._poll_node(name, cfg), seq

    async def _read_service(self, adapter: Adapter) -> ServiceReading:
        """One service's reading. Whatever its adapter raises is that service's reading, never the round's failure:
        poll_once gathers every node, so one raise here would leave all of them stale."""
        sid = adapter.service.id
        try:
            reading = await adapter.read(self._client)
        except Exception as exc:  # noqa: BLE001 - a bad port, an unencodable token, a body nested too deep
            while isinstance(exc, ExceptionGroup) and len(exc.exceptions) == 1:  # anyio wraps a port out of range
                exc = exc.exceptions[0]
            failed = unreachable(exc)
            if self._read_failures.get(sid) != failed.error:
                self._read_failures[sid] = failed.error or ""
                log.warning("service_read_failed", service=sid, error=failed.error)
            return failed
        self._read_failures.pop(sid, None)
        return reading

    async def _poll_node(self, name: str, cfg: NodeConfig) -> NodeState:
        services = self.config.services_on(name)
        snap_result, *readings = await asyncio.gather(
            self._fetch_snapshot(name, cfg), *(self._read_service(self._adapters[s.id]) for s in services)
        )
        snapshot, error = snap_result
        # It may have been forgotten or moved during the await: an old host's containers must not place services.
        if snapshot is not None and self._still_at(name, cfg.agent_url):
            self._last_seen[name] = utc_now()
            self.registry.observe(name, snapshot.inventory)
        return compose_node(
            name,
            cfg,
            list(zip(services, readings, strict=True)),
            snapshot,
            agent_error=error,
            last_seen=self._last_seen.get(name),
        )

    def _still_at(self, name: str, agent_url: str) -> bool:
        cfg = self.config.nodes.get(name)
        return cfg is not None and cfg.agent_url == agent_url

    def _apply(self, name: str, state: NodeState, seq: int | None = None) -> bool:
        """Take *state* as the node's current state; False when it was not taken. *seq* is the poll's number
        (_read_node): a poll that started before the one already applied is stale and dropped."""
        if not self._still_at(name, state.agent_url):
            return False  # forgotten or moved while this poll was in flight: do not bring it back
        if seq is not None:
            if seq < self._applied_seq.get(name, 0):
                log.debug("stale_poll_dropped", node=name, poll=seq, applied=self._applied_seq[name])
                return False
            self._applied_seq[name] = seq
        for r in state.residents:
            r.tenant = self.leases.tenant_of(r)
        self.residency.annotate(state)
        for r in state.residents:
            if r.vram_mb > self.peaks.get(r.id, 0):
                self.peaks[r.id] = r.vram_mb
                self._check_warm_mb(r)
            r.peak_mb = self.peaks.get(r.id)
        self._check_room(name, state)
        was = self.nodes.get(name)
        if was and was.reachable != state.reachable:
            log.info("agent_reachability", node=name, reachable=state.reachable, error=state.error)
        self.nodes[name] = state
        fingerprint = _volatile_free(state)
        if self._fingerprints.get(name) != fingerprint:
            self._fingerprints[name] = fingerprint
            self._publish(("node", state))
        return True

    def _check_warm_mb(self, r: Resident) -> None:
        """Warn, once per resident, when it holds more than its service's configured ``warm_mb``: the figure is out of
        date (a second model loaded, a bigger context), and the tenant manifest it came from likely is too."""
        if r.id in self._over_warm or r.id != f"{r.node}/{r.service}":
            return  # warned already, or an Ollama model: warm_mb is not one model's size
        svc = next((s for s in self.config.services_on(r.node) if s.id == r.service), None)
        if svc is None or svc.warm_mb is None or r.vram_mb <= svc.warm_mb:
            return
        self._over_warm.add(r.id)
        log.warning(
            "resident_over_warm_mb",
            resident=r.id,
            vram_mb=r.vram_mb,
            warm_mb=svc.warm_mb,
            model_state=r.detail.get("model_state"),
            container=svc.container,
        )

    def _held_on(self, state: NodeState) -> tuple[dict[str, Resident], set[str]]:
        """What admission can never free on *state*'s node, each resident as it holds the most, and which are pins.

        Pinned residents, and a pin that dropped out and residency will load again; a process with no adapter and no
        tenant (an NVR: a tenant's own process comes and goes with its work); an external service vramstoker may not stop;
        and the context an unloaded, CPU-parked or failed service keeps, which only a restart returns.
        """
        held: dict[str, Resident] = {}
        pinned: set[str] = set()
        stoppable = {s.id for s in self.config.services_on(state.name) if s.evict_by}
        for r in state.residents:
            if self.residency.pinned(r) or any(fnmatch.fnmatchcase(r.id, pat) for pat in self.config.pinned):
                pinned.add(r.id)
            elif not (
                (r.source == ResidentSource.PROCESS and r.tenant is None)
                or (no_unload(r) and r.service not in stoppable)
                or r.detail.get("model_state") in ("unloaded", "cpu", "error")
                or self.residency.evicted(r)
            ):
                continue
            held[r.id] = r
        for rid, memo in self.residency.pins.items():
            if memo.resident.node != state.name or not self.residency.pinned(memo.resident):
                continue
            pinned.add(rid)
            if rid not in held or memo.resident.vram_mb > held[rid].vram_mb:
                held[rid] = memo.resident
        return held, pinned

    def _check_room(self, name: str, state: NodeState) -> None:
        """Flag services that cannot fit beside what the node can never free (#40), logging when that changes."""
        if not state.reachable:
            return  # no ledger this poll: keep the last verdict rather than flap
        held, pinned = self._held_on(state)
        pending = {s.id for s in self.config.services_on(name) if s.pending}
        held |= {r.id: r for r in state.residents if r.service in pending}  # admission cannot free these either
        crowded = room_for_services(
            state, self.config.nodes[name], self.config.services_on(name), held, self.peaks, pinned
        )
        now = {st.id: st for st in crowded}
        was = self._crowded.get(name, set())
        for sid in now.keys() - was:
            st = now[sid]
            biggest = sorted(held.values(), key=lambda r: -r.vram_mb)[:4]
            log.warning(
                "service_crowded_out",
                node=name,
                service=sid,
                need_mb=st.need_mb,
                room_mb=st.room_mb,
                held_by={r.id: r.vram_mb for r in biggest if r.service != sid},
            )
        for sid in was - now.keys():
            log.info("service_crowded_out_cleared", node=name, service=sid)
        self._crowded[name] = set(now)

    def crowded(self) -> list[dict]:
        """Services that cannot fit beside what their node can never free (#40), for /health."""
        return [
            {"node": name, "service": st.id, "need_mb": st.need_mb, "room_mb": st.room_mb}
            for name, state in self.nodes.items()
            for st in state.services
            if st.crowded_out
        ]

    async def poll_once(self) -> None:
        names = list(self.config.nodes)
        readings = await asyncio.gather(*(self._read_node(n, self.config.nodes[n]) for n in names))
        for name, (state, seq) in zip(names, readings, strict=True):
            self._apply(name, state, seq)
        self.polls += 1
        if self.reconcile():
            # A registered service appeared or went with this poll's inventories: show it now, not a poll later.
            names = list(self.config.nodes)
            readings = await asyncio.gather(*(self._read_node(n, self.config.nodes[n]) for n in names))
            for name, (state, seq) in zip(names, readings, strict=True):
                self._apply(name, state, seq)

    def reconcile(self) -> bool:
        """Bring nodes, services and adapters in line with the registry (a registration, a lapse, an announced
        node, or a container that came or went). True when the services changed."""
        changed = self.registry.reconcile()
        self.directory.rebuild(self.registry.inventory)
        if changed:
            adapters = {}
            for s in self.config.services:
                old = self._adapters.get(s.id)
                adapters[s.id] = old if old is not None and old.service is s else build_adapter(s)
            self._adapters = adapters
        # A node whose agent URL changed (an operator edit) may be another machine: forget it like a removed one.
        moved = {
            n for n, cfg in self.config.nodes.items() if n in self.nodes and self.nodes[n].agent_url != cfg.agent_url
        }
        # A forgotten node may be announced again before this reconcile: it is in the registry's list, not in the gap.
        forgotten, self.registry.forgotten = self.registry.forgotten, {}
        for name in {*(set(self.nodes) - set(self.config.nodes)), *moved, *forgotten}:
            self.nodes.pop(name, None)
            self._fingerprints.pop(name, None)
            self._crowded.pop(name, None)
            self._last_seen.pop(name, None)
            self._applied_seq[name] = self._poll_seq + 1  # a poll already in flight read the old host: drop it
            self._forget_residents(name, forgotten.get(name, set()))
        for name, cfg in self.config.nodes.items():
            if name not in self.nodes:
                self.nodes[name] = NodeState(name=name, agent_url=cfg.agent_url, reachable=False)
        return changed

    def _forget_residents(self, node: str, gone: set[str] = frozenset()) -> None:
        """Drop what was learnt about a forgotten node's residents. A host announced again under that name may be
        another machine, with other cards and services: its peaks must not judge room, nor an old warning stay
        silenced, nor a stop it never made be undone by residency. ``gone`` is the forgotten node's service ids, which
        may already be back in the config if it was announced again before this reconcile."""
        prefix = f"{node}/"
        for ledger in (self.peaks, self.residuals):
            for rid in [rid for rid in ledger if rid.startswith(prefix)]:
                del ledger[rid]
        self._over_warm = {rid for rid in self._over_warm if not rid.startswith(prefix)}
        services = {s.id for s in self.config.services}
        here = {s.id for s in self.config.services_on(node)}  # a moved node's services are still configured
        for service_id in [sid for sid in self.stopped if sid in gone or sid in here or sid not in services]:
            del self.stopped[service_id]

    async def refresh(self, name: str) -> NodeState:
        """Poll one node now (after an action, to see its effect) and publish the change. Raises
        :class:`UnknownNode` for a node not (or no longer) in the config: forgotten while the action ran."""
        cfg = self.config.nodes.get(name)
        if cfg is None:
            raise UnknownNode(name)
        state, seq = await self._read_node(name, cfg)
        if not self._apply(name, state, seq):  # a poll that started later landed first: it is the newer state
            return self.nodes.get(name, state)
        return state

    async def run(self) -> None:
        await asyncio.gather(self._poll_loop(), self._tick_loop(), self._residency_loop(), self._directory_loop())

    async def _directory_loop(self) -> None:
        while True:
            try:
                await self.directory.probe()
            except Exception:  # noqa: BLE001 - a failed round must not stop the directory for good
                log.exception("directory_probe_failed")
            await asyncio.sleep(min(5.0, self.config.directory_health_s))

    async def _poll_loop(self) -> None:
        while True:
            try:
                await self.poll_once()
            except Exception:  # noqa: BLE001 - keep polling; the failure is logged
                log.exception("broker_poll_failed")
            await asyncio.sleep(self.config.poll_s)

    async def _residency_loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.residency_s)
            try:
                await self.residency.step()
            except Exception:  # noqa: BLE001 - a failed step must not stop residency for good
                log.exception("residency_step_failed")

    async def _tick_loop(self) -> None:
        while True:
            await asyncio.sleep(TICK_S)
            try:
                self.leases.tick()
            except Exception:  # noqa: BLE001 - a bad tick must not stop expiry for good
                log.exception("lease_tick_failed")

    def _start_eviction(self, lease_id: str, resident_ids: list[str]) -> None:
        task = asyncio.get_running_loop().create_task(self._evict_for(lease_id, resident_ids), name=f"evict-{lease_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _evict_for(self, lease_id: str, resident_ids: list[str]) -> None:
        """Admission's eviction plan, one resident at a time; then let the lease book serve its queue again."""
        from vramstoker.broker.actions import ActionError, evict_resident  # noqa: PLC0415 - actions imports this module

        failed: list[str] = []
        confirmed: list[str] = []  # what the plan did not reach (lease gone, task cancelled) is neither
        cancelled = False
        try:
            for i, rid in enumerate(resident_ids):
                rec = self.leases.leases.get(lease_id)
                if rec is None or rec.state != "queued":
                    break  # released, expired or refused meanwhile: evicting more would free memory for nobody
                try:
                    result = await evict_resident(self, rid, reason=f"admission: lease {lease_id}")
                except ActionError as exc:
                    log.warning("admission_evict_failed", lease=lease_id, resident=rid, error=str(exc))
                    failed.append(rid)
                except Exception:
                    # Not a refusal but a fault (transport, a bug): nothing says this resident or the rest of the
                    # plan was freed, so none of them may count as room. Nobody awaits this task: end it here.
                    log.exception("admission_evict_crashed", lease=lease_id, resident=rid)
                    failed.extend(resident_ids[i:])
                    break
                else:
                    if result.action == "stop" or result.route in SLEEP_ROUTES:
                        # Record even when unconfirmed: the stop/sleep call already went out, so residency must
                        # restart or wake it once room is free.
                        self.stopped[result.service] = lease_id
                    if not result.confirmed:
                        failed.append(rid)
                        continue
                    confirmed.append(rid)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if not cancelled:
                self.leases.evictions_done(lease_id, failed, confirmed)

    def _publish(self, event: Event) -> None:
        for queue in list(self._subscribers):
            if queue.full():
                # Drop the oldest so a slow subscriber still sees the latest lease or node event.
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
                self.dropped_events += 1
                log.warning("subscriber_event_dropped", dropped=self.dropped_events)
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(event)

    @contextlib.asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue[Event]]:
        queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=100)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    @property
    def client(self) -> httpx.AsyncClient:
        return self._client

    def adapter(self, service_id: str):
        return self._adapters[service_id]

    async def wake_for(self, rec: LeaseRecord, *, wait_s: float = WAKE_WAIT_S) -> None:
        """Before a caller is told its lease is granted: wake the vLLM or SGLang it was placed on, if vramstoker may put
        that server to sleep (``evict_by: sleep``, ADR-0031) and it may be asleep now.

        The wake runs as the broker's own task, so a caller that hangs up does not cut it short, and callers granted
        on the same server share it. A caller waits at most *wait_s*; a wake that fails or outlasts that is logged and
        the lease stands, as it would with the broker down (fail open). A report-only broker wakes nothing.
        """
        if rec.state != "granted" or report_only():
            return
        service_id = self.leases.service_of(rec.lease_id)
        svc = next((s for s in self.config.services if s.id == service_id), None)
        if svc is None or svc.evict_by != "sleep" or svc.pending:
            return
        task = self._waking.get(svc.id)
        if task is None:
            adapter = self._adapters.get(svc.id)
            state = self.nodes.get(svc.node)
            resident = next((r for r in state.residents if r.service == svc.id), None) if state else None
            asleep = resident.detail.get("model_state") if resident else None
            if adapter is None or not adapter.may_be_asleep(asleep):
                return
            task = asyncio.create_task(self._wake(svc))
            self._waking[svc.id] = task
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            task.add_done_callback(lambda _: self._waking.pop(svc.id, None))
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), wait_s)

    async def _wake(self, svc: ServiceConfig) -> None:
        from vramstoker.broker.actions import ActionError, wake_service  # noqa: PLC0415 - actions imports this module

        try:
            await wake_service(self, svc)
        except ActionError as exc:
            log.warning("lease_wake_failed", service=svc.id, node=svc.node, error=str(exc))
        except Exception:
            log.exception("lease_wake_crashed", service=svc.id, node=svc.node)

    def residents(self) -> list[Resident]:
        return [r for state in self.nodes.values() for r in state.residents]
