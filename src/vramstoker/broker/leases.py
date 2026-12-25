"""Leases: placement, admission against VRAM, eviction plans, and the liveness rules of DESIGN.md.

The routes and their semantics are DESIGN.md's ("API (v1)", "Scheduling" > "Liveness"): ``request_id`` makes a
retried POST idempotent, ``resume`` re-attaches running work under the same id, a grant without a first heartbeat is
reclaimed, a granted lease expires ``ttl_s`` after its last heartbeat, and a queued request that nobody polls is
dropped.

**Stalls.** A heartbeat proves the client is alive, not that it is working: a keepalive loop that outlives its job
holds the reservation forever. So a granted lease with no GPU activity for ``lease_stall_s`` (its resident never busy
or recently used, no ``progress``/``stage``/``peak_vram_mb`` change; for a target with no resident, GPU utilisation
on the node) is marked stalled. While a queued lease waits on its node, its heartbeat replies set ``yield_requested``;
with ``lease_stall_reclaim`` it is ended ``refused`` once it has ignored that for ``lease_stall_s / 2``, so the
keepalive's ``resume`` cannot re-grant it.

**Preemption by priority** (ADR-0022) is cooperative and needs ``admission: enforce`` and ``preempt_by_priority``. A
queued lease that neither fits nor has an eviction plan asks granted preemptible leases of a lower class on one node
to yield (lowest class first, then the youngest grant), only as many as free enough, counting what could be evicted
once they are gone ("yield + evict"); where that would not free enough, none is asked. A lease that has been told
ends ``refused`` after ``yield_grace_s`` whatever it heartbeats, and a ``resume`` of it stays refused. The ask is
withdrawn when the waiting request goes away. While this is on, waiting lifts no lease past ``batch``, so a lease that
just yielded cannot age its way ahead of the interactive request it yielded to. Otherwise (the default) vramstoker only logs
whom it would ask (``lease_would_yield``).

**Placement** follows the target. A service target (``ollama:<model>``, ``comfyui``) goes to the services that serve
it: up before down, then the one serving fewest granted leases, then one where the model is already resident, then
config order (``ollama-rtx4060`` before ``ollama-gtx1070``). An Ollama that lists its pulled models and lacks this one
is skipped, unless none has it. ``in-process`` goes to the constrained node, the tenant's own node, or any node that
meets ``min_cc`` and ``bf16``.

**Admission** has two modes (``admission`` in the broker config):

- ``observe`` (the default): every request is granted at once on the first candidate. Each grant records whether it
  would have fit (``fits``), so footprints and waits come from real leases before admission acts on them.
- ``enforce``: a lease is granted on the first candidate where it fits (DESIGN.md's inequality, see :func:`_fit`),
  so a full rtx4060 spills to gtx1070. Where none fits, vramstoker plans an eviction on a candidate (idle residents, least
  recently used first, never busy, pinned, under a live lease, or of a higher class than the request) and grants once
  the agent sees the memory back; with nothing to evict the lease waits, queued. One that could never fit on any
  candidate is refused. The queue is served by class, with a wait bonus so nothing starves, and the head's
  reservation is kept: a lower lease is granted on that node only beside it.

**Eviction plans** avoid thrash and evict as little as they can. A resident of the request's own class may be
evicted (gtx1070's "one model fills the card, keep it moving" needs it), but only once it has been idle, and loaded,
for ``admission_same_class_idle_s`` (300 s; lower classes need only ``admission_min_idle_s``), so two tenants of one
class cannot ping-pong a card. Lower classes go first, then the longest idle; victims the shortfall does not need are
dropped; and across candidate nodes the cheapest plan wins (fewest same-class victims, then fewest MB evicted).
Within a class the queue serves the tenant holding fewest grants first.

:class:`LeaseBook` is synchronous and takes its clock, node view and an eviction callback as arguments, so it can be
tested without a server (move the clock and call ``tick()``); the broker runs the evictions and the HTTP layer adds
long-polling.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

import structlog
from argus_cortex import utc_now
from argus_cortex.gpu_wire import (
    IN_PROCESS,
    PRIORITY_CLASSES,
    GpuConstraints,
    Heartbeat,
    HeartbeatReply,
    LeaseRelease,
    LeaseRequest,
    LeaseState,
    LeaseStatus,
    PriorityClass,
    ReleaseOutcome,
    TenantKind,
    TenantManifest,
    target_model,
    target_service,
)
from pydantic import BaseModel

from vramstoker.broker.config import BrokerConfig
from vramstoker.broker.policy import Policy
from vramstoker.broker.resident_facts import ONE_PER_SERVER, no_unload, sleepable
from vramstoker.models import NodeState, Resident, ResidentSource, ServiceState

log = structlog.get_logger("vramstoker.leases")

FIRST_BEAT_S = 30.0  # a grant with no heartbeat by then is reclaimed (DESIGN.md, Liveness) ...
UNPOLLED_MIN_S = 30.0  # ... and a queued request nobody has polled for 2 x wait_s (at least this) is dropped
RETAIN_S = 600.0  # finished leases stay readable (and idempotent) this long
OWNER_KEEP_S = 24 * 3600.0  # a forgotten or reclaimed lease id stays bound to its tenant this long, then is pruned
ACTIVE: frozenset[str] = frozenset({"queued", "granted"})
AGING_S = 300.0  # a queued lease gains one priority class per this long waited, so nothing starves
EVICT_RETRY_S = 60.0  # a resident whose eviction was not confirmed is left alone this long
YIELD_REASON = "stalled: no GPU activity under the lease while another waits for the node"
PREEMPT_REASON = "a higher-priority lease is waiting for the node: release at the next safe point"
_YIELDING_CLASSES = ("batch", "background")  # DESIGN.md: preemptible cooperatively
RECENT_USE_S = 60.0  # a lease's resident idle less than this counts as GPU activity under the lease
_FREED_STATES = frozenset({"unloaded", "cpu"})


def _rank(priority: str) -> int:
    """0 for realtime ... 3 for background."""
    return PRIORITY_CLASSES.index(priority)


def _ceiling(manifest: TenantManifest | None, kind: TenantKind | None, unregistered: PriorityClass) -> PriorityClass:
    """The highest class a lease of this tenant and kind may hold, whoever asks for it (ADR-0030).

    The manifest's kind sets it, ``interactive`` for a kind it does not declare, so ``realtime`` is only for a kind
    that declares it. A tenant with no manifest is held to *unregistered* (``unregistered_priority_ceiling``).
    """
    if manifest is None:
        return unregistered
    return kind.priority if kind else "interactive"


def _clamp(priority: PriorityClass, ceiling: PriorityClass) -> PriorityClass:
    """*priority*, or *ceiling* when it is the lower of the two."""
    return priority if _rank(priority) >= _rank(ceiling) else ceiling


def _class_for(
    req: LeaseRequest, manifest: TenantManifest | None, kind: TenantKind | None, unregistered: PriorityClass
) -> PriorityClass:
    """The request's class, held to its ceiling: a tenant may pass a lower class, never a higher one.

    The class a caller asks for is a request vramstoker clamps, never a grant. A caller that asks for none gets its kind's
    class, else ``interactive``, clamped the same way.
    """
    default: PriorityClass = kind.priority if kind else "interactive"
    return _clamp(req.priority or default, _ceiling(manifest, kind, unregistered))


class LeaseRecord(BaseModel):
    """A lease as the broker keeps it: the request, resolved against the tenant's manifest, plus what happened."""

    lease_id: str
    tenant: str
    caller: str = ""
    kind: str
    target: str
    request_id: str | None = None
    state: LeaseState
    reason: str | None = None
    node: str | None = None
    device: int | None = None
    base_url: str | None = None
    vram_mb: int
    model_mb: int | None = None
    priority: PriorityClass
    preemptible: bool
    ttl_s: float
    window: str | None = None  # the policy window that set its class, if one was open
    fits: bool | None = None  # would admission have granted it now? None: no ledger for the node
    admissible_mb: int | None = None  # what the node had to give, by the ledger, when it was granted
    resumed: bool = False
    heartbeats: int = 0
    peak_vram_mb: int | None = None
    # Where peak_vram_mb came from (#39). "client": the caller reported it (heartbeat or release), and that wins.
    # "broker": the caller sent none, so vramstoker filled it, for an in-process lease, with the most its tenant's own
    # process residents held on the node while the lease was granted. That is the process total: with several
    # processes or several concurrent leases of one tenant on the node, each lease shows the whole, not a share.
    peak_source: Literal["client", "broker"] | None = None
    progress: float | None = (
        None  # 0-1, from the caller's heartbeat (cortex lease_version 1.1); a change counts as activity
    )
    stage: str | None = None  # what the work says it is doing now
    active_at: datetime | None = None  # the last sign of GPU work under a granted lease (see LeaseBook._watch)
    stalled_at: datetime | None = None  # when it was marked stalled: heartbeating, but no GPU activity
    # Heartbeats ask it to give the GPU back: it is stalled and blocks a queued lease, or a higher class is waiting.
    yield_requested: bool = False
    outcome: ReleaseOutcome | None = None
    detail: str | None = None
    created_at: datetime
    not_before: datetime | None = None
    deadline: datetime | None = None
    granted_at: datetime | None = None
    last_heartbeat: datetime | None = None
    last_poll: datetime | None = None
    expires_at: datetime | None = None
    ended_at: datetime | None = None
    wait_s: float = 0.0

    @property
    def working_mb(self) -> int:
        return self.vram_mb - (self.model_mb or 0)

    @property
    def active(self) -> bool:
        return self.state in ACTIVE

    def status(self, position: int | None = None) -> LeaseStatus:
        return LeaseStatus(
            lease_id=self.lease_id,
            state=self.state,
            node=self.node,
            device=self.device,
            base_url=self.base_url,
            vram_mb=self.vram_mb,
            ttl_s=self.ttl_s,
            position=position if self.state == "queued" else None,
            reason=self.reason,
            expires_at=self.expires_at,
        )


@dataclass(frozen=True)
class Candidate:
    """A place a lease could run: a node, and for a service target the service and the URL to call there."""

    node: str
    device: int
    base_url: str | None = None
    service: str | None = None


def _model_key(name: str | None) -> str | None:
    """A model as Ollama resolves it, for comparison only: ``:latest`` implied, and case-insensitive (Ollama serves
    ``Qwen2.5:7b`` to a request for ``qwen2.5:7b``)."""
    if not name:
        return None
    name = name.lower()
    return name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"


def _model_keys(r: Resident) -> set[str | None]:
    """The models *r* has loaded, as :func:`_model_key` compares them. A llama-server, vLLM or SGLang is one resident
    with no model of its own: its ``detail.models`` names them."""
    names = r.detail.get("models", []) if r.source in ONE_PER_SERVER else [r.model]
    return {_model_key(n) for n in names} - {None}


def _cc(raw: str | None) -> float | None:
    try:
        return float(raw) if raw else None
    except ValueError:
        return None


def _meets(state: NodeState | None, c: GpuConstraints) -> bool:
    """Whether a node meets the GPU constraints. A node whose GPU is unknown (agent down) is given the benefit."""
    gpu = state.gpu if state else None
    if gpu is None:
        return True
    if c.min_cc is not None and (cc := _cc(gpu.compute_capability)) is not None and cc < c.min_cc:
        return False
    return not (c.bf16 and gpu.bf16 is False)


def _new_mb(rec: LeaseRecord, state: NodeState, leaving: Set[str] = frozenset()) -> int:
    """VRAM *rec* adds on top of the node's ledger, which already counts residents: a model that is loaded needs only
    its working set (DESIGN.md, Admission). A resident in *leaving* (ids being evicted for a queued lease) does not
    count as loaded: its memory is promised to that lease, and the model has to be loaded again."""
    model = _model_key(target_model(rec.target))
    loaded = model is not None and any(model in _model_keys(r) and r.id not in leaving for r in state.residents)
    return rec.working_mb + (0 if loaded else (rec.model_mb or 0))


def _own_credit(rec: LeaseRecord, state: NodeState, granted: list[LeaseRecord]) -> int:
    """VRAM *rec*'s tenant already holds on the node in its own processes, less what its other granted leases there
    claim (#36). An in-process lease runs in that process, so what the process holds (a loaded model, an allocator
    arena) is part of the footprint the lease asks for, not something it competes with."""
    if rec.target != IN_PROCESS:
        return 0
    own = sum(r.vram_mb for r in state.residents if r.source == ResidentSource.PROCESS and r.tenant == rec.tenant)
    others = sum(
        o.vram_mb
        for o in granted
        if o.target == IN_PROCESS and o.tenant == rec.tenant and o.node == state.name and o is not rec
    )
    return max(0, own - others)


def _need(rec: LeaseRecord, state: NodeState, granted: list[LeaseRecord], leaving: Set[str] = frozenset()) -> int:
    """What *rec* adds on top of the node's ledger: :func:`_new_mb` less its tenant's own held memory."""
    return max(0, _new_mb(rec, state, leaving) - _own_credit(rec, state, granted))


def _fit(
    node: str,
    state: NodeState | None,
    rec: LeaseRecord,
    granted: list[LeaseRecord],
    reserved: int = 0,
    leaving: Set[str] = frozenset(),
) -> tuple[bool | None, int | None]:
    """Would *rec* fit on *node* beside the leases granted there and *reserved* (the queue head's claim)? *leaving*
    is as for :func:`_new_mb`.

    The ledger's ``admissible_mb`` already holds DESIGN.md's inequality for residents (managed residents + reserve +
    headroom <= total, and NVML free); granted leases add what is not yet resident. ``(None, None)`` with no ledger.
    """
    if state is None or state.ledger is None:
        return None, None
    held = sum(_need(o, state, granted, leaving) for o in granted if o.node == node and o is not rec)
    admissible = max(0, state.ledger.admissible_mb - held - reserved)
    return _need(rec, state, granted, leaving) <= admissible, admissible


def _capacity(state: NodeState | None, config: BrokerConfig, node: str) -> int | None:
    """The most a lease could ever get on *node*: the card less reserve and headroom. None when unknown."""
    if state is None or state.ledger is None:
        return None
    cfg = config.nodes[node]
    return state.ledger.total_mb - cfg.reserve_mb - cfg.headroom_mb


def candidates(
    rec: LeaseRecord,
    constraints: GpuConstraints,
    home: str | None,
    config: BrokerConfig,
    nodes: dict[str, NodeState],
    load: Mapping[str, int] | None = None,
    *,
    local: bool = True,
) -> tuple[list[Candidate], str | None]:
    """Where *rec* could run, best first, or ``([], why)`` when nowhere.

    *load* counts the granted leases on each service: of two that are up and have the model, the one serving fewer
    goes first, ahead of the one that has it loaded already (a load costs seconds, waiting behind a job far more).
    A ComfyUI's own queue counts too, where it is longer than its leases.
    *local* is whether the caller reached the broker over loopback: one that did not is never placed on a service
    whose port is published only on the broker's loopback, where the lease's ``base_url`` would point the caller at
    itself (ADR-0028).
    """
    wanted = constraints.node
    if rec.target == IN_PROCESS:
        names = [wanted] if wanted else ([home] if home else list(config.nodes))
        names = [n for n in names if n in config.nodes and _meets(nodes.get(n), constraints)]
        if not names:
            return [], f"no node meets {constraints.model_dump(exclude_none=True) or 'the request'}"
        names.sort(key=lambda n: not ((s := nodes.get(n)) and s.reachable))  # stable: reachable first
        return [Candidate(n, config.nodes[n].gpu) for n in names], None

    name = target_service(rec.target)
    # A service no operator has approved is one vramstoker does not manage yet: it gets no lease placed on it (ADR-0025).
    services = [s for s in config.services if s.answers(name) and not s.pending]
    services = [
        s
        for s in services
        if s.node in config.nodes and (not wanted or s.node == wanted) and _meets(nodes.get(s.node), constraints)
    ]
    if not services:
        return [], f"no configured service serves {rec.target}" + (f" on {wanted}" if wanted else "")
    if not local:
        reachable = [s for s in services if not s.this_machine_only]
        if not reachable:
            return [], (
                f"{services[0].id} is published only on the broker machine's loopback, and this caller is not on "
                "that machine: publish its port on the LAN"
            )
        services = reachable
    model = _model_key(target_model(rec.target))
    load = load or {}

    def state_of(svc) -> ServiceState | None:
        node = nodes.get(svc.node)
        return next((s for s in node.services if s.id == svc.id), None) if node else None

    def lacks(svc) -> bool:
        """The service says which models it has pulled, and this is not one of them."""
        st = state_of(svc)
        return bool(model and st and st.available is not None and model not in {_model_key(m) for m in st.available})

    if model and not all(lacks(s) for s in services):  # none has it: leave them all, the caller may mean to pull
        services = [s for s in services if not lacks(s)]

    def busy(svc) -> int:
        """The jobs on *svc*: its granted leases, or its own queue when that is longer. A ComfyUI also runs prompts
        from clients that take no lease, and its queue is the only place they show (#27). A lease holder's prompt is
        in that queue too, so the two are not added."""
        st, leases = state_of(svc), load.get(svc.id, 0)
        if svc.adapter != "comfyui" or st is None:
            return leases
        return max(leases, (st.queue_running or 0) + (st.queue_pending or 0))

    def order(svc) -> tuple[bool, int, bool]:
        state, st = nodes.get(svc.node), state_of(svc)
        warm = bool(model and state and any(r.service == svc.id and model in _model_keys(r) for r in state.residents))
        return (not (st and st.up), busy(svc), not warm)  # stable sort keeps config order within a group

    services.sort(key=order)
    return [Candidate(s.node, config.nodes[s.node].gpu, s.base_url, s.id) for s in services], None


class LeaseConflict(ValueError):
    """The request names a lease that is not the caller's (a caller error, not "busy")."""


class LeaseBook:
    """Every lease the broker knows, and the tenants that registered a manifest.

    *nodes* returns the broker's current node view (for placement); *clock* returns aware UTC (tests move it).
    *on_change* is called with each lease whose state or placement changed (the SSE stream).
    """

    def __init__(
        self,
        config: BrokerConfig,
        nodes: Callable[[], dict[str, NodeState]],
        *,
        clock: Callable[[], datetime] = utc_now,
        on_change: Callable[[LeaseRecord], None] | None = None,
        evict: Callable[[str, list[str]], None] | None = None,
        pinned: Callable[[Resident], bool] | None = None,
        policy: Policy | None = None,
    ) -> None:
        self.config = config
        self._nodes = nodes
        self._clock = clock
        self._on_change = on_change
        self.tenants: dict[str, TenantManifest] = {}
        self.leases: dict[str, LeaseRecord] = {}
        self._by_request: dict[tuple[str, str], str] = {}
        self._constraints: dict[str, GpuConstraints] = {}  # per lease: the manifest's, merged with the request's
        self._remote: set[str] = set()  # leases whose caller did not reach the broker over loopback (ADR-0028)
        self._waiters: dict[str, asyncio.Event] = {}
        self.ended: Counter[tuple[str, str, str]] = Counter()  # (tenant, kind, how it ended) -> count
        # Admission. *evict* is asked to evict residents for a lease and must call evictions_done when finished.
        self._evict = evict
        self._evicting: dict[str, set[str]] = {}  # lease id -> residents being evicted for it
        self._evict_failed: dict[str, datetime] = {}  # resident id -> when its eviction was last not confirmed
        self._last_class: dict[tuple[str, str], str] = {}  # (node, model or service) -> class of its last lease
        self._last_grant: dict[tuple[str, str], datetime] = {}  # (node, model or service) -> its last grant
        self.evictions: Counter[tuple[str, str]] = Counter()  # (node, "confirmed" | "failed") -> count
        self._pinned = pinned or (lambda r: False)  # the policy's keepalive pins (rollout step 4)
        self.policy = policy or Policy()
        self._last_used: dict[tuple[str, str], datetime] = {}  # (node, model or service) -> when its last lease ended
        self._services: dict[str, str | None] = {}  # lease id -> the service it was granted on
        # Lease id -> when vramstoker took it back (stalled, or did not yield in time) and why: resume must not re-grant it.
        self._reclaimed: dict[str, tuple[datetime, str]] = {}
        # Forgotten lease -> its tenant and when it was forgotten. Resume by anyone else stays a conflict for OWNER_KEEP_S,
        # then the entry is pruned like _reclaimed's, so the map never grows with every lease ever handled. A restart
        # clears it: an id the book has never stored is how a client re-attaches after one (DESIGN.md).
        self._owner: dict[str, tuple[str, datetime]] = {}
        self._yield_since: dict[str, datetime] = {}  # lease id -> when it was first asked to yield (the reclaim clock)
        # Preemption by priority (ADR-0022), apart from the stall ask above: a lease may be under both.
        self._preempt: dict[str, str] = {}  # granted lease asked to yield -> the queued lease it was asked for
        self._yield_by: dict[str, datetime] = {}  # ... -> when it ends, set by the first heartbeat reply that asked
        self._yielded_at: dict[str, datetime] = {}  # node -> when a lease asked to yield there last ended
        self._would: set[tuple[str, str]] = set()  # (holder, waiter) already logged as "would ask" (report-only)
        self.preemptions: Counter[tuple[str, str]] = Counter()  # (node, "asked" | "would_ask") -> count
        self._polling: Counter[str] = Counter()  # lease id -> long polls held open on it now (it is being polled)

    # --- tenants -------------------------------------------------------------------------------------------------

    def register(self, manifest: TenantManifest) -> bool:
        """Store *manifest*, replacing the tenant's last one. True when it is new or changed."""
        changed = self.tenants.get(manifest.tenant) != manifest
        self.tenants[manifest.tenant] = manifest
        if changed:
            log.info("tenant_registered", tenant=manifest.tenant, kinds=[k.kind for k in manifest.kinds])
        return changed

    # --- requests ------------------------------------------------------------------------------------------------

    def request(self, req: LeaseRequest, *, local: bool = True) -> LeaseRecord:
        """File *req*. *local* is whether the caller reached the broker over loopback (see :func:`candidates`)."""
        now = self._clock()
        if req.resume:
            if req.resume in self._reclaimed:
                return self._refuse_reclaimed(req, now)
            return self._resume(req, now, local=local)
        if req.request_id and (known := self._by_request.get((req.tenant, req.request_id))) in self.leases:
            rec = self.leases[known]
            rec.last_poll = now
            return rec

        rec = self._record(req, uuid.uuid4().hex, now, local=local)
        if req.request_id:
            self._by_request[(req.tenant, req.request_id)] = rec.lease_id
        if rec.deadline and rec.deadline <= now:
            self._end(rec, "refused", now, reason="deadline already passed")
        elif rec.not_before and rec.not_before > now:
            rec.reason = f"not before {rec.not_before.isoformat()}"
            self._changed(rec)
        else:
            self._serve_queue(now)
        return rec

    def _record(
        self, req: LeaseRequest, lease_id: str, now: datetime, *, local: bool = True, **override: object
    ) -> LeaseRecord:
        """A queued record for *req*, its unset fields filled from the tenant manifest's kind, and filed."""
        manifest = self.tenants.get(req.tenant)
        kind = manifest.kind_for(req.kind) if manifest else None
        fields: dict = {
            "lease_id": lease_id,
            "tenant": req.tenant,
            "caller": req.caller,
            "kind": req.kind,
            # A caller that names a kind but no target (the client's default) gets the kind's target.
            "target": kind.target if kind and req.target == IN_PROCESS else req.target,
            "request_id": req.request_id,
            "state": "queued",
            # The caller's figure wins; a caller that sends none gets its manifest's declared footprint.
            "vram_mb": req.vram_mb or (kind.vram_mb if kind else 0),
            "model_mb": req.model_mb if req.vram_mb else (kind.model_mb if kind else None),
            "priority": _class_for(req, manifest, kind, self.config.unregistered_priority_ceiling),
            # A preemptible kind stays preemptible: a caller can opt in, never out.
            "preemptible": bool(kind and kind.preemptible)
            or (req.preemptible if req.preemptible is not None else False),
            "ttl_s": req.ttl_s,
            "created_at": now,
            "not_before": req.not_before,
            "deadline": req.deadline,
            "last_poll": now,
            "wait_s": req.wait_s,
        }
        constraints = _merge(kind.constraints if kind else GpuConstraints(), req.constraints)
        # An open policy window sets the tenant's class (DESIGN.md, "windows"), whatever the caller asked for, but
        # never above the ceiling: a window matches on a tenant name the caller sends (ADR-0030).
        window = self.policy.window_class(
            req.tenant, fields["target"], constraints.node or (manifest.node if manifest else None), now
        )
        if window:
            ceiling = _ceiling(manifest, kind, self.config.unregistered_priority_ceiling)
            fields["window"], fields["priority"] = window[0], _clamp(window[1], ceiling)
        rec = LeaseRecord(**(fields | override))
        self.leases[lease_id] = rec
        self._constraints[lease_id] = constraints
        self._remote.discard(lease_id)
        if not local:
            self._remote.add(lease_id)
        return rec

    def _not_owner(self, req: LeaseRequest) -> None:
        """Refuse a resume of a lease this book still knows belongs to someone else, including after it was forgotten."""
        rec = self.leases.get(req.resume or "")
        forgotten = self._owner.get(req.resume or "")
        owner = rec.tenant if rec is not None else forgotten[0] if forgotten else None
        if owner is not None and owner != req.tenant:
            raise LeaseConflict(f"lease {req.resume!r} belongs to another tenant")

    def _refuse_reclaimed(self, req: LeaseRequest, now: datetime) -> LeaseRecord:
        """A stalled lease that was reclaimed stays ended: its keepalive's resume gets the refusal back."""
        assert req.resume
        self._not_owner(req)
        rec = self.leases.get(req.resume)
        if rec is None:  # forgotten since: answer with a fresh refused record under the old id
            rec = self._record(req, req.resume, now, resumed=True)
            self._end(rec, "refused", now, reason=self._reclaimed[req.resume][1])
        return rec

    def _resume(self, req: LeaseRequest, now: datetime, *, local: bool = True) -> LeaseRecord:
        """Re-attach running work under its old id: granted at once, whatever the book says (DESIGN.md, API)."""
        assert req.resume
        self._not_owner(req)
        rec = self.leases.get(req.resume)
        if rec is not None and rec.state == "granted":
            self._beat(rec, now)
            return rec
        rec = self._record(req, req.resume, now, local=local, resumed=True, not_before=None, deadline=None)
        cands, why = self._candidates(rec)  # the work is already running: account for it where it is likeliest
        self._grant(rec, now, cands[0] if cands else None, why=why)
        self._beat(rec, now)  # the work is running: it has, in effect, just heartbeaten
        log.info("lease_resumed", lease=rec.lease_id, tenant=rec.tenant, kind=rec.kind, node=rec.node)
        return rec

    def _candidates(self, rec: LeaseRecord) -> tuple[list[Candidate], str | None]:
        manifest = self.tenants.get(rec.tenant)
        return candidates(
            rec,
            self._constraints.get(rec.lease_id, GpuConstraints()),
            manifest.node if manifest else None,
            self.config,
            self._nodes(),
            Counter(self._services.get(o.lease_id) for o in self._granted()),
            local=rec.lease_id not in self._remote,
        )

    def _granted(self) -> list[LeaseRecord]:
        return [o for o in self.leases.values() if o.state == "granted"]

    def _leaving(self) -> set[str]:
        """Ids of the residents being evicted. A plan stays here until :meth:`evictions_done`, even when its lease is
        resumed or forgotten meanwhile: the evictor may be unloading one of them right now, and a lease granted against
        that model would have to load it again."""
        return set().union(*self._evicting.values())

    def _grant(self, rec: LeaseRecord, now: datetime, where: Candidate | None, *, why: str | None = None) -> None:
        state = self._nodes().get(where.node) if where else None
        fits, admissible = (
            _fit(where.node, state, rec, self._granted(), leaving=self._leaving()) if where else (None, None)
        )
        rec.state = "granted"
        rec.node = where.node if where else None
        rec.device = where.device if where else None
        rec.base_url = where.base_url if where else None
        rec.fits, rec.admissible_mb = fits, admissible
        if why is None and fits is False:
            why = "observe-only: granted without admission" if self.config.admission == "observe" else None
        rec.reason = why
        rec.granted_at = rec.active_at = now
        # Until the first heartbeat a grant lives only FIRST_BEAT_S (or half its TTL, if longer, so a client that
        # beats every ttl/3 is never reclaimed early).
        rec.expires_at = now + timedelta(seconds=min(rec.ttl_s, max(FIRST_BEAT_S, rec.ttl_s / 2)))
        # A resumed lease may have been on a service before it ended: it is where this grant puts it, or nowhere.
        self._services.pop(rec.lease_id, None)
        if where:
            self._services[rec.lease_id] = where.service
            key = (where.node, self._use_key(rec) if where.service else _model_key(target_model(rec.target)) or "")
            self._last_class[key], self._last_grant[key] = rec.priority, now
        log.info(
            "lease_granted",
            lease=rec.lease_id,
            tenant=rec.tenant,
            kind=rec.kind,
            target=rec.target,
            priority=rec.priority,
            node=rec.node,
            vram_mb=rec.vram_mb,
            fits=rec.fits,
            waited_s=(now - rec.created_at).total_seconds(),
            reason=rec.reason,
        )
        self._changed(rec)

    # --- admission -----------------------------------------------------------------------------------------------

    def _queue(self, now: datetime) -> list[LeaseRecord]:
        """Queued leases that may start now, in the order they are served.

        By class, raised one class per ``AGING_S`` waited so nothing starves; within a class, the tenant holding the
        fewest grants first, so one busy tenant cannot hog it; then arrival. While preemption by priority is on, waiting
        lifts a lease no higher than ``batch``: it never ties or passes a fresh ``interactive`` one. A ``background``
        lease aged to ``batch`` still goes after a ``batch`` one: ahead of it, its reservation would keep that request,
        which may ask lower leases to yield, from asking anybody.
        """
        holding = Counter(o.tenant for o in self.leases.values() if o.state == "granted")
        ready = [r for r in self.leases.values() if r.state == "queued" and (not r.not_before or r.not_before <= now)]
        ceiling = _rank("batch") if self._preempting() else None

        def aged(r: LeaseRecord) -> int:
            rank = _rank(r.priority) - int((now - r.created_at).total_seconds() // AGING_S)
            return max(rank, ceiling) if ceiling is not None and r.priority in _YIELDING_CLASSES else rank

        def asked_for(r: LeaseRecord) -> int:
            """Splits the tie at ``batch`` between the yielding classes; every other tie is as with preemption off."""
            return _rank(r.priority) if ceiling is not None and r.priority in _YIELDING_CLASSES else 0

        ready.sort(key=lambda r: (aged(r), asked_for(r), holding[r.tenant], r.created_at))
        return ready

    def _reserve(self, reserved: Counter[str], rec: LeaseRecord, node: str) -> None:
        """Hold back what *rec* will take on *node*, not its full ``vram_mb``.

        Admission fits a lease with :func:`_need`: the working set when its model is already resident, less memory
        its tenant already holds. Reserving the full footprint keeps a smaller lease behind it off that room, or
        sends it to evict for memory this one will not use.
        """
        state = self._nodes().get(node)
        reserved[node] += _need(rec, state, self._granted(), self._leaving()) if state is not None else rec.vram_mb

    def _serve_queue(self, now: datetime) -> None:
        told = dict(self._yield_by)  # grace clocks already running
        self._withdraw_asks()
        reserved: Counter[str] = Counter()  # node -> MB claimed by queued leases ahead
        for rec in self._queue(now):
            if rec.state != "queued":
                continue  # served already, by a pass an evictor that finished at once started inside this one
            if rec.deadline and rec.deadline <= now:  # passed since the last tick: refuse it, as tick() would
                self._end(rec, "refused", now, reason="deadline passed while queued")
                continue
            if rec.lease_id in self._evicting:
                if rec.node:
                    self._reserve(reserved, rec, rec.node)
                continue
            self._admit(rec, now, reserved)
        self._withdraw_asks()  # a waiter granted or moved to another node in this pass
        # A lease taken over by another waiter in this pass was never off the hook: its grace runs on, not anew.
        for holder_id, by in told.items():
            if holder_id in self._preempt and (holder := self.leases.get(holder_id)) and holder.expires_at:
                self._yield_by[holder_id] = by
                if by > self._clock():  # past it, tick() decides
                    holder.expires_at = min(holder.expires_at, by)

    def _admit(self, rec: LeaseRecord, now: datetime, reserved: Counter[str]) -> None:
        cands, why = self._candidates(rec)
        if not cands:
            self._grant(rec, now, None, why=why)  # nothing vramstoker manages: the caller uses its own URL
            return
        if self.config.admission == "observe":
            self._observe_preemption(rec, cands, now)
            self._grant(rec, now, cands[0])
            return

        nodes, granted, leaving = self._nodes(), self._granted(), self._leaving()
        for c in cands:
            fits, _ = _fit(c.node, nodes.get(c.node), rec, granted, reserved[c.node], leaving)
            if fits is not False:  # fits, or no ledger to say otherwise (agent down): fail open
                self._grant(rec, now, c)
                return

        # Whether it could ever fit is asked with the model counted as loaded wherever it is, leaving or not: an
        # eviction that fails leaves it there.
        caps = [_capacity(nodes.get(c.node), self.config, c.node) for c in cands]
        if all(cap is not None for cap in caps) and all(
            _need(rec, nodes[c.node], granted) > cap for c, cap in zip(cands, caps, strict=True)
        ):
            self._end(
                rec, "refused", now, reason=f"needs {rec.vram_mb} MB; the most any candidate offers is {max(caps)} MB"
            )
            return

        plans = self._eviction_plans(rec, cands, now, granted, reserved)
        if plans and self._evict is not None:  # no evictor: nothing would ever finish the plan, so wait instead
            _, _, c, victims, short = min(plans, key=lambda p: (p[0], p[1]))
            ids = [v.id for v in victims]
            self._evicting[rec.lease_id] = set(ids)
            self._withdraw_asks(covered=rec.lease_id)  # the plan makes room with every lease still granted
            rec.node = c.node
            self._say(rec, f"evicting {', '.join(v.id.split('/', 1)[1] for v in victims)} on {c.node} for {short} MB")
            self._reserve(reserved, rec, c.node)
            log.info("admission_evicting", lease=rec.lease_id, node=c.node, short_mb=short, residents=ids)
            try:
                self._evict(rec.lease_id, ids)
            except Exception:  # noqa: BLE001 - a plan that never started has nobody to call evictions_done
                # Left in _evicting, _serve_queue would skip this lease, and its residents would stay out of every
                # other plan, until it expired. Drop the plan: the next pass plans again.
                log.exception("admission_evict_not_started", lease=rec.lease_id, node=c.node, residents=ids)
                self._evicting.pop(rec.lease_id, None)
                self._say(rec, f"waiting on {c.node}: the eviction of {', '.join(ids)} could not start")
            return

        if self._ask_to_yield(rec, cands, now, granted, reserved):
            return

        def still_short(c: Candidate) -> int:
            """What the node would still lack once the leases granted on it are released: wait where that frees it."""
            state = nodes[c.node]
            need = _need(rec, state, granted, leaving)
            if state.ledger is None:
                return need
            # _fit clamps remaining room to 0, which would hide how far over the ledger already is. After the
            # granted leases leave, only the queue head's reservation still holds.
            return max(0, need - max(0, state.ledger.admissible_mb - reserved[c.node]))

        first = min(cands, key=still_short)  # ties keep placement order
        _, admissible = _fit(first.node, nodes.get(first.node), rec, granted, reserved[first.node], leaving)
        rec.node = first.node
        self._reserve(reserved, rec, first.node)  # the head's reservation: nothing lower takes what it will use
        self._say(
            rec,
            f"waiting for {_need(rec, nodes[first.node], granted, leaving) - (admissible or 0)} MB on {first.node}: "
            + ("nothing idle to evict" if self._evict is not None else "eviction is off"),
        )

    def _eviction_plans(
        self,
        rec: LeaseRecord,
        cands: list[Candidate],
        now: datetime,
        granted: list[LeaseRecord],
        reserved: Counter[str],
    ) -> list[tuple[tuple[int, int], int, Candidate, list[Resident], int]]:
        """``(cost, candidate order, candidate, victims, short)`` for each candidate where evicting makes room."""
        nodes, leaving = self._nodes(), self._leaving()
        plans = []
        for i, c in enumerate(cands):
            state = nodes[c.node]
            _, admissible = _fit(c.node, state, rec, granted, reserved[c.node], leaving)
            short = _need(rec, state, granted, leaving) - (admissible or 0)
            victims = self._plan(rec, c, state, short, granted, now)
            if victims:
                same = sum(1 for v in victims if self._class_of(v) == rec.priority)
                plans.append(((same, sum(v.vram_mb for v in victims)), i, c, victims, short))
        return plans

    # --- preemption by priority (ADR-0022) -----------------------------------------------------------------------

    def _preempting(self) -> bool:
        """Whether vramstoker acts: never in ``observe``, where nothing queues (and ``VRAMSTOKER_REPORT_ONLY`` forces that)."""
        return self.config.preempt_by_priority and self.config.admission == "enforce"

    def _room_after(
        self,
        rec: LeaseRecord,
        where: Candidate,
        state: NodeState,
        released: list[LeaseRecord],
        granted: list[LeaseRecord],
        reserved: int,
        now: datetime,
        unseen: int = 0,
    ) -> list[Resident] | None:
        """What would still have to be evicted for *rec* to fit on *where* once *released* are gone: ``[]`` for
        nothing, ``None`` when even that would not do.

        A service lease gives back its reservation; its model stays loaded until evicted. An in-process lease is
        counted as giving back its whole footprint. NVML decides in the end (ADR-0005): this only picks whom to ask.
        """
        leaving = self._leaving()
        gone = {o.lease_id for o in released}
        rest = [o for o in granted if o.lease_id not in gone]
        _, admissible = _fit(where.node, state, rec, rest, reserved, leaving)
        own = sum(max(0, o.vram_mb - _need(o, state, granted, leaving)) for o in released if o.target == IN_PROCESS)
        # A released in-process lease's memory is in `own`: its tenant must not be credited with holding it too.
        claims = [o for o in granted if o.lease_id not in gone or o.target == IN_PROCESS]
        short = _need(rec, state, claims, leaving) - (admissible or 0) - own - unseen
        if short <= 0:
            return []
        if self._evict is None:
            return None
        return self._plan(rec, where, state, short, rest, now, released=released)

    def _preemption(
        self,
        rec: LeaseRecord,
        cands: list[Candidate],
        now: datetime,
        granted: list[LeaseRecord],
        reserved: Counter[str],
    ) -> tuple[Candidate, list[LeaseRecord], list[Resident]] | None:
        """Where to make room for *rec*: the node, the leases to ask (besides any asked already) and what would then
        be evicted. None where asking nobody new, or nobody at all, is the answer."""
        nodes = self._nodes()
        best: tuple[tuple, Candidate, list[LeaseRecord], list[Resident]] | None = None
        for i, c in enumerate(cands):
            state = nodes.get(c.node)
            if state is None or state.ledger is None:
                continue
            here = [o for o in granted if o.node == c.node]
            asked = [o for o in here if o.lease_id in self._preempt]
            sticky = any(self._preempt[o.lease_id] == rec.lease_id for o in asked)
            eligible = sorted(
                (
                    o
                    for o in here
                    if o.lease_id not in self._preempt
                    and o.preemptible
                    and o.priority != "realtime"
                    and _rank(o.priority) > _rank(rec.priority)
                ),
                key=lambda o: (-_rank(o.priority), -(o.granted_at or now).timestamp()),  # lowest class, youngest
            )
            picked: list[LeaseRecord] = []
            victims = self._room_after(rec, c, state, asked, granted, reserved[c.node], now)
            for o in eligible:
                if victims is not None:
                    break
                picked.append(o)
                victims = self._room_after(rec, c, state, asked + picked, granted, reserved[c.node], now)
            if victims is None:
                continue
            for o in reversed(list(picked)):  # ask no more than it takes
                fewer = [p for p in picked if p is not o]
                left = self._room_after(rec, c, state, asked + fewer, granted, reserved[c.node], now)
                if left is not None:
                    picked, victims = fewer, left
            # A lease that just yielded here: before asking another, give NVML time to show the memory (ADR-0005), and
            # the model it left loaded time to be idle long enough for admission to evict it.
            freed = self._yielded_at.get(c.node)
            settle = self.config.admission_min_idle_s + self.config.evict_confirm_s
            if picked and freed and (now - freed).total_seconds() < settle:
                if not sticky:
                    continue
                picked = []  # keep what is asked already, so the waiter stays on this node
            lowest = min((_rank(o.priority) for o in picked), default=len(PRIORITY_CLASSES))
            cost = (not sticky, -lowest, len(picked), bool(victims), i)
            if best is None or cost < best[0]:
                best = (cost, c, picked, victims)
        if best is None:
            return None
        (not_sticky, *_), where, picked, victims = best
        return (where, picked, victims) if picked or not not_sticky else None

    def _ask_to_yield(
        self,
        rec: LeaseRecord,
        cands: list[Candidate],
        now: datetime,
        granted: list[LeaseRecord],
        reserved: Counter[str],
    ) -> bool:
        """For *rec*, which neither fits nor has an eviction plan: ask lower-class leases to yield. True when *rec* now
        waits for that; False leaves it to wait as before, with anything vramstoker would have asked only logged."""
        plan = self._preemption(rec, cands, now, granted, reserved)
        if plan is None:
            return False
        where, picked, victims = plan
        if not self._preempting():
            self._would_ask(rec, where, picked, victims)
            return False
        for o in picked:
            self._preempt[o.lease_id] = rec.lease_id
            o.yield_requested = True
            self.preemptions[(where.node, "asked")] += 1
            log.info(
                "lease_preempt_asked",
                lease=o.lease_id,
                tenant=o.tenant,
                node=o.node,
                waiting=rec.lease_id,
                waiting_tenant=rec.tenant,
                evict=[v.id for v in victims],
            )
            self._changed(o)
        asked = [o for o in granted if self._preempt.get(o.lease_id) == rec.lease_id]
        if not asked:
            return False
        how = "yield + evict" if victims else "yield"
        then = f", then evict {', '.join(v.id.split('/', 1)[1] for v in victims)}" if victims else ""
        rec.node = where.node
        self._reserve(reserved, rec, where.node)
        who = ", ".join(f"{o.tenant}/{o.kind} ({o.priority})" for o in asked)
        self._say(rec, f"waiting on {where.node}: {how}: asked {who} to yield{then}")
        return True

    def _ending_helps(self, lease_id: str, now: datetime) -> bool:
        """Whether ending this asked lease, with the others asked on its node, would still make room for its waiter.
        False too while a yield there is settling: NVML may not show that memory yet (ADR-0005)."""
        holder = self.leases[lease_id]
        waiter = self.leases.get(self._preempt[lease_id])
        state = self._nodes().get(holder.node)
        if waiter is None or waiter.state != "queued" or state is None or state.ledger is None:
            return False
        freed = self._yielded_at.get(holder.node)
        if freed and (now - freed).total_seconds() < self.config.admission_min_idle_s + self.config.evict_confirm_s:
            return False
        where = next((c for c in self._candidates(waiter)[0] if c.node == holder.node), None)
        granted = self._granted()
        asked = [o for o in granted if o.node == holder.node and o.lease_id in self._preempt]
        if where is None:
            return False
        # A holder whose memory NVML ties to no tenant shows as somebody else's process: count that as possibly theirs,
        # up to what is missing from their footprints, so a client that ignores the request is still ended.
        unclaimed = sum(r.vram_mb for r in state.residents if r.source == ResidentSource.PROCESS and not r.tenant)
        unseen = min(unclaimed, sum(_need(o, state, granted) for o in asked if o.target == IN_PROCESS))
        return self._room_after(waiter, where, state, asked, granted, 0, now, unseen) is not None

    def _would_ask(
        self, rec: LeaseRecord, where: Candidate, picked: list[LeaseRecord], victims: list[Resident]
    ) -> None:
        for o in picked:
            if (o.lease_id, rec.lease_id) in self._would:
                continue
            self._would.add((o.lease_id, rec.lease_id))
            self.preemptions[(where.node, "would_ask")] += 1
            log.info(
                "lease_would_yield",
                message=f"would ask lease {o.lease_id} to yield for {rec.lease_id}",
                lease=o.lease_id,
                tenant=o.tenant,
                node=where.node,
                waiting=rec.lease_id,
                waiting_tenant=rec.tenant,
                evict=[v.id for v in victims],
            )

    def _observe_preemption(self, rec: LeaseRecord, cands: list[Candidate], now: datetime) -> None:
        """``observe`` queues nothing, so the request that would have waited is one granted without fitting anywhere,
        with nothing to evict: log whom vramstoker would have asked for it."""
        nodes, granted, leaving, none = self._nodes(), self._granted(), self._leaving(), Counter()
        if any(_fit(c.node, nodes.get(c.node), rec, granted, leaving=leaving)[0] is not False for c in cands):
            return
        if self._eviction_plans(rec, cands, now, granted, none):
            return
        if plan := self._preemption(rec, cands, now, granted, none):
            self._would_ask(rec, *plan)

    def _withdraw_asks(self, covered: str | None = None) -> None:
        """Take back each ask whose waiting request is gone: released, dropped, granted, or moved to another node.
        Also those made for *covered*, a waiter that no longer needs them."""
        for holder_id, waiter_id in list(self._preempt.items()):
            holder, waiter = self.leases.get(holder_id), self.leases.get(waiter_id)
            if holder is None or holder.state != "granted":
                self._preempt.pop(holder_id)
                self._yield_by.pop(holder_id, None)
                continue
            if waiter_id != covered and waiter and waiter.state == "queued" and waiter.node == holder.node:
                continue
            self._preempt.pop(holder_id)
            if self._yield_by.pop(holder_id, None) and holder.last_heartbeat:
                holder.expires_at = holder.last_heartbeat + timedelta(seconds=holder.ttl_s)
            holder.yield_requested = holder_id in self._yield_since  # a stall may still be asking
            log.info("lease_preempt_withdrawn", lease=holder_id, tenant=holder.tenant, node=holder.node)
            self._changed(holder)

    def _say(self, rec: LeaseRecord, reason: str) -> None:
        if rec.reason != reason:
            rec.reason = reason
            self._changed(rec)

    def _class_of(self, r: Resident) -> str:
        """A resident takes the class of the last lease that used it; background if none has."""
        return self._last_class.get((r.node, _model_key(r.model) or r.service), "background")

    def _stoppable(self, r: Resident) -> bool:
        """A resident with no unload route (:func:`no_unload`) that admission may stop: ``evict_by: stop``, and a policy rule matching it enforced. A
        stop takes the whole service away (its clients fall back), so it is opted into per resident, observe first."""
        svc = next((s for s in self.config.services if s.id == r.service and s.node == r.node), None)
        rule = self.policy.rule_for(r)
        return bool(svc and svc.evict_by == "stop" and rule and rule[1].enforce)

    def _plan(
        self,
        rec: LeaseRecord,
        where: Candidate,
        state: NodeState,
        short: int,
        granted: list[LeaseRecord],
        now: datetime,
        released: list[LeaseRecord] | None = None,
    ) -> list[Resident] | None:
        """The fewest residents on *where* whose eviction frees *short* MB, or None if no set can.

        Eligible: freeable (through an adapter, or an external service vramstoker may stop: :meth:`_stoppable`), idle long
        enough, and not busy, pinned, under a live lease, being evicted, recently failed, already unloaded, the model
        asked for, or of a higher class than the request. A same-class resident must also have
        been idle, and loaded, for ``admission_same_class_idle_s``. Lower classes are taken first, then the longest
        idle; then any victim the rest already cover is dropped.

        *released* asks ahead: what could be evicted once those leases are gone (and are out of *granted*). Nobody is
        evicted on this answer, so a resident only they were using counts as idle, however busy it is now.
        """
        busy = self._leaving()
        here = [o for o in granted if o.node == where.node]
        in_use_models = {_model_key(target_model(o.target)) for o in here} - {None}
        in_use_services = {
            s.id
            for o in here
            for s in self.config.services_on(where.node)
            if s.id == self._services.get(o.lease_id) or s.answers(target_service(o.target))
        }
        wanted = _model_key(target_model(rec.target))
        mine = _rank(rec.priority)
        pending = {s.id for s in self.config.services_on(where.node) if s.pending}
        eligible: list[Resident] = []
        freed_keys = {self._use_key(o) for o in released or () if o.node == where.node}
        for r in state.residents:
            freed_up = self._resident_key(r) in freed_keys
            key = _model_key(r.model)
            failed = self._evict_failed.get(r.id)
            theirs = _rank(self._class_of(r))
            if (
                r.source == ResidentSource.PROCESS  # no adapter to evict it
                or r.service in pending  # vramstoker sends it nothing until an operator approves it
                or (r.tenant is not None and r.tenant == rec.tenant)  # the tenant's own: evicting it is self-defeating
                # Nor stop the very server the lease is to call.
                or (no_unload(r) and (r.service == where.service or not self._stoppable(r)))
                or (sleepable(r) and r.service == where.service)  # nor put it to sleep
                or wanted in _model_keys(r)  # it has the model this lease is for
                or (not freed_up and (r.busy or r.idle_s is None or r.idle_s < self.config.admission_min_idle_s))
                or r.id in busy
                or (failed and (now - failed).total_seconds() < EVICT_RETRY_S)
                or r.detail.get("model_state") in _FREED_STATES  # holds only a context: evicting frees nothing
                or any(fnmatch.fnmatchcase(r.id, pat) for pat in self.config.pinned)
                or self._pinned(r)
                or (key is not None and key in in_use_models)
                or (key is None and r.service in in_use_services)
                or theirs < mine  # a higher class than the request
            ):
                continue
            if (
                theirs == mine and not freed_up
            ):  # same class: only once it has settled, so two tenants cannot ping-pong the card
                loaded = self._last_grant.get((r.node, key or r.service))
                settle = self.config.admission_same_class_idle_s
                if r.idle_s < settle or (loaded and (now - loaded).total_seconds() < settle):
                    continue
            eligible.append(r)

        eligible.sort(key=lambda r: (-_rank(self._class_of(r)), -(r.idle_s or 0)))  # lowest class, then idlest
        victims: list[Resident] = []
        freed = 0
        for r in eligible:
            victims.append(r)
            freed += r.vram_mb
            if freed >= short:
                break
        else:
            return None
        for r in sorted(victims, key=lambda r: r.vram_mb):  # drop what the others already cover, smallest first
            if freed - r.vram_mb >= short:
                victims.remove(r)
                freed -= r.vram_mb
        return victims

    def evictions_done(self, lease_id: str, failed: list[str], confirmed: list[str] | None = None) -> None:
        """The broker finished evicting for *lease_id*: *failed* were not confirmed, *confirmed* were (None: the rest
        of the plan). A resident in neither was never tried (the lease left the queue, or the task was cancelled) and
        counts as nothing. Serve the queue again."""
        now = self._clock()
        plan = self._evicting.pop(lease_id, set())
        if confirmed is None:
            confirmed = [rid for rid in plan if rid not in failed]
        for outcome, rids in (("failed", failed), ("confirmed", confirmed)):
            for rid in rids:
                self.evictions[(rid.split("/", 1)[0], outcome)] += 1
        for rid in failed:
            self._evict_failed[rid] = now
        self._serve_queue(now)

    # --- the life of a lease -------------------------------------------------------------------------------------

    def get(self, lease_id: str) -> LeaseRecord | None:
        rec = self.leases.get(lease_id)
        if rec is not None:
            rec.last_poll = self._clock()
        return rec

    def position(self, rec: LeaseRecord) -> int | None:
        return self.positions().get(rec.lease_id) if rec.state == "queued" else None

    def positions(self) -> dict[str, int]:
        """Every queued lease's place in the queue, by lease id: 0 is served next."""
        now = self._clock()
        ready = self._queue(now)
        # Leases whose not_before is still ahead come after everything that may start now, soonest first.
        later = sorted(
            (r for r in self.leases.values() if r.state == "queued" and r not in ready),
            key=lambda r: (r.not_before or now, r.created_at),
        )
        return {r.lease_id: i for i, r in enumerate(ready + later)}

    def heartbeat(self, lease_id: str, hb: Heartbeat) -> HeartbeatReply | None:
        """``None`` (404) for an unknown or expired lease: the client then re-attaches with ``resume``."""
        rec = self.leases.get(lease_id)
        if rec is None or rec.state == "expired":
            return None
        now = self._clock()
        shown = (rec.peak_vram_mb, rec.progress, rec.stage)
        if hb.peak_vram_mb is not None:
            _client_peak(rec, hb.peak_vram_mb)
        # getattr: cortex before lease_version 1.1 has no progress on Heartbeat.
        if (progress := getattr(hb, "progress", None)) is not None:
            rec.progress = progress
        if (stage := getattr(hb, "stage", None)) is not None:
            rec.stage = stage
        if rec.state == "granted":
            if lease_id in self._preempt:  # this reply tells it: from here the lease is not extended past the grace
                self._yield_by.setdefault(lease_id, now + timedelta(seconds=self.config.yield_grace_s))
            self._beat(rec, now)
        if (rec.peak_vram_mb, rec.progress, rec.stage) != shown:
            if rec.state == "granted":
                self._active(rec, now)  # the work reported something new: it is working
            if self._on_change is not None:
                self._on_change(rec)  # the dashboard only; not _changed, which would wake a long poll for nothing
        return HeartbeatReply(
            state=rec.state,
            ttl_s=rec.ttl_s,
            yield_requested=rec.yield_requested,
            reason=(PREEMPT_REASON if lease_id in self._preempt else YIELD_REASON)
            if rec.yield_requested and rec.state == "granted"
            else (rec.reason if rec.state != "granted" else None),
        )

    def _beat(self, rec: LeaseRecord, now: datetime) -> None:
        rec.heartbeats += 1
        rec.last_heartbeat = now
        rec.expires_at = now + timedelta(seconds=rec.ttl_s)
        if (by := self._yield_by.get(rec.lease_id)) and by > now:
            rec.expires_at = min(rec.expires_at, by)

    def release(self, lease_id: str, rel: LeaseRelease) -> LeaseRecord | None:
        rec = self.leases.get(lease_id)
        if rec is None:
            return None
        if rel.peak_vram_mb is not None:
            _client_peak(rec, rel.peak_vram_mb)
        elif rec.state == "granted":
            self._sample_own(rec)  # the last poll's figure, in case the lease was shorter than a tick
        if rec.active:
            rec.outcome, rec.detail = rel.outcome, rel.detail
            reason = "cancelled while queued" if rec.state == "queued" else None
            self._end(rec, "released", self._clock(), reason=reason)
            self._serve_queue(self._clock())
        return rec

    def tick(self) -> None:
        """Advance time: grant what may now start, expire, drop and prune. The broker calls this every second."""
        now = self._clock()
        # Who is past the grace is judged together, before any of them ends and leaves memory NVML still shows.
        due = {lease_id for lease_id, by in self._yield_by.items() if by <= now}
        ending = {lease_id for lease_id in due if self._ending_helps(lease_id, now)}
        for lease_id in due - ending:  # still asked, but alive for as long as it heartbeats
            holder = self.leases[lease_id]
            holder.expires_at = holder.last_heartbeat + timedelta(seconds=holder.ttl_s)
        for rec in list(self.leases.values()):
            if rec.state == "queued":
                if rec.deadline and rec.deadline <= now:
                    self._end(rec, "refused", now, reason="deadline passed while queued")
                elif (
                    not self._polling[rec.lease_id]  # a long poll held open longer than the limit is still a poll
                    and rec.last_poll
                    and (now - rec.last_poll).total_seconds() > max(UNPOLLED_MIN_S, 2 * rec.wait_s)
                ):
                    self._end(rec, "expired", now, reason="nobody polled the queued request")
            elif rec.state == "granted" and rec.lease_id in ending:
                why = f"preempted: did not yield within {self.config.yield_grace_s:g} s to a higher-priority lease"
                self._reclaimed[rec.lease_id] = (now, why)
                self._end(rec, "refused", now, reason=why, how="preempted")
            elif rec.state == "granted" and rec.expires_at and rec.expires_at <= now:
                why = "no heartbeat since the grant" if rec.heartbeats == 0 else "no heartbeat within the TTL"
                self._end(rec, "expired", now, reason=why)
            elif rec.state == "granted":
                self._watch(rec, now)
                if rec.state == "granted" and self._sample_own(rec) and self._on_change is not None:
                    self._on_change(rec)  # the dashboard only, like a heartbeat's figures
            elif not rec.active and rec.ended_at and (now - rec.ended_at).total_seconds() > RETAIN_S:
                self._forget(rec, now)
        for lid, (when, _) in list(self._reclaimed.items()):
            if (now - when).total_seconds() > OWNER_KEEP_S:
                del self._reclaimed[lid]
        for lid, (_, when) in list(self._owner.items()):
            if (now - when).total_seconds() > OWNER_KEEP_S:
                del self._owner[lid]
        self._serve_queue(now)

    # --- footprint ---------------------------------------------------------------------------------------------

    def _sample_own(self, rec: LeaseRecord) -> bool:
        """Raise a granted in-process lease's broker peak to what its tenant's own processes hold now (#39).

        A containerised client cannot read its own VRAM (NVML lists host PIDs), so vramstoker, which sees them, fills in.
        Never over a client figure. True when the figure changed.
        """
        if rec.target != IN_PROCESS or rec.node is None or rec.peak_source == "client":
            return False
        state = self._nodes().get(rec.node)
        if state is None or not state.reachable:
            return False
        own = sum(r.vram_mb for r in state.residents if r.source == ResidentSource.PROCESS and r.tenant == rec.tenant)
        if not own or own <= (rec.peak_vram_mb or 0):
            return False
        rec.peak_vram_mb, rec.peak_source = own, "broker"
        return True

    # --- stalls --------------------------------------------------------------------------------------------------

    def _working(self, rec: LeaseRecord, state: NodeState | None) -> bool:
        """Does the node show GPU work under *rec* now? Its resident busy or just used; with none, any GPU load."""
        if state is None or not state.reachable:
            return True  # no view: never call a lease stalled on missing data
        key = self._use_key(rec)
        mine = [r for r in state.residents if self._resident_key(r) == key]
        if mine:
            return any(r.busy or (r.idle_s is not None and r.idle_s < RECENT_USE_S) for r in mine)
        return bool(state.gpu and state.gpu.util_pct)

    def _active(self, rec: LeaseRecord, now: datetime) -> None:
        rec.active_at = now
        if rec.stalled_at is not None:
            rec.stalled_at, rec.yield_requested = None, rec.lease_id in self._preempt
            self._yield_since.pop(rec.lease_id, None)
            log.info("lease_unstalled", lease=rec.lease_id, tenant=rec.tenant, kind=rec.kind, node=rec.node)
            self._changed(rec)

    def _blocking(self, rec: LeaseRecord) -> bool:
        return any(o.state == "queued" and o.node == rec.node for o in self.leases.values())

    def _watch(self, rec: LeaseRecord, now: datetime) -> None:
        """Mark a granted lease stalled after ``lease_stall_s`` without GPU activity; ask it to yield, or reclaim it."""
        limit = self.config.lease_stall_s
        if limit is None or rec.node is None:
            return
        if self._working(rec, self._nodes().get(rec.node)):
            self._active(rec, now)
            return
        quiet = (now - (rec.active_at or rec.granted_at or now)).total_seconds()
        if quiet < limit:
            return
        if rec.stalled_at is None:
            rec.stalled_at = now
            log.warning(
                "lease_stalled", lease=rec.lease_id, tenant=rec.tenant, kind=rec.kind, node=rec.node, quiet_s=quiet
            )
            self._changed(rec)
        blocking = self._blocking(rec)
        if blocking != (rec.lease_id in self._yield_since):
            rec.yield_requested = blocking or rec.lease_id in self._preempt
            if blocking:
                self._yield_since[rec.lease_id] = now
                log.info("lease_yield_requested", lease=rec.lease_id, tenant=rec.tenant, node=rec.node)
            else:
                self._yield_since.pop(rec.lease_id, None)
            self._changed(rec)
        # The reclaim clock runs from the yield request, not the stall: a lease stalled long before anyone queued
        # still gets lease_stall_s / 2 of heartbeat replies asking it to yield before it is taken back.
        asked = self._yield_since.get(rec.lease_id)
        if blocking and self.config.lease_stall_reclaim and asked and (now - asked).total_seconds() >= limit / 2:
            why = f"reclaimed: no GPU activity for {int(quiet // 60)} min"
            self._reclaimed[rec.lease_id] = (now, why)
            self._end(rec, "refused", now, reason=why, how="reclaimed")

    def _end(
        self, rec: LeaseRecord, state: LeaseState, now: datetime, *, reason: str | None = None, how: str | None = None
    ) -> None:
        if rec.state == "granted" and rec.node:
            self._last_used[(rec.node, self._use_key(rec))] = now
        rec.state, rec.ended_at, rec.expires_at = state, now, None
        self._yield_since.pop(rec.lease_id, None)
        self._yield_by.pop(rec.lease_id, None)
        if self._preempt.pop(rec.lease_id, None) and rec.node:
            self._yielded_at[rec.node] = now
        if reason:
            rec.reason = reason
        how = how or (rec.outcome if state == "released" and rec.outcome else state)
        self.ended[(rec.tenant, rec.kind, how)] += 1
        held = (now - rec.granted_at).total_seconds() if rec.granted_at else None
        log.info(
            "lease_ended",
            lease=rec.lease_id,
            tenant=rec.tenant,
            kind=rec.kind,
            node=rec.node,
            state=state,
            outcome=rec.outcome,
            held_s=held,
            peak_vram_mb=rec.peak_vram_mb,
            peak_source=rec.peak_source,
            reason=rec.reason,
        )
        self._changed(rec)

    def _forget(self, rec: LeaseRecord, now: datetime) -> None:
        self.leases.pop(rec.lease_id, None)
        self._services.pop(rec.lease_id, None)
        self._constraints.pop(rec.lease_id, None)
        self._remote.discard(rec.lease_id)
        self._owner[rec.lease_id] = (rec.tenant, now)
        self._would = {pair for pair in self._would if rec.lease_id not in pair}
        # Only its own entry: a resumed record carries its request_id without owning it, and a newer lease made under
        # that id must stay the answer to a retry.
        if rec.request_id and self._by_request.get((rec.tenant, rec.request_id)) == rec.lease_id:
            del self._by_request[(rec.tenant, rec.request_id)]

    # --- change notification -------------------------------------------------------------------------------------

    def _changed(self, rec: LeaseRecord) -> None:
        event = self._waiters.pop(rec.lease_id, None)
        if event is not None:
            event.set()
        if self._on_change is not None:
            self._on_change(rec)

    async def wait(self, lease_id: str, wait_s: float) -> LeaseRecord | None:
        """The lease, once its state changes or *wait_s* elapses (a long poll). ``None`` when unknown."""
        rec = self.get(lease_id)
        if rec is None or wait_s <= 0 or rec.state != "queued":
            return rec
        event = self._waiters.setdefault(lease_id, asyncio.Event())
        self._polling[lease_id] += 1
        try:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(event.wait(), wait_s)
        finally:
            self._polling[lease_id] -= 1
            if self._polling[lease_id] <= 0:
                del self._polling[lease_id]
                if self._waiters.get(lease_id) is event and not event.is_set():
                    del self._waiters[lease_id]  # the last poll timed out: _changed would never pop it
        return self.get(lease_id)

    # --- views ---------------------------------------------------------------------------------------------------

    def service_of(self, lease_id: str) -> str | None:
        """The service a granted lease was placed on; None for an in-process lease or one placed nowhere."""
        return self._services.get(lease_id)

    def _use_key(self, rec: LeaseRecord) -> str:
        placed = self._services.get(rec.lease_id)
        if placed and any(s.id == placed and s.adapter != "ollama" for s in self.config.services):
            return placed  # one resident for the whole service, whatever model the lease names: only Ollama lists them
        return _model_key(target_model(rec.target)) or placed or target_service(rec.target)

    @staticmethod
    def _resident_key(r: Resident) -> str:
        return _model_key(r.model) or r.service

    def tenant_of(self, r: Resident) -> str | None:
        """The tenant *r* belongs to (#36): its container matches a ``tenants`` entry in the broker config, or it is a
        process whose compose service is named after a tenant vramstoker knows (registered, configured, or leasing)."""
        container = r.detail.get("container")
        if container is None and r.source != ResidentSource.PROCESS:
            svc = next((s for s in self.config.services if s.id == r.service and s.node == r.node), None)
            container = svc.container if svc else None
        if container:
            for name, t in self.config.tenants.items():
                if any(fnmatch.fnmatchcase(container, pat) for pat in t.containers):
                    return name
        if r.source == ResidentSource.PROCESS and (
            r.service in self.tenants
            or r.service in self.config.tenants
            or any(o.tenant == r.service for o in self.leases.values() if o.active)
        ):
            return r.service
        return None

    def in_use(self, r: Resident) -> bool:
        """A granted lease is using *r* now (its model, or its service for a target with no model)."""
        key = self._resident_key(r)
        return any(o.state == "granted" and o.node == r.node and self._use_key(o) == key for o in self.leases.values())

    def last_used(self, r: Resident) -> datetime | None:
        """When the last lease on *r* ended, if any did since the broker started."""
        return self._last_used.get((r.node, self._resident_key(r)))

    def active(self, node: str | None = None) -> list[LeaseRecord]:
        return [r for r in self.leases.values() if r.active and (node is None or r.node == node)]


def _client_peak(rec: LeaseRecord, mb: int) -> None:
    """Record a caller's own peak (#39): it replaces a broker estimate, and only grows after that."""
    if rec.peak_source != "client":
        rec.peak_vram_mb, rec.peak_source = mb, "client"
    else:
        rec.peak_vram_mb = max(rec.peak_vram_mb or 0, mb)


def _merge(base: GpuConstraints, over: GpuConstraints) -> GpuConstraints:
    """The manifest kind's constraints, tightened by the request's but never loosened.

    The manifest is a floor: a request may add a constraint the kind leaves unset or raise ``min_cc``, but cannot move
    a pinned ``node``, lower ``min_cc`` or drop ``bf16``.
    """
    floors = [cc for cc in (base.min_cc, over.min_cc) if cc is not None]
    return GpuConstraints(
        node=base.node if base.node is not None else over.node,
        min_cc=max(floors) if floors else None,
        bf16=True if (base.bf16 or over.bf16) else (base.bf16 if base.bf16 is not None else over.bf16),
    )
