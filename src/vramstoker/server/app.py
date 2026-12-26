"""The broker's FastAPI app: node state, residents, leases, an SSE change stream and Prometheus metrics.

Serve with ``vramstoker serve`` or ``uvicorn --factory vramstoker.server.app:create_app``. The lease routes are
DESIGN.md's "API (v1)" with argus-cortex's wire models; admission is :mod:`vramstoker.broker.leases`' (``observe``
or ``enforce``). Every write passes the shared WriteGuard and needs ``Authorization: Bearer $ARGUS_GPU_BROKER_TOKEN``
(``check_caller``), or the operator token on ``/operator`` and ``DELETE /nodes/{name}`` (``check_operator``); with
that token unset the broker refuses them (ADR-0013). Test the lease routes with argus-cortex's
own ``BrokerCoordinator`` over ``httpx.ASGITransport``.

``/health`` is argus-cortex's ``install_health``: ``ServiceHealth`` plus the broker's own fields through ``extra`` (the
agent's is the same). Add a field there, never rename one.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Container, Iterable
from pathlib import Path
from typing import Literal

import httpx
import structlog
from argus_cortex.auth import check_bearer
from argus_cortex.gpu_wire import (
    LEASE_VERSION,
    RESIDENT_VERSION,
    TENANT_VERSION,
    Heartbeat,
    HeartbeatReply,
    LeaseRelease,
    LeaseRequest,
    LeaseStatus,
    TenantManifest,
)
from argus_cortex.server import Refuse, WriteGuard, cross_site_refuse
from argus_cortex.service import DIRECTORY_VERSION, DependencyCheck, DirectoryEntry, PeerLookup, install_health
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from pydantic import BaseModel, Field, ValidationError

import vramstoker
from vramstoker import declared, guards
from vramstoker.bench import BenchHost, BenchRequest, BenchView, run_bench
from vramstoker.bench import targets as bench_targets
from vramstoker.broker.actions import ActionError, EvictMode, EvictResult, WarmResult, evict_resident, warm_service
from vramstoker.broker.advertise import Advertisement, Advertiser, is_loopback
from vramstoker.broker.caller_token import NoAgentToken, ensure_caller_token, pairing_token
from vramstoker.broker.config import (
    BrokerConfig,
    NodeConfig,
    OperatorService,
    ingress,
    load_config,
    pairing_url,
    report_only,
)
from vramstoker.broker.leases import LeaseBook, LeaseConflict, LeaseRecord
from vramstoker.broker.policy import Policy, load_policy
from vramstoker.broker.probe import ProbeResult, probe
from vramstoker.broker.registry import NODE_NAME, NodeConflict, OperatorConflict, RegistrationError
from vramstoker.broker.state import Broker
from vramstoker.legacy import HEALTH_SERVICE, with_old_metric_names
from vramstoker.models import NodeState, Resident
from vramstoker.read_surface import READ_SURFACE_VERSION, StreamReady
from vramstoker.read_surface import LeaseRecord as ListedLease

log = structlog.get_logger("vramstoker.server")

SSE_KEEPALIVE_S = 15.0
MAX_WAIT_S = 60.0  # longest a GET /leases/{id} is held; the client asks for 20 s
UI_DIR = Path(__file__).resolve().parent.parent / "ui"


class NodeApproval(BaseModel):
    """An operator's approval of an announced node: for the agent URL they saw, not whichever holds the name now."""

    agent_url: str


class TenantApproval(BaseModel):
    """An operator's approval of a tenant's services: the ids ``GET /registry`` showed them (ADR-0025)."""

    approvals: list[str] = Field(min_length=1, max_length=200)


class NodeAnnouncement(BaseModel):
    """An agent's ``POST /nodes``: its node name, and where the broker reaches it (else the address it called from)."""

    name: str = Field(max_length=63)
    agent_url: str | None = Field(None, max_length=300)
    port: int = Field(9110, ge=1, le=65535)
    gpu: int = Field(0, ge=0, le=63)


class _BrokerCollector:
    def __init__(self, broker: Broker) -> None:
        self.broker = broker

    def collect(self):
        up = GaugeMetricFamily("vramstoker_agent_up", "1 when the node's agent answered the last poll", labels=["node"])
        total = GaugeMetricFamily("vramstoker_node_vram_total_mb", "Total VRAM", labels=["node"])
        free = GaugeMetricFamily("vramstoker_node_vram_free_mb", "Free VRAM (NVML)", labels=["node"])
        admissible = GaugeMetricFamily(
            "vramstoker_node_vram_admissible_mb", "VRAM a new lease could get without evicting", labels=["node"]
        )
        unattributed = GaugeMetricFamily(
            "vramstoker_node_vram_unattributed_mb", "Used VRAM no resident accounts for", labels=["node"]
        )
        ram = GaugeMetricFamily("vramstoker_node_host_ram_available_mb", "Host MemAvailable", labels=["node"])
        rlabels = ["node", "resident", "service", "source", "model"]
        rvram = GaugeMetricFamily("vramstoker_resident_vram_mb", "VRAM held by a resident", labels=rlabels)
        ridle = GaugeMetricFamily(
            "vramstoker_resident_idle_seconds", "Seconds since the resident was last busy", labels=rlabels
        )
        svc_up = GaugeMetricFamily(
            "vramstoker_service_up", "1 when the service's adapter read succeeded", labels=["node", "service"]
        )
        queue = GaugeMetricFamily(
            "vramstoker_service_queue", "Service queue depth", labels=["node", "service", "state"]
        )
        pinned = GaugeMetricFamily("vramstoker_node_vram_pinned_mb", "VRAM held by pinned residents", labels=["node"])
        held = GaugeMetricFamily(
            "vramstoker_node_vram_held_mb",
            "VRAM admission can never free: pins, unmanaged processes, residues",
            labels=["node"],
        )
        crowded = GaugeMetricFamily(
            "vramstoker_service_crowded_out",
            "1 when what the node can never free leaves less room than the service needs",
            labels=["node", "service"],
        )
        for state in self.broker.nodes.values():
            up.add_metric([state.name], 1.0 if state.reachable else 0.0)
            if state.ledger:
                total.add_metric([state.name], state.ledger.total_mb)
                free.add_metric([state.name], state.ledger.free_mb)
                admissible.add_metric([state.name], state.ledger.admissible_mb)
                unattributed.add_metric([state.name], state.ledger.unattributed_mb)
                pinned.add_metric([state.name], state.ledger.pinned_mb)
                held.add_metric([state.name], state.ledger.held_mb)
            if state.host:
                ram.add_metric([state.name], state.host.available_mb)
            for r in state.residents:
                labels = [r.node, r.id, r.service, r.source.value, r.model or ""]
                rvram.add_metric(labels, r.vram_mb)
                if r.idle_s is not None:
                    ridle.add_metric(labels, r.idle_s)
            for s in state.services:
                svc_up.add_metric([s.node, s.id], 1.0 if s.up else 0.0)
                if s.need_mb:
                    crowded.add_metric([s.node, s.id], 1.0 if s.crowded_out else 0.0)
                if s.queue_running is not None:
                    queue.add_metric([s.node, s.id, "running"], s.queue_running)
                if s.queue_pending is not None:
                    queue.add_metric([s.node, s.id, "pending"], s.queue_pending)
        llabels = ["node", "tenant", "kind", "state"]
        leases = GaugeMetricFamily("vramstoker_leases", "Leases queued or granted now", labels=llabels)
        lease_mb = GaugeMetricFamily(
            "vramstoker_lease_vram_mb", "VRAM declared by leases queued or granted now", labels=llabels
        )
        unfit = GaugeMetricFamily(
            "vramstoker_leases_over_admissible",
            "Granted leases that admission would not have granted (observe-only)",
            labels=["node", "tenant", "kind"],
        )
        stalled = GaugeMetricFamily(
            "vramstoker_leases_stalled",
            "Granted leases still heartbeating with no GPU activity for lease_stall_s",
            labels=["node", "tenant", "kind"],
        )
        stuck: dict[tuple[str, ...], int] = {}
        count: dict[tuple[str, ...], int] = {}
        mb: dict[tuple[str, ...], int] = {}
        over: dict[tuple[str, ...], int] = {}
        for rec in self.broker.leases.active():
            key = (rec.node or "", rec.tenant, rec.kind, rec.state)
            count[key] = count.get(key, 0) + 1
            mb[key] = mb.get(key, 0) + rec.vram_mb
            if rec.fits is False:
                over[key[:3]] = over.get(key[:3], 0) + 1
            if rec.stalled_at is not None:
                stuck[key[:3]] = stuck.get(key[:3], 0) + 1
        for key, n in count.items():
            leases.add_metric(list(key), n)
            lease_mb.add_metric(list(key), mb[key])
        for key, n in over.items():
            unfit.add_metric(list(key), n)
        for key, n in stuck.items():
            stalled.add_metric(list(key), n)
        ended = CounterMetricFamily(
            "vramstoker_leases_ended",
            "Leases ended, by how: ok, failed, oom, cancelled, expired, refused, reclaimed, preempted",
            labels=["tenant", "kind", "how"],
        )
        for (tenant, kind, how), n in self.broker.leases.ended.items():
            ended.add_metric([tenant, kind, how], n)
        evictions = CounterMetricFamily(
            "vramstoker_admission_evictions",
            "Residents admission evicted, by whether NVML confirmed it",
            labels=["node", "outcome"],
        )
        for (node, outcome), n in self.broker.leases.evictions.items():
            evictions.add_metric([node, outcome], n)
        preemptions = CounterMetricFamily(
            "vramstoker_lease_preemptions",
            "Leases asked to yield to a higher class (asked), or that would have been (would_ask)",
            labels=["node", "outcome"],
        )
        for (node, outcome), n in self.broker.leases.preemptions.items():
            preemptions.add_metric([node, outcome], n)
        residency = CounterMetricFamily(
            "vramstoker_residency_actions",
            "Policy actions taken: pin, extend, evict, restart",
            labels=["node", "action", "outcome"],
        )
        for (node, action, outcome), n in self.broker.residency.actions.items():
            residency.add_metric([node, action, outcome], n)
        tenants = GaugeMetricFamily("vramstoker_tenants", "Tenants that registered a manifest")
        tenants.add_metric([], len(self.broker.leases.tenants))
        node = (up, total, free, admissible, unattributed, ram, pinned, held, rvram, ridle, svc_up, queue, crowded)
        lease = (leases, lease_mb, unfit, stalled, ended, evictions, preemptions, residency, tenants)
        yield from with_old_metric_names(node + lease)


class ProbeRequest(BaseModel):
    """``POST /operator/probe``: the URL to try from the broker, e.g. a service's base_url plus its health_path."""

    url: str = Field(max_length=2000)
    timeout_s: float = Field(3.0, gt=0, le=10)


class PairingReply(BaseModel):
    """``POST /operator/pairing``: the agent token this broker generated, or null for one set by hand."""

    source: Literal["generated", "environment"]
    token: str | None


def listed(book: LeaseBook, recs: Iterable[LeaseRecord]) -> list[ListedLease]:
    """*recs* as the read routes send them, each queued one with its place in the queue now."""
    positions = book.positions()
    return [ListedLease(**dict(r), position=positions.get(r.lease_id) if r.state == "queued" else None) for r in recs]


async def event_stream(
    broker: Broker, ready: StreamReady, disconnected: Callable[[], Awaitable[bool]]
) -> AsyncIterator[str]:
    """``GET /events``: the current state, a ``ready`` that ends that replay, then each change (ReadEvents)."""
    sent: dict[str, int | None] = {}  # queued lease id -> the position this stream last sent for it

    def lease_events(recs: Iterable[LeaseRecord]) -> list[str]:
        out = []
        for rec in listed(broker.leases, recs):
            if rec.state == "queued":
                sent[rec.lease_id] = rec.position
            else:
                sent.pop(rec.lease_id, None)
            out.append(f"event: lease\ndata: {rec.model_dump_json()}\n\n")
        return out

    def moved() -> list[str]:
        """One lease changes another's place, and waiting does too, with no change to the lease that moved: send it
        again. Looked at after every event and keepalive, so it is at most SSE_KEEPALIVE_S late."""
        positions = broker.leases.positions()
        stale = [i for i, p in positions.items() if i in sent and sent[i] != p]
        return lease_events([broker.leases.leases[i] for i in stale])

    async with broker.subscribe() as queue:
        # Current state first, so a fresh page needs no separate fetch.
        for state in list(broker.nodes.values()):
            yield f"event: node\ndata: {state.model_dump_json()}\n\n"
        for chunk in lease_events(broker.leases.active()):
            yield chunk
        yield f"event: ready\ndata: {ready.model_dump_json()}\n\n"
        while not await disconnected():
            try:
                kind, item = await asyncio.wait_for(queue.get(), SSE_KEEPALIVE_S)
            except TimeoutError:
                yield ": keepalive\n\n"
            else:
                if kind == "lease":
                    for chunk in lease_events([item]):
                        yield chunk
                else:
                    yield f"event: {kind}\ndata: {item.model_dump_json()}\n\n"
            for chunk in moved():
                yield chunk


def _from_loopback(request: Request) -> bool:
    """Whether the caller is on the broker's own loopback, so a 127.0.0.1 URL means the same machine to both."""
    return is_loopback(request.client.host) if request.client else False


def same_host_allowed(refuse: Refuse) -> Refuse:
    """*refuse*, but a write whose ``Origin`` is the host the browser sent it to always passes (``VRAMSTOKER_INGRESS``).

    cortex's guard accepts that only for an IP literal or ``localhost``: under DNS rebinding a hostile page is
    same-host too. Behind Home Assistant's ingress the host is whatever the user calls Home Assistant
    (``homeassistant.local``, a remote-access domain), which no config can list ahead of time. Rebinding gains
    nothing here: every write route needs a bearer token (ADR-0013, ADR-0015), a rebound page has none, and only the
    add-on's proxy adds one. ``X-Forwarded-Host`` counts as the host, for a reverse proxy in front of Home Assistant
    that rewrites ``Host``. A write from any other origin is refused as before.
    """

    def _refuse(scope, headers) -> str | None:  # noqa: ANN001
        origin = headers.get("origin")
        if origin is not None:
            sent_to = origin.partition("://")[2].lower()
            hosts = {h.strip().lower() for h in (headers.get("host"), headers.get("x-forwarded-host")) if h}
            if sent_to and sent_to in hosts:
                return None
        return refuse(scope, headers)

    return _refuse


def create_app(
    config: BrokerConfig | None = None,
    *,
    broker: Broker | None = None,
    poll: bool = True,
    policy: Policy | None = None,
    advertise: Advertisement | None = None,
) -> FastAPI:
    if broker is None:
        broker = Broker(config or load_config(), policy=policy if policy is not None else load_policy())
    config = broker.config
    ensure_caller_token(config)  # only with VRAMSTOKER_GENERATE_CALLER_TOKEN=1 and no token set (ADR-0014)
    registry = CollectorRegistry(auto_describe=False)
    registry.register(_BrokerCollector(broker))
    bench = BenchHost()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(broker.run(), name="vramstoker-broker-poll") if poll else None
        log.info("broker_started", nodes=sorted(config.nodes), services=[s.id for s in config.services])
        advertiser = Advertiser(advertise) if advertise else None  # zeroconf, only when serve was asked to (#157)
        try:
            if advertiser:
                await advertiser.start()
            yield
        finally:
            if advertiser:
                await advertiser.stop()
            await bench.aclose()  # before the broker's client closes: a run still has a lease to release
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await broker.aclose()

    # No /docs, /redoc or /openapi.json: the docs pages run a script from a CDN on the dashboard's origin.
    app = FastAPI(
        title="vramstoker",
        version=vramstoker.__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    behind_ingress = ingress()
    refuse = cross_site_refuse(config.trusted_origins)
    app.add_middleware(WriteGuard, refuse=same_host_allowed(refuse) if behind_ingress else refuse)
    # Behind ingress the Host is whatever the user calls Home Assistant (ADR-0017), so it is checked there only when
    # VRAMSTOKER_ALLOWED_HOSTS says which names to expect.
    guards.install(app, check_host=not behind_ingress or bool(guards.allowed_hosts()))
    app.state.broker = broker

    # /health is argus-cortex's ServiceHealth, with the broker's own fields beside it. `status` keeps its meaning:
    # degraded while an agent is unreachable, read from the broker's last poll (so never cached: ttl 0), and never
    # 503, since the broker has no loading phase.
    async def agents_reachable() -> DependencyCheck:
        down = sum(not s.reachable for s in broker.nodes.values())
        return DependencyCheck(ok=not down, detail=f"{down} of {len(broker.nodes)} unreachable" if down else None)

    def broker_mode() -> Literal["observe-only", "admission"]:
        return "observe-only" if config.admission == "observe" else "admission"

    def own_health() -> dict:
        return {
            "mode": broker_mode(),
            "report_only": report_only(),
            # Whether the broker has a caller token, so the dashboard knows if its write buttons can work. Never
            # the value.
            "caller_token": bool(declared.named(config.caller_token_env)),
            "operator_token": bool(declared.named(config.operator_token_env)),
            # A proxy in front adds the tokens (VRAMSTOKER_INGRESS): the dashboard need not ask for them. Grants nothing.
            "ingress": behind_ingress,
            # Where another machine reaches this broker, when the operator's setup knows better than the browser.
            "pairing_url": pairing_url(),
            "polls": broker.polls,
            "leases": {"active": len(broker.leases.active()), "tenants": len(broker.leases.tenants)},
            "agents": {name: s.reachable for name, s in broker.nodes.items()},
            "pins_missing": broker.residency.missing_pins(),
            "crowded_out": broker.crowded(),
            "registered": {
                "tenants": len(broker.registry.tenants),
                "services": len(broker.registry.services),
                "nodes": len(broker.registry.announced),
            },
        }

    install_health(
        app,
        service=HEALTH_SERVICE,
        version=vramstoker.__version__,
        wire={
            "lease_version": LEASE_VERSION,
            "tenant_version": TENANT_VERSION,
            "resident_version": RESIDENT_VERSION,
            "directory_version": DIRECTORY_VERSION,
            "read_surface_version": READ_SURFACE_VERSION,  # vramstoker's own read surface (vramstoker.read_surface, ADR-0016)
        },
        checks={"agents": agents_reachable},
        extra=own_health,
        check_ttl_s=0,
    )

    @app.get("/nodes", response_model=list[NodeState])
    async def nodes() -> list[NodeState]:
        return list(broker.nodes.values())

    @app.get("/nodes/{name}", response_model=NodeState)
    async def node(name: str) -> NodeState:
        if name not in broker.nodes:
            raise HTTPException(404, f"no node {name!r}")
        return broker.nodes[name]

    @app.get("/residents", response_model=list[Resident])
    async def residents(node: str | None = None) -> list[Resident]:
        return [r for r in broker.residents() if node is None or r.node == node]

    @app.get("/events")
    async def events(request: Request) -> StreamingResponse:
        ready = StreamReady(mode=broker_mode(), report_only=report_only())
        stream = event_stream(broker, ready, request.is_disconnected)
        return StreamingResponse(stream, media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    def check_caller(authorization: str | None) -> None:
        """Every route that changes something needs the caller token, and is closed while it is unset (ADR-0013).
        Closed is a 403, not cortex bearer()'s 503: cortex's client reads a 5xx as "broker down" and runs the work
        through its fallback, where a 4xx surfaces the misconfiguration to the caller."""
        token = declared.named(config.caller_token_env)
        if not token:
            raise HTTPException(403, f"this route is closed: {config.caller_token_env} is not set on the broker")
        if not check_bearer(authorization, token):
            raise HTTPException(401, "bad or missing bearer token", headers={"WWW-Authenticate": "Bearer"})

    @app.get("/auth/caller", status_code=204)
    async def auth_caller(authorization: str | None = Header(default=None)) -> Response:
        """Whether the presented bearer token is the caller token, changing nothing: 204 yes, 401 no, 403 while the
        broker has none. For a client checking a token a user typed, before it offers warm and evict."""
        check_caller(authorization)
        return Response(status_code=204)

    def check_operator(authorization: str | None) -> None:
        """The /operator routes change vramstoker's own services and nodes, and probe where they are told: the operator
        token, which callers never hold, and closed while it is unset (ADR-0015)."""
        token = declared.named(config.operator_token_env)
        if not token:
            raise HTTPException(403, f"this route is closed: {config.operator_token_env} is not set on the broker")
        if not check_bearer(authorization, token):
            raise HTTPException(401, "bad or missing operator token", headers={"WWW-Authenticate": "Bearer"})

    def check_reader(authorization: str | None) -> None:
        """The config, policy, registry and tenant manifests say how this install is put together: the caller or the
        operator token (ADR-0024), and closed while neither is set."""
        held = [t for name in (config.caller_token_env, config.operator_token_env) if (t := declared.named(name))]
        if not held:
            raise HTTPException(
                403, f"this route is closed: neither {config.caller_token_env} nor {config.operator_token_env} is set"
            )
        if not any([check_bearer(authorization, t) for t in held]):
            raise HTTPException(401, "bad or missing bearer token", headers={"WWW-Authenticate": "Bearer"})

    def refuse_report_only() -> None:
        if report_only():
            raise HTTPException(403, "this broker is report-only (VRAMSTOKER_REPORT_ONLY): it never acts")

    @app.post("/services/{service_id}/warm", response_model=WarmResult)
    async def warm(
        service_id: str, force: bool = False, authorization: str | None = Header(default=None)
    ) -> WarmResult:
        """Bring a service back: start its container through the agent if it is down, then call its warm_path.
        Refused with 409 while the node cannot admit what the service takes warm, unless ``force``."""
        check_caller(authorization)
        refuse_report_only()
        try:
            return await warm_service(broker, service_id, force=force)
        except ActionError as exc:
            raise HTTPException(exc.status, str(exc)) from exc

    @app.post("/residents/{resident_id:path}/evict", response_model=EvictResult)
    async def evict(
        resident_id: str, mode: EvictMode = "auto", authorization: str | None = Header(default=None)
    ) -> EvictResult:
        """Free a resident's VRAM through its adapter: ``evict`` moves it to the CPU where the service can, ``unload``
        drops it, ``auto`` prefers evict. Refused with 409 while it is busy. Waits to see the memory come back."""
        check_caller(authorization)
        refuse_report_only()
        try:
            return await evict_resident(broker, resident_id, mode=mode, reason="manual")
        except ActionError as exc:
            raise HTTPException(exc.status, str(exc)) from exc

    # --- benchmark (#318, ADR-0032): a caller like any other, which the broker hosts when asked ------------------

    def bench_view() -> BenchView:
        found = bench_targets(list(broker.nodes.values()), broker.registry.describe_services())
        return BenchView(targets=found, current=bench.current, reports=list(bench.reports))

    @app.get("/bench", response_model=BenchView)
    async def show_bench() -> BenchView:
        """What can be benchmarked, the run in progress or last ended, and the last reports (in memory only)."""
        return bench_view()

    @app.post("/bench", response_model=BenchView, status_code=202)
    async def start_bench(req: BenchRequest, authorization: str | None = Header(default=None)) -> BenchView:
        """Start a benchmark of one pulled Ollama model. It takes a lease through the routes below, so it waits its
        turn; ``GET /bench`` shows how far it is. One at a time: 409 while another runs."""
        check_caller(authorization)
        refuse_report_only()
        if bench.running:
            raise HTTPException(409, "a benchmark is already running")
        svc = next((s for s in config.services if s.id == req.service), None)
        if svc is None:
            raise HTTPException(404, f"no service {req.service!r}")

        async def run(on_stage: Callable[[str], None]):  # noqa: ANN202
            # The broker's own routes, called as a client would: the same lease, heartbeat and release, and the
            # caller token checked like anyone's. From loopback, which is where this process is (ADR-0028).
            link = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1",
                headers={"Authorization": f"Bearer {declared.named(config.caller_token_env)}"},
            )
            async with link:
                return await run_bench(link, broker.client, req, service_headers=svc.headers(), on_stage=on_stage)

        bench.start(req, run)
        return bench_view()

    # --- leases (DESIGN.md "API (v1)"). Busy is never a 4xx: cortex's client raises on any 4xx but 404. ----------

    leases = broker.leases

    def status_of(rec: LeaseRecord) -> LeaseStatus:
        return rec.status(leases.position(rec))

    @app.post("/tenants")
    async def register_tenant(
        manifest: TenantManifest,
        authorization: str | None = Header(default=None),
        x_argus_admin_token: str | None = Header(default=None),
        x_argus_container_id: str | None = Header(default=None),
    ) -> dict:
        """Register (or renew) a tenant's manifest. Its residents become services once an agent reports their
        containers; ``X-Argus-Admin-Token`` is what vramstoker sends to those services' admin routes (``admin_auth``)."""
        check_caller(authorization)
        changed = leases.register(manifest)
        registered = broker.registry.register(manifest, token=x_argus_admin_token, container_id=x_argus_container_id)
        if registered:
            broker.reconcile()
        placed = [p for p in broker.registry.describe_tenants() if p["tenant"] == manifest.tenant]
        return {
            "tenant": manifest.tenant,
            "kinds": [k.kind for k in manifest.kinds],
            "changed": changed or registered,
            "placements": placed[0]["placements"] if placed else [],
        }

    @app.delete("/tenants/{tenant}")
    async def forget_tenant(
        tenant: str,
        purge: bool = False,
        authorization: str | None = Header(default=None),
        x_argus_container_id: str | None = Header(default=None),
    ) -> dict:
        """A tenant signs off (cortex's client, on shutdown): its registration lapses now, and its services stay while
        their containers exist, since vramstoker may be the one that stopped them. ``purge=true`` (the dashboard's Forget)
        drops the registration, its services and its manifest at once; a client still running registers again on
        its next renewal."""
        check_caller(authorization)
        known = broker.registry.forget(tenant, purge=purge, container_id=x_argus_container_id)
        if purge:
            known = leases.tenants.pop(tenant, None) is not None or known
        if not known:
            instance = f" instance {x_argus_container_id[:12]!r}" if x_argus_container_id and not purge else ""
            raise HTTPException(404, f"no tenant {tenant!r}{instance}")
        broker.reconcile()
        return {"tenant": tenant, "forgotten": purge, "lapsed": not purge}

    @app.get("/registry")
    async def show_registry(authorization: str | None = Header(default=None)) -> dict:
        """Registered tenants (where each resident landed, or why not) and every node with where it came from."""
        check_reader(authorization)
        return {"tenants": broker.registry.describe_tenants(), "nodes": broker.registry.describe_nodes()}

    @app.get("/services")
    async def services() -> list[dict]:
        """Every service vramstoker reads: from the config file (``origin: config``) or a tenant's manifest (``tenant``)."""
        return broker.registry.describe_services()

    # --- service directory (#48): containers labelled argus.peer, read-only ------------------------------------

    @app.get("/directory", response_model=list[DirectoryEntry])
    async def directory() -> list[DirectoryEntry]:
        """Every labelled service on every node (and the config's peers): where it is reached and what its health
        says. Read-only, like /services."""
        return broker.directory.entries

    @app.get("/directory/sd")
    async def directory_sd(request: Request) -> list[dict]:
        """Prometheus ``http_sd_configs`` target groups, one per reachable service (labels argus_peer, argus_service,
        node, container, argus_health_path). A loopback-only publish is listed for a caller on loopback only."""
        return broker.directory.service_discovery(local=_from_loopback(request))

    @app.get("/directory/{peer}", response_model=PeerLookup)
    async def lookup_peer(peer: str, request: Request, authorization: str | None = Header(default=None)) -> PeerLookup:
        """Where to reach *peer*, best first (argus-cortex#207). This decides where a caller sends its work (a
        moderation check, say), so it answers only to a caller that presents the caller token."""
        check_caller(authorization)
        found = broker.directory.lookup(peer, local=_from_loopback(request))
        if found is None or not found.urls:  # a name no peer can have is "not found" too, as cortex's client reads it
            raise HTTPException(404, f"no reachable peer {peer!r}")
        return found

    @app.post("/nodes")
    async def announce_node(
        body: NodeAnnouncement, request: Request, authorization: str | None = Header(default=None)
    ) -> dict:
        """An agent announces its node. Authenticated with the agent token, so only an agent that already holds the
        secret the broker sends to agents can add one. 409 when the name is held at another URL, lapsed or not."""
        token = declared.named(config.agent_token_env)
        if not token:
            raise HTTPException(403, f"node announcements are disabled: {config.agent_token_env} is not set")
        scheme, _, presented = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(presented.encode(), token.encode()):
            raise HTTPException(401, "bad or missing agent token", headers={"WWW-Authenticate": "Bearer"})
        url = body.agent_url
        if not url:
            host = request.client.host if request.client else None
            if not host:
                raise HTTPException(422, "no agent_url, and the caller's address is unknown")
            url = f"http://[{host}]:{body.port}" if ":" in host else f"http://{host}:{body.port}"
        was_verified = body.name in broker.registry.verified_operator_nodes
        try:
            status = broker.registry.announce(body.name, url, body.gpu)
        except NodeConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except RegistrationError as exc:
            raise HTTPException(422, str(exc)) from exc
        if status in ("added", "changed") or (
            not was_verified and body.name in broker.registry.verified_operator_nodes
        ):
            broker.reconcile()
        return {"node": body.name, "status": status, "agent_url": config.nodes[body.name].agent_url}

    @app.delete("/nodes/{name}")
    async def forget_node(name: str, authorization: str | None = Header(default=None)) -> dict:
        """Forget an announced node (a host taken out of service, or moved to another address). Needs the operator
        token: a forgotten name is free for any agent to announce elsewhere, and the node's services and their
        tenants' admin tokens follow it (ADR-0012, ADR-0020). Configured nodes stay: edit the config file."""
        check_operator(authorization)
        if name in broker.registry.file_nodes:
            raise HTTPException(409, f"node {name!r} is in the config file")
        if name in broker.registry.operator_nodes:
            raise HTTPException(409, f"node {name!r} was added by an operator: DELETE /operator/nodes/{name}")
        try:
            forgotten = broker.registry.forget_node(name)
        except OperatorConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        if not forgotten:
            raise HTTPException(404, f"no announced node {name!r}")
        broker.reconcile()
        return {"node": name, "forgotten": True}

    # --- operator entries (ADR-0015): services and nodes added from the dashboard, and the reachability probe ------

    def operator_view() -> dict:
        reg = broker.registry
        return {
            "nodes": [n for n in reg.describe_nodes() if n["origin"] == "operator"],
            "services": [s for s in reg.describe_services() if s["origin"] == "operator"],
            "config_file": {"nodes": sorted(reg.file_nodes), "services": [s.id for s in reg.file_services]},
        }

    @app.get("/operator")
    async def show_operator(authorization: str | None = Header(default=None)) -> dict:
        """What operators added, with the config file's names (which they cannot take). Tokens show as set or not."""
        check_operator(authorization)
        return operator_view()

    def add_only(if_none_match: str | None, what: str, name: str, existing: Container[str]) -> None:
        if if_none_match == "*" and name in existing:
            raise HTTPException(412, f"a {what} named {name!r} already exists: edit that one, or pick another name")

    @app.put("/operator/nodes/{name}")
    async def put_operator_node(
        name: str,
        node: NodeConfig,
        authorization: str | None = Header(default=None),
        if_none_match: str | None = Header(default=None),
    ) -> dict:
        """Add or change a node: a GPU host's agent at ``agent_url``. 409 for a name the config file holds; 412 for a
        name already added when the request says ``If-None-Match: *`` (add only)."""
        check_operator(authorization)
        add_only(if_none_match, "GPU host", name, broker.registry.operator_nodes)
        try:
            status = broker.registry.put_operator_node(name, node)
        except OperatorConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except RegistrationError as exc:
            raise HTTPException(422, str(exc)) from exc
        broker.reconcile()
        return {"node": name, "status": status}

    @app.delete("/operator/nodes/{name}")
    async def delete_operator_node(name: str, authorization: str | None = Header(default=None)) -> dict:
        check_operator(authorization)
        try:
            removed = broker.registry.delete_operator_node(name)
        except OperatorConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        if not removed:
            raise HTTPException(404, f"no operator node {name!r}")
        broker.reconcile()
        return {"node": name, "removed": True}

    @app.post("/operator/nodes/{name}/approve")
    async def approve_node(name: str, body: NodeApproval, authorization: str | None = Header(default=None)) -> dict:
        """Let an announced node's services have their tenants' admin tokens (ADR-0021). ``agent_url`` is the address
        the operator saw: 409 when the node is at another now, or was not announced; 404 for an unknown one."""
        check_operator(authorization)
        try:
            changed = broker.registry.approve_node(name, body.agent_url)
        except KeyError:
            raise HTTPException(404, f"no announced node {name!r}") from None
        except OperatorConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except RegistrationError as exc:
            raise HTTPException(422, str(exc)) from exc
        if changed:
            broker.reconcile()
        return {"node": name, "approved": True, "changed": changed}

    @app.post("/operator/tenants/{tenant}/approve")
    async def approve_tenant(
        tenant: str, body: TenantApproval, authorization: str | None = Header(default=None)
    ) -> dict:
        """Let vramstoker send requests to a tenant's services, at the addresses and paths the operator saw (ADR-0025). 409
        when one of them has changed since."""
        check_operator(authorization)
        try:
            changed = broker.registry.approve_tenant(tenant, body.approvals)
        except KeyError:
            raise HTTPException(404, f"no tenant {tenant!r}") from None
        except OperatorConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        if changed:
            broker.reconcile()
        return {"tenant": tenant, "approved": True, "changed": changed}

    @app.put("/operator/services/{service_id}")
    async def put_operator_service(
        service_id: str,
        body: dict,
        authorization: str | None = Header(default=None),
        if_none_match: str | None = Header(default=None),
    ) -> dict:
        """Add or change a service: the config file's service fields (node, adapter, base_url, container, paths…)
        without ``id`` and ``token_env``, plus ``token``: a value to send as its bearer token. Omitted, a changed
        service keeps its token; ``""`` clears it. The token is never shown back. 412 for an id already added
        when the request says ``If-None-Match: *`` (add only)."""
        check_operator(authorization)
        add_only(if_none_match, "service", service_id, broker.registry.operator_services)
        if not NODE_NAME.fullmatch(service_id):
            raise HTTPException(422, f"service id {service_id!r} must match {NODE_NAME.pattern}")
        fields = dict(body)
        token = fields.pop("token", None)
        if token is not None and not isinstance(token, str):
            raise HTTPException(422, "token must be a string")
        if token and not (token.isascii() and token.isprintable()):
            raise HTTPException(422, "token must be printable ASCII: it is sent in a header")
        if "id" in fields and fields["id"] != service_id:
            raise HTTPException(422, "the id is the path's")
        fields["id"] = service_id
        try:
            svc = OperatorService.model_validate(fields)
        except ValidationError as exc:
            raise HTTPException(
                422, json.loads(exc.json(include_url=False, include_input=False, include_context=False))
            ) from exc
        try:
            status = broker.registry.put_operator_service(svc, token=token, keep_token=token is None)
        except OperatorConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        broker.reconcile()
        return {"service": service_id, "status": status}

    @app.delete("/operator/services/{service_id}")
    async def delete_operator_service(service_id: str, authorization: str | None = Header(default=None)) -> dict:
        check_operator(authorization)
        if not broker.registry.delete_operator_service(service_id):
            raise HTTPException(404, f"no operator service {service_id!r}")
        broker.reconcile()
        return {"service": service_id, "removed": True}

    @app.post("/operator/probe", response_model=ProbeResult, response_model_by_alias=True)
    async def operator_probe(req: ProbeRequest, authorization: str | None = Header(default=None)) -> ProbeResult:
        """Whether the broker reaches *url* (name, TCP, HTTP), with what to try for the step that failed. Run it
        before saving a service (its base_url plus health_path) or a node (its agent_url plus /health)."""
        check_operator(authorization)
        return await probe(req.url, broker.client, timeout_s=req.timeout_s)

    @app.post("/operator/pairing", response_model=PairingReply)
    async def operator_pairing(response: Response, authorization: str | None = Header(default=None)) -> PairingReply:
        """The agent token for the dashboard's pairing command (ADR-0019), made now on a broker that generates its
        tokens and has none. One set by hand is not shown: ``token`` is null. 409 when no agent could announce."""
        check_operator(authorization)
        if not config.register_nodes:
            raise HTTPException(409, "this broker does not take announced nodes (register_nodes: false)")
        try:
            found = pairing_token(config)
        except NoAgentToken as exc:
            raise HTTPException(409, str(exc)) from exc
        response.headers["Cache-Control"] = "no-store"
        return PairingReply(source=found.source, token=found.token)

    @app.get("/tenants", response_model=list[TenantManifest])
    async def tenants(authorization: str | None = Header(default=None)) -> list[TenantManifest]:
        check_reader(authorization)
        return list(leases.tenants.values())

    @app.post("/leases", response_model=LeaseStatus)
    async def request_lease(
        req: LeaseRequest, request: Request, authorization: str | None = Header(default=None)
    ) -> LeaseStatus:
        check_caller(authorization)
        try:
            # A caller off the broker's loopback is not placed on a loopback-only service (ADR-0028).
            rec = leases.request(req, local=_from_loopback(request))
        except LeaseConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        if rec.state == "queued" and req.wait_s > 0:
            rec = await leases.wait(rec.lease_id, min(req.wait_s, MAX_WAIT_S)) or rec
        await broker.wake_for(rec)  # a server vramstoker put to sleep answers nothing until woken (ADR-0031)
        return status_of(rec)

    @app.get("/leases", response_model=list[ListedLease])
    async def list_leases(node: str | None = None, tenant: str | None = None, all: bool = False) -> list[ListedLease]:
        """Leases queued or granted now; ``all=true`` adds the recently ended ones."""
        recs = leases.leases.values() if all else leases.active()
        return listed(
            leases, [r for r in recs if (node is None or r.node == node) and (tenant is None or r.tenant == tenant)]
        )

    @app.get("/queue", response_model=list[ListedLease])
    async def queue() -> list[ListedLease]:
        return listed(leases, sorted((r for r in leases.active() if r.state == "queued"), key=lambda r: r.created_at))

    @app.get("/leases/{lease_id}", response_model=LeaseStatus)
    async def get_lease(
        lease_id: str, wait_s: float = Query(0.0, ge=0), authorization: str | None = Header(default=None)
    ) -> LeaseStatus:
        """Open to read, like ``GET /leases``. Only a poll with the caller token, which cortex's client sends, wakes
        the server the lease was granted on (ADR-0031): anyone else's would act on a GPU server through a read."""
        rec = await leases.wait(lease_id, min(wait_s, MAX_WAIT_S))
        if rec is None:
            raise HTTPException(404, f"no lease {lease_id!r}")
        token = declared.named(config.caller_token_env)
        if token and check_bearer(authorization, token):
            await broker.wake_for(rec)
        return status_of(rec)

    @app.post("/leases/{lease_id}/heartbeat", response_model=HeartbeatReply)
    async def heartbeat(
        lease_id: str, body: Heartbeat | None = None, authorization: str | None = Header(default=None)
    ) -> HeartbeatReply:
        check_caller(authorization)
        reply = leases.heartbeat(lease_id, body or Heartbeat())
        if reply is None:
            raise HTTPException(404, f"no live lease {lease_id!r}: re-attach with resume")
        return reply

    @app.post("/leases/{lease_id}/release", response_model=LeaseStatus)
    async def release(
        lease_id: str, body: LeaseRelease | None = None, authorization: str | None = Header(default=None)
    ) -> LeaseStatus:
        check_caller(authorization)
        rec = leases.release(lease_id, body or LeaseRelease())
        if rec is None:
            raise HTTPException(404, f"no lease {lease_id!r}")
        return status_of(rec)

    @app.get("/policy")
    async def show_policy(authorization: str | None = Header(default=None)) -> dict:
        check_reader(authorization)
        return json.loads(broker.policy.model_dump_json(by_alias=True))

    @app.get("/config")
    async def show_config(authorization: str | None = Header(default=None)) -> dict:
        """The config file as loaded: registered services and announced nodes are on /services and /registry."""
        check_reader(authorization)
        shown = config.model_copy(
            update={"services": broker.registry.file_services, "nodes": broker.registry.file_nodes}
        )
        return json.loads(shown.model_dump_json())

    # The dashboard: static files shipped in the package, a thin client over the routes above. Same origin, so its
    # warm POST passes the WriteGuard without a trusted_origins entry; the bearer token is still required.
    if UI_DIR.is_dir():

        @app.get("/", include_in_schema=False)
        async def root() -> RedirectResponse:
            return RedirectResponse("ui/")  # relative, so it stays under a proxy's path prefix (ingress)

        app.mount("/ui", StaticFiles(directory=UI_DIR, html=True), name="ui")

    return app
