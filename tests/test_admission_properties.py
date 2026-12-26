"""Property tests for admission's pure parts (#110): the eviction plan, the fit arithmetic and the queue's order.

Each test states the rule in its own words (``_evictable`` below is the test's copy of who may be evicted, not the
code's) and lets hypothesis generate the residents, leases and clocks. The example tests in ``test_admission.py``
walk the known cases one by one; these check that no mix of them breaks a rule.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from argus_cortex.gpu_wire import IN_PROCESS, PRIORITY_CLASSES, LeaseRelease, LeaseRequest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from vramstoker.broker.config import BrokerConfig
from vramstoker.broker.leases import AGING_S, Candidate, LeaseBook, LeaseRecord, _fit, _need, _own_credit
from vramstoker.broker.policy import Policy
from vramstoker.models import GpuInfo, NodeLedger, NodeState, Resident, ResidentSource

NOW = datetime(2026, 11, 16, 12, tzinfo=UTC)
NODE = "n1"
CLASSES = list(PRIORITY_CLASSES)  # highest first
MODELS = [f"m{i}:7b" for i in range(5)]
# service id -> (adapter, how its residents are read)
SERVICES = {
    "ollama-n1": ("ollama", ResidentSource.OLLAMA),
    "xtts": ("argus-http", ResidentSource.ARGUS_HTTP),
    "tts2": ("argus-http", ResidentSource.ARGUS_HTTP),
    "comfyui": ("comfyui", ResidentSource.COMFYUI),
    "immich": ("external", ResidentSource.EXTERNAL),  # may be stopped (evict_by: stop), once a rule enforces it
    "frigate": ("external", ResidentSource.EXTERNAL),  # observe only
}
TENANTS = ["t1", "t2", "t3"]
RETRY_S = 60.0  # the test's own copy: a resident whose eviction was not confirmed is left alone this long


def config(**over) -> BrokerConfig:
    services = [
        {"id": sid, "node": NODE, "adapter": adapter, "base_url": f"http://{NODE}/{sid}"}
        | ({"container": sid} if adapter == "external" else {})
        | ({"evict_by": "stop"} if sid == "immich" else {})
        for sid, (adapter, _) in SERVICES.items()
    ]
    base = {"nodes": {NODE: {"agent_url": "http://n1:9110"}}, "services": services, "admission": "enforce"}
    # Tenants here have no manifest, and these tests ask for realtime: lift the default (interactive) ceiling.
    base["unregistered_priority_ceiling"] = "realtime"
    return BrokerConfig.model_validate(base | over)


def node_state(admissible: int | None, residents=(), name: str = NODE) -> NodeState:
    ledger = None
    if admissible is not None:
        ledger = NodeLedger(
            total_mb=24576,
            free_mb=max(0, admissible) + 512,
            reserve_mb=0,
            headroom_mb=512,
            resident_mb=sum(r.vram_mb for r in residents),
            unattributed_mb=0,
            admissible_mb=admissible,
        )
    gpu = GpuInfo(index=0, name="g", uuid=name, total_mb=24576, free_mb=0, used_mb=0)
    return NodeState(name=name, agent_url="", reachable=True, gpu=gpu, ledger=ledger, residents=list(residents))


def lease(lease_id: str, *, tenant="t1", target=IN_PROCESS, vram=0, model_mb=None, priority="interactive", **kw):
    kw.setdefault("state", "queued")
    kw.setdefault("created_at", NOW)
    return LeaseRecord(
        lease_id=lease_id,
        tenant=tenant,
        kind="default",
        target=target,
        vram_mb=vram,
        model_mb=model_mb,
        priority=priority,
        preemptible=False,
        ttl_s=60,
        **kw,
    )


# --- the eviction plan -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Spec:
    """One generated resident, and everything about it that decides whether it may be evicted."""

    service: str
    model: str | None
    source: ResidentSource
    vram: int
    idle: float | None
    busy: bool
    tenant: str | None
    model_state: str | None
    # (class, seconds ago, still granted) of the last lease on it; None: never leased, so it counts as background
    used: tuple[str, int, bool] | None
    pinned: str | None  # "config" (the broker's pinned list), "policy" (a keepalive pin) or None
    evicting: bool
    failed_ago: int | None  # seconds since an eviction of it was not confirmed

    @property
    def id(self) -> str:
        return f"{NODE}/{self.service}" + (f"/{self.model}" if self.model else "")

    @property
    def target(self) -> str:
        return f"ollama:{self.model}" if self.model else self.service

    def resident(self) -> Resident:
        return Resident(
            id=self.id,
            node=NODE,
            service=self.service,
            source=self.source,
            model=self.model,
            vram_mb=self.vram,
            idle_s=self.idle,
            busy=self.busy,
            tenant=self.tenant,
            detail={"model_state": self.model_state} if self.model_state else {},
        )


def rarely(*odd) -> st.SearchStrategy:
    """Usually None, now and then one of *odd*: most residents have nothing special about them, so most examples
    leave something to evict and each reason to spare one is seen on its own."""
    return st.one_of(st.none(), st.none(), st.none(), st.sampled_from([None, *odd]))


idle_times = st.sampled_from([900.0, 900.0, 900.0, 1200.0, 600.0, 300.0, 299.0, 60.0, 59.0, 0.0, None])
used = st.one_of(
    st.none(),
    st.tuples(
        st.sampled_from(CLASSES),
        st.sampled_from([900, 900, 900, 301, 300, 299, 60, 59, 0]),
        st.sampled_from([False, False, False, False, True]),
    ),
)


@st.composite
def specs(draw: st.DrawFn) -> list[Spec]:
    """Residents of one node, each with a distinct id."""
    places = [("ollama-n1", m) for m in MODELS] + [(s, None) for s in SERVICES if s != "ollama-n1"]
    places += [("proc-0", None)]
    out = []
    for service, model in draw(st.lists(st.sampled_from(places), unique=True, max_size=8)):
        process = service not in SERVICES
        out.append(
            Spec(
                service=service,
                model=model,
                source=ResidentSource.PROCESS if process else SERVICES[service][1],
                vram=draw(st.one_of(st.sampled_from([0, 1, 500, 1000, 2000, 4000]), st.integers(0, 8000))),
                idle=draw(idle_times),
                busy=bool(draw(rarely(True))),
                tenant=draw(rarely(*TENANTS)),
                model_state=draw(rarely("loaded", "unloaded", "cpu")),
                used=None if process else draw(used),
                pinned=draw(rarely("config", "policy")),
                evicting=bool(draw(rarely(True))),
                failed_ago=draw(rarely(0, 59, 60, 600)),
            )
        )
    return out


def _evictable(
    s: Spec, *, tenant: str, target: str, priority: str, stop_external: bool, min_idle: float, settle: float
):
    """The rule, in the test's words: may admission evict *s* for this request? (leases.py and INVARIANTS.md)"""
    if s.source == ResidentSource.PROCESS:
        return False  # nothing to ask to unload it
    if s.source == ResidentSource.EXTERNAL and not (s.service == "immich" and stop_external):
        return False
    if s.busy or s.pinned or s.evicting:
        return False
    if s.tenant is not None and s.tenant == tenant:
        return False  # the requesting tenant's own
    if s.idle is None or s.idle < min_idle:
        return False
    if s.failed_ago is not None and s.failed_ago < RETRY_S:
        return False
    if s.model_state in ("unloaded", "cpu"):
        return False  # holds only a context: evicting it frees nothing
    if s.model is not None and s.target == target:
        return False  # the model the request asked for
    theirs, mine = CLASSES.index(s.used[0] if s.used else "background"), CLASSES.index(priority)
    if s.used and s.used[2]:
        return False  # under a live lease
    if theirs < mine:
        return False  # a higher class than the request
    # A lower class may go; its own class only once it has settled (idle, and loaded, that long).
    settled = s.idle >= settle and (s.used is None or s.used[1] >= settle)
    return theirs > mine or settled


# Five times the profile's examples: a resident has a dozen ways to be spared, and each has to come up beside one
# that is not.
@settings(max_examples=settings.default.max_examples * 5)
@given(
    specs=specs(),
    short=st.one_of(st.integers(1, 12000), st.sampled_from([1, 500, 1000, 1001, 2000, 2500, 4000, 4001])),
    tenant=st.sampled_from(TENANTS),
    target=st.sampled_from([IN_PROCESS, "xtts", "comfyui", *(f"ollama:{m}" for m in MODELS)]),
    priority=st.sampled_from(CLASSES),
    stop_external=st.sampled_from([None, False, True]),
    min_idle=st.sampled_from([0.0, 60.0]),
    settle=st.sampled_from([0.0, 300.0]),
)
def test_an_eviction_plan_frees_enough_takes_no_more_than_it_needs_and_spares_who_it_must(
    specs: list[Spec], short, tenant, target, priority, stop_external, min_idle, settle
) -> None:
    policy = Policy()
    if stop_external is not None:
        policy = Policy.model_validate({"residents": [{"match": {"service": "immich"}, "enforce": stop_external}]})
    cfg = config(
        admission_min_idle_s=min_idle,
        admission_same_class_idle_s=settle,
        pinned=[s.id for s in specs if s.pinned == "config"],
    )
    clock = [NOW]
    view = {NODE: node_state(10**9)}  # room for everything while the history below is made
    policy_pins = {s.id for s in specs if s.pinned == "policy"}
    book = LeaseBook(
        cfg,
        lambda: view,
        clock=lambda: clock[0],
        evict=lambda lease_id, ids: None,
        pinned=lambda r: r.id in policy_pins,
        policy=policy,
    )
    # History through the book's own door: each resident's last lease, oldest first, released unless still running.
    for s in sorted((s for s in specs if s.used), key=lambda s: -s.used[1]):
        cls, ago, running = s.used
        clock[0] = NOW - timedelta(seconds=ago)
        rec = book.request(LeaseRequest(tenant="seed", target=s.target, vram_mb=1, priority=cls))
        assert (rec.state, rec.node) == ("granted", NODE)
        if not running:
            book.release(rec.lease_id, LeaseRelease())
    clock[0] = NOW
    # What only the broker's own eviction rounds leave behind.
    if any(s.evicting for s in specs):
        book._evicting["another-lease"] = {s.id for s in specs if s.evicting}
    for s in specs:
        if s.failed_ago is not None:
            book._evict_failed[s.id] = NOW - timedelta(seconds=s.failed_ago)

    residents = [s.resident() for s in specs]
    state = node_state(0, residents)
    view[NODE] = state
    want = lease("want", tenant=tenant, target=target, vram=short, priority=priority)
    plan = book._plan(want, Candidate(NODE, 0), state, short, book._granted(), NOW)

    by_id = {s.id: s for s in specs}
    ok = {
        s.id
        for s in specs
        if _evictable(
            s,
            tenant=tenant,
            target=target,
            priority=priority,
            stop_external=bool(stop_external),
            min_idle=min_idle,
            settle=settle,
        )
    }
    if sum(by_id[i].vram for i in ok) < short:
        assert plan is None  # no set of them frees enough
        return
    assert plan is not None
    ids = [r.id for r in plan]
    assert len(set(ids)) == len(ids) and set(ids) <= ok, f"evicts {set(ids) - ok}, which must be spared"
    freed = sum(r.vram_mb for r in plan)
    assert freed >= short
    for r in plan:
        assert freed - r.vram_mb < short, f"{r.id} is evicted for nothing: the others already free {short} MB"
    # No resident a granted lease is using, by the book's own account of use.
    assert not any(book.in_use(r) for r in plan)


# --- fit ---------------------------------------------------------------------------------------------------------


def _process(tenant: str | None, vram: int, i: int = 0) -> Resident:
    """A tenant's own process on the node (#36)."""
    return Resident(
        id=f"{NODE}/proc-{i}",
        node=NODE,
        service=f"proc-{i}",
        source=ResidentSource.PROCESS,
        vram_mb=vram,
        tenant=tenant,
    )


megabytes = st.one_of(st.sampled_from([0, 1, 512, 1000, 4000]), st.integers(0, 16000))


@st.composite
def lease_records(draw: st.DrawFn, lease_id: str, **fixed) -> LeaseRecord:
    vram = draw(megabytes)
    model_mb = draw(st.one_of(st.none(), st.integers(0, vram)))
    fields = {
        "tenant": draw(st.sampled_from(TENANTS)),
        "target": draw(st.sampled_from([IN_PROCESS, "xtts", *(f"ollama:{m}" for m in MODELS[:3])])),
        "node": draw(st.sampled_from([NODE, NODE, "n2", None])),
        "state": "granted",
    } | fixed
    return lease(lease_id, vram=vram, model_mb=model_mb, **fields)


@st.composite
def fit_worlds(draw: st.DrawFn, *, known: bool = False):
    """(node state or None, the lease asking, the leases granted, MB reserved for the queue's head). *known*: the
    node always has a ledger."""
    residents = [
        Resident(
            id=f"{NODE}/ollama-n1/{m}", node=NODE, service="ollama-n1", source=ResidentSource.OLLAMA, model=m, vram_mb=v
        )
        for m, v in draw(st.dictionaries(st.sampled_from(MODELS[:3]), megabytes, max_size=3)).items()
    ]
    residents += [
        _process(t, v, i)
        for i, (t, v) in enumerate(draw(st.lists(st.tuples(st.sampled_from([None, *TENANTS]), megabytes), max_size=3)))
    ]
    admissible = draw(st.one_of(st.integers(-2000, 20000), st.sampled_from([0, 4000])))
    if not known and draw(st.integers(0, 3)) == 0:
        admissible = None  # the agent is up but reports no GPU: no ledger
    state = node_state(admissible, residents)
    if not known and draw(st.integers(0, 5)) == 0:
        state = None  # the broker has not heard from the node
    granted = [draw(lease_records(f"g{i}")) for i in range(draw(st.integers(0, 5)))]
    rec = draw(lease_records("asking", state="queued", node=None))
    return state, rec, granted, draw(st.one_of(st.just(0), megabytes))


@given(fit_worlds())
@example(
    # Two leases of a tenant whose process holds 1000 MB: between them they are credited 1000 MB, not 1000 each.
    (
        node_state(4000, [_process("t1", 1000)]),
        lease("asking", tenant="t2", vram=512),
        [
            lease("a", tenant="t1", vram=800, state="granted", node=NODE),
            lease("b", tenant="t1", vram=800, state="granted", node=NODE),
        ],
        0,
    )
)
def test_what_a_lease_needs_and_what_a_node_admits_are_never_negative(world) -> None:
    state, rec, granted, reserved = world
    fits, admissible = _fit(NODE, state, rec, granted, reserved)
    if state is None or state.ledger is None:
        assert (fits, admissible) == (None, None)  # no ledger: no answer, and admission fails open
        return
    assert isinstance(fits, bool) and admissible is not None and admissible >= 0
    for o in [rec, *granted]:
        need, credit = _need(o, state, granted), _own_credit(o, state, granted)
        own = sum(r.vram_mb for r in state.residents if r.source == ResidentSource.PROCESS and r.tenant == o.tenant)
        assert 0 <= need <= o.vram_mb
        assert 0 <= credit <= own
        assert credit == 0 or o.target == IN_PROCESS  # only work that runs in the tenant's own process is credited
    assert fits == (_need(rec, state, granted) <= admissible)
    assert admissible <= max(0, state.ledger.admissible_mb)
    # Together, a tenant's in-process leases on the node are never credited more than its processes hold there.
    for tenant in TENANTS:
        own = sum(r.vram_mb for r in state.residents if r.source == ResidentSource.PROCESS and r.tenant == tenant)
        mine = [o for o in granted if o.tenant == tenant and o.node == NODE and o.target == IN_PROCESS]
        assert sum(o.vram_mb - _need(o, state, granted) for o in mine) <= own


@given(world=fit_worlds(known=True), extra=lease_records("extra"), more_reserved=megabytes)
@example(
    # A second lease of a tenant whose process already holds the first one's memory: the credit is shared.
    world=(node_state(1000, [_process("t1", 1000)]), lease("asking", tenant="t1", vram=800), [], 0),
    extra=lease("extra", tenant="t1", vram=800, state="granted", node=NODE),
    more_reserved=0,
)
def test_one_more_granted_lease_never_makes_room(world, extra: LeaseRecord, more_reserved: int) -> None:
    state, rec, granted, reserved = world
    fits, admissible = _fit(NODE, state, rec, granted, reserved)
    fits_after, admissible_after = _fit(NODE, state, rec, [*granted, extra], reserved)
    assert admissible_after <= admissible
    if extra.node == NODE:  # on this node it takes what it needs out of what is left
        assert admissible_after <= max(0, admissible - _need(extra, state, [*granted, extra]))
    assert not (fits is False and fits_after is True), "a lease that did not fit fits once another is granted"
    assert _need(rec, state, [*granted, extra]) >= _need(rec, state, granted)
    # Nor does a larger reservation for the queue's head.
    fits_reserved, admissible_reserved = _fit(NODE, state, rec, granted, reserved + more_reserved)
    assert admissible_reserved <= admissible and not (fits is False and fits_reserved is True)


@given(world=fit_worlds())
def test_fit_answers_exactly_when_there_is_a_ledger(world) -> None:
    state, rec, granted, reserved = world
    known = state is not None and state.ledger is not None
    assert (_fit(NODE, state, rec, granted, reserved) == (None, None)) == (not known)
    if state is not None:
        blind = state.model_copy(update={"ledger": None})
        assert _fit(NODE, blind, rec, granted, reserved) == (None, None)


def test_non_in_process_lease_does_not_reduce_own_credit() -> None:
    state = node_state(2000, [_process("t1", 1000)])
    svc_lease = lease("svc", tenant="t1", vram=600, target="ollama:m0:7b", state="granted", node=NODE)
    asking = lease("asking", tenant="t1", vram=800, target=IN_PROCESS)
    assert _own_credit(asking, state, [svc_lease]) == 1000


# --- the queue's order -------------------------------------------------------------------------------------------


@st.composite
def books(draw: st.DrawFn) -> tuple[LeaseBook, datetime, list[LeaseRecord]]:
    """A lease book holding generated leases in arrival order, the time it is read at, and those leases."""
    arrivals = sorted(
        draw(st.lists(st.one_of(st.integers(0, 3000), st.sampled_from([0, 299, 300, 600, 900, 1200])), max_size=10))
    )
    now = NOW + timedelta(seconds=(arrivals[-1] if arrivals else 0) + draw(st.sampled_from([0, 1, 299, 300, 1500])))
    book = LeaseBook(config(), dict, clock=lambda: now)
    records = []
    for i, at in enumerate(arrivals):
        gate = draw(st.sampled_from([None, None, None, -1, 0, 1, 600]))  # not_before, seconds from now
        rec = lease(
            f"l{i}",
            tenant=draw(st.sampled_from(TENANTS)),
            priority=draw(st.sampled_from(CLASSES)),
            state=draw(st.sampled_from(["queued", "queued", "queued", "granted", "released", "refused", "expired"])),
            created_at=NOW + timedelta(seconds=at),
            not_before=None if gate is None else now + timedelta(seconds=gate),
        )
        book.leases[rec.lease_id] = rec
        records.append(rec)
    return book, now, records


@given(books())
def test_the_queue_is_one_total_order_by_aged_class_then_fewest_grants_then_arrival(world) -> None:
    book, now, records = world
    queue = book._queue(now)
    ready = [r for r in records if r.state == "queued" and (r.not_before is None or r.not_before <= now)]

    holding = {t: sum(1 for r in records if r.state == "granted" and r.tenant == t) for t in TENANTS}

    def rank(r: LeaseRecord) -> tuple[int, int, datetime, int]:
        waited = (now - r.created_at).total_seconds()
        return (CLASSES.index(r.priority) - int(waited // AGING_S), holding[r.tenant], r.created_at, records.index(r))

    assert [r.lease_id for r in queue] == [r.lease_id for r in sorted(ready, key=rank)]

    # position() numbers every queued lease, those not yet due after the rest: 0, 1, 2, ... with no gap or repeat.
    queued = [r for r in records if r.state == "queued"]
    positions = {r.lease_id: book.position(r) for r in queued}
    assert sorted(positions.values()) == list(range(len(queued)))
    assert [positions[r.lease_id] for r in queue] == list(range(len(queue)))
    assert all(book.position(r) is None for r in records if r.state != "queued")


def _aged_and_new() -> tuple[LeaseBook, datetime, list[LeaseRecord]]:
    """A background lease that has waited four aging periods, and a realtime one that has just arrived."""
    now = NOW + timedelta(seconds=4 * AGING_S)
    book = LeaseBook(config(), dict, clock=lambda: now)
    records = [
        lease("old", priority="background", created_at=NOW),
        lease("new", tenant="t2", priority="realtime", created_at=now),
    ]
    book.leases.update({r.lease_id: r for r in records})
    return book, now, records


@given(books())
@example(_aged_and_new())
def test_waiting_puts_a_lease_of_any_class_ahead_of_later_arrivals_within_a_bounded_time(world) -> None:
    book, now, _ = world
    queue = book._queue(now)
    for i, later in enumerate(queue):
        for earlier in queue[i + 1 :]:
            # *earlier* was served after *later*: it cannot have arrived a whole class-climb before it. A lease of
            # class c is ahead of everything that arrives (c + 1) aging periods after it, so at most 4 x AGING_S.
            lead = (later.created_at - earlier.created_at).total_seconds()
            assert lead < (CLASSES.index(earlier.priority) + 1) * AGING_S <= len(CLASSES) * AGING_S
