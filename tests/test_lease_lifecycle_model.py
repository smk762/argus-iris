"""Model-based test of the lease lifecycle (#110): hypothesis runs random sequences of requests (new, retried and
``resume``), heartbeats, polls, releases, finished evictions, ticks and clock advances against a small model of what
each should do, and after every step checks the lease book against the model.

``LeaseBook`` takes its clock, node view and evictor as arguments, so this needs no server, GPU or agent. The example
tests walk the known paths one by one; this checks that no order of them breaks the rules of DESIGN.md ("Liveness",
"Admission"):

- a retried ``request_id`` is answered with the lease it already made, for as long as the book keeps that lease
- an ended lease stays ended, in the same state, until it is forgotten ``RETAIN_S`` later; only its own tenant's
  ``resume`` brings its id back, including after it was forgotten, and never for a lease reclaimed for stalling
- a granted lease expires exactly when its heartbeats stop for ``ttl_s`` (sooner before the first one); a queued one
  is dropped when nobody polls it, refused when its deadline passes, and never granted before ``not_before``
- with ``admission: enforce`` and a known ledger, the leases admission granted on a node never need more than the
  node admits (a ``resume`` and a grant made while the agent was down are let through by design); a model whose
  eviction is in flight for a queued lease does not count as loaded, until that lease is forgotten or resumed
- the evictor is only ever asked for residents admission may evict: idle long enough, not busy, not pinned, not the
  requesting tenant's own, not under a granted lease
- ``position()`` numbers the queued leases 0, 1, 2, ... with no gap or repeat
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest
from argus_cortex.gpu_wire import IN_PROCESS, PRIORITY_CLASSES, Heartbeat, LeaseRelease, LeaseRequest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule, run_state_machine_as_test

from vramstoker.broker.config import BrokerConfig
from vramstoker.broker.leases import LeaseBook, LeaseConflict
from vramstoker.models import GpuInfo, NodeLedger, NodeState, Resident, ResidentSource

START = datetime(2026, 11, 16, 12, tzinfo=UTC)
# The model's own copies of the rules, not the code's constants.
ENDED = frozenset({"refused", "expired", "released"})
FIRST_BEAT_S = 30.0  # a grant lives this long (or half its TTL, if longer) until its first heartbeat
UNPOLLED_S = 30.0  # a queued request nobody polled for 2 x wait_s (at least this) is dropped
RETAIN_S = 600.0  # an ended lease stays readable this long
MIN_IDLE_S = 60.0
STALL_S = 120.0

CAPACITY = {"n1": 6000, "n2": 4000}  # MB each node can ever hand out
HEADROOM = 512
CONFIG = BrokerConfig.model_validate(
    {
        "nodes": {n: {"agent_url": f"http://{n}:9110", "headroom_mb": HEADROOM} for n in CAPACITY},
        "services": [
            {"id": "ollama-n1", "node": "n1", "adapter": "ollama", "base_url": "http://n1:11434"},
            {"id": "ollama-n2", "node": "n2", "adapter": "ollama", "base_url": "http://n2:11434"},
            {"id": "xtts", "node": "n1", "adapter": "argus-http", "base_url": "http://n1:9150"},
        ],
        "admission": "enforce",
        "admission_min_idle_s": MIN_IDLE_S,
        "lease_stall_s": STALL_S,
        "lease_stall_reclaim": True,
        # Tenants here have no manifest, and these tests ask for realtime: lift the default (interactive) ceiling.
        "unregistered_priority_ceiling": "realtime",
    }
)
TENANTS = ("a", "b")
# "nowhere" is a target no configured service serves: granted with no node, for the caller's own URL.
TARGETS = ("ollama:old:7b", "ollama:new:7b", "ollama:big:13b", "xtts", IN_PROCESS, "nowhere")
PLACES = {"xtts": ("n1",), "nowhere": ()}  # where a target can run; every other target, on either node
RESIDENTS = (  # (node, service, model, MB)
    ("n1", "ollama-n1", "old:7b", 3000),
    ("n1", "xtts", None, 1500),
    ("n2", "ollama-n2", "big:13b", 2500),
)
RESIDENT_IDS = tuple(f"{n}/{s}" + (f"/{m}" if m else "") for n, s, m, _ in RESIDENTS)


@dataclass
class Known:
    """What the model remembers of one lease."""

    tenant: str
    ask: dict  # the request that made it, as the client would send it again
    state: str
    created_at: datetime
    last_poll: datetime
    alive_until: datetime | None = None  # granted: when it expires unless it heartbeats
    ended_at: datetime | None = None
    resumed: bool = False
    blind: bool = False  # granted on a node whose ledger was unknown (admission fails open)


@dataclass
class Step:
    """What the rule that just ran did, for the checks after it."""

    kind: str
    lease: str | None = None
    due: dict[str, str] = field(default_factory=dict)  # tick: lease id -> the state it must now be in


class LeaseLifecycle(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.now = START
        self.residents: dict[str, Resident] = {}
        for (node, service, model, mb), rid in zip(RESIDENTS, RESIDENT_IDS, strict=True):
            source = ResidentSource.OLLAMA if model else ResidentSource.ARGUS_HTTP
            self.residents[rid] = Resident(
                id=rid, node=node, service=service, source=source, model=model, vram_mb=mb, idle_s=900.0
            )
        self.pins: set[str] = set()
        self.blind: set[str] = set()  # nodes whose agent reports no ledger just now
        self.evicting: dict[str, list[str]] = {}  # lease id -> residents the evictor was asked for
        # Lease ids are random, so leases are always drawn in the order the model met them, never sorted by id.
        self.known: dict[str, Known] = {}
        self.gone: dict[str, Known] = {}  # forgotten by the book; a client may still resume one
        self.by_request: dict[tuple[str, str], str] = {}
        self.reclaimed: set[str] = set()
        self.book = LeaseBook(
            CONFIG,
            self.view,
            clock=lambda: self.now,
            evict=self.asked_to_evict,
            pinned=lambda r: r.id in self.pins,
        )

    # --- the world the book sees ---------------------------------------------------------------------------------

    def admissible(self, node: str) -> int:
        return CAPACITY[node] - sum(r.vram_mb for r in self.residents.values() if r.node == node)

    def view(self) -> dict[str, NodeState]:
        out = {}
        for node, cap in CAPACITY.items():
            residents = [r for r in self.residents.values() if r.node == node]
            free = self.admissible(node)
            ledger = NodeLedger(
                total_mb=cap + HEADROOM,
                free_mb=free + HEADROOM,
                reserve_mb=0,
                headroom_mb=HEADROOM,
                resident_mb=cap - free,
                unattributed_mb=0,
                admissible_mb=free,
            )
            out[node] = NodeState(
                name=node,
                agent_url="",
                reachable=True,
                gpu=GpuInfo(index=0, name="g", uuid=node, total_mb=cap + HEADROOM, free_mb=free, used_mb=cap - free),
                ledger=None if node in self.blind else ledger,
                residents=residents,
            )
        return out

    def asked_to_evict(self, lease_id: str, ids: list[str]) -> None:
        """The evictor: record the plan, and refuse one admission must never make."""
        rec = self.book.leases[lease_id]
        assert rec.state == "queued" and lease_id not in self.evicting and ids
        in_use = {  # (node, the model a granted lease runs, or the service of a target with no model)
            (o.node, o.target.partition(":")[2] or o.target)
            for o in self.book.leases.values()
            if o.state == "granted" and o.node
        }
        for rid in ids:
            r = self.residents.get(rid)
            assert r is not None and r.node == rec.node, f"{rid} is not a resident of {rec.node}"
            assert not r.busy, f"asked to evict {rid} while it is busy"
            assert rid not in self.pins, f"asked to evict {rid}, which is pinned"
            assert r.idle_s is not None and r.idle_s >= MIN_IDLE_S, f"asked to evict {rid}, idle only {r.idle_s} s"
            assert r.tenant is None or r.tenant != rec.tenant, f"asked to evict {rid} for its own tenant's lease"
            assert (r.node, r.model or r.service) not in in_use, f"asked to evict {rid} under a granted lease"
            # ... nor one an eviction is already running for, whatever became of the plan's lease
            assert all(rid not in plan for plan in self.evicting.values()), f"{rid} is already being evicted"
        self.evicting[lease_id] = list(ids)

    # --- what the model expects ----------------------------------------------------------------------------------

    def leaving(self) -> set[str]:
        """Residents an eviction is running for: until the evictor reports back, even when the plan's lease has been
        resumed or forgotten meanwhile."""
        return {rid for plan in self.evicting.values() for rid in plan}

    def need(self, k: Known, node: str, leaving: frozenset[str] | set[str] = frozenset()) -> int:
        """MB a granted lease adds to the node's ledger: its footprint, less its model if that is loaded there and
        not one of *leaving* (its memory is promised to the lease it is evicted for)."""
        model = k.ask["target"].partition(":")[2]
        loaded = bool(model) and any(
            r.node == node and r.model == model and rid not in leaving for rid, r in self.residents.items()
        )
        return k.ask["vram_mb"] - ((k.ask.get("model_mb") or 0) if loaded else 0)

    def never_fits(self, k: Known) -> bool:
        """No node that could run it could ever hold it, however much is evicted."""
        return all(self.need(k, n) > CAPACITY[n] for n in PLACES.get(k.ask["target"], tuple(CAPACITY)))

    def first_beat(self, ttl_s: float) -> datetime:
        return self.now + timedelta(seconds=min(ttl_s, max(FIRST_BEAT_S, ttl_s / 2)))

    def after(self, step: Step) -> None:
        """Compare every lease with what the model knew of it before *step*, and take in what changed."""
        assert set(self.book.leases) == set(self.known), "the book and the model disagree on which leases exist"
        granted_now = []
        for lease_id, k in self.known.items():
            rec = self.book.leases[lease_id]
            was, now = k.state, rec.state
            assert rec.tenant == k.tenant
            if step.kind == "tick" and lease_id in step.due:
                assert now == step.due[lease_id], f"{lease_id} was {was} and due to be {step.due[lease_id]}: is {now}"
            if was == now:
                continue
            mine = step.lease == lease_id
            if mine and step.kind == "resume":
                assert now == "granted" and lease_id not in self.reclaimed
            elif was in ENDED:
                raise AssertionError(f"{lease_id} had ended ({was}) and is now {now} after {step.kind}")
            elif was == "granted":
                if now == "released":
                    assert mine and step.kind == "release"
                elif now == "expired":  # only for silence, and only once it has lasted
                    assert step.kind == "tick" and k.alive_until is not None and self.now >= k.alive_until
                elif now == "refused":  # reclaimed for stalling: no GPU work under it while another waited
                    assert step.kind == "tick"
                    self.reclaimed.add(lease_id)
                else:
                    raise AssertionError(f"{lease_id} went from granted back to {now}")
            else:  # was queued
                if now == "granted":
                    assert step.kind in ("request", "release", "evictions_done", "tick")
                    not_before = k.ask.get("not_before")
                    assert not_before is None or not_before <= self.now, f"{lease_id} granted before its not_before"
                    deadline = k.ask.get("deadline")
                    assert deadline is None or deadline > self.now, f"{lease_id} granted after its deadline"
                    granted_now.append(lease_id)
                elif now == "released":
                    assert mine and step.kind == "release"
                elif now == "expired":  # dropped: nobody polled it
                    assert step.kind == "tick" and step.due.get(lease_id) == "expired"
                else:  # refused: its deadline passed, or no candidate could ever hold it
                    assert now == "refused" and step.kind in ("request", "release", "evictions_done", "tick")
                    deadline = k.ask.get("deadline")
                    if deadline is None or deadline > self.now:
                        assert self.never_fits(k), f"{lease_id} was refused, but a node could hold it"
            k.state = now
            if now == "granted":
                k.alive_until = rec.expires_at
                k.blind = rec.node in self.blind
            if now in ENDED:
                k.ended_at = self.now
                assert rec.ended_at == self.now and rec.expires_at is None
        for lease_id in granted_now:  # a new grant lives until its first heartbeat is due
            assert self.book.leases[lease_id].expires_at == self.first_beat(self.known[lease_id].ask["ttl_s"])

    # --- rules ---------------------------------------------------------------------------------------------------

    @rule(
        tenant=st.sampled_from(TENANTS),
        wants=st.sampled_from(TARGETS),
        vram_mb=st.sampled_from([0, 500, 1500, 1500, 3000, 3000, 3500, 5000, 7000]),
        weights=st.sampled_from([None, None, 0.5, 1.0]),  # the share of vram_mb that is model weights
        priority=st.sampled_from(PRIORITY_CLASSES),
        request_id=st.sampled_from([None, None, None, "r1", "r2", "r3"]),
        ttl_s=st.sampled_from([60.0, 600.0, 3600.0]),
        wait_s=st.sampled_from([0.0, 20.0, 300.0]),
        not_before=st.sampled_from([None, None, None, None, None, 100]),
        deadline=st.sampled_from([None, None, None, None, None, None, -1, 50, 400]),
    )
    def request(self, tenant, wants, vram_mb, weights, priority, request_id, ttl_s, wait_s, not_before, deadline):
        ask = {
            "tenant": tenant,
            "target": wants,
            "vram_mb": vram_mb,
            "model_mb": None if weights is None else int(vram_mb * weights),
            "priority": priority,
            "request_id": request_id,
            "ttl_s": ttl_s,
            "wait_s": wait_s,
            "not_before": None if not_before is None else self.now + timedelta(seconds=not_before),
            "deadline": None if deadline is None else self.now + timedelta(seconds=deadline),
        }
        made = self.by_request.get((tenant, request_id)) if request_id else None
        rec = self.book.request(LeaseRequest(**ask))
        if made is not None:  # a retry: the lease it already made, untouched, however the body differs this time
            assert rec.lease_id == made and rec is self.book.leases[made]
            assert rec.state == self.known[made].state
            self.known[made].last_poll = self.now
            self.after(Step("retry", made))
            return
        assert rec.lease_id not in self.known and rec.lease_id not in self.gone
        self.known[rec.lease_id] = Known(tenant, ask, "queued", self.now, self.now)
        if request_id:
            self.by_request[(tenant, request_id)] = rec.lease_id
        if ask["deadline"] is not None and ask["deadline"] <= self.now:
            assert rec.state == "refused"  # its deadline had passed already
        elif ask["not_before"] is not None:
            assert rec.state == "queued"
        elif PLACES.get(wants) == ():
            assert rec.state == "granted" and rec.node is None  # nothing vramstoker manages: nothing to wait for
        elif self.never_fits(self.known[rec.lease_id]) and not self.blind:
            assert rec.state == "refused"  # rather than queued for ever
        self.after(Step("request", rec.lease_id))

    @precondition(lambda self: self.known or self.gone)
    @rule(data=st.data(), as_owner=st.sampled_from([True, True, True, False]))
    def resume(self, data: st.DataObject, as_owner: bool) -> None:
        """The client re-attaches running work: its original request again, with ``resume=<lease id>``."""
        lease_id = data.draw(st.sampled_from(list(self.known) + list(self.gone)))
        k = self.known.get(lease_id) or self.gone[lease_id]
        tenant = k.tenant if as_owner else next(t for t in TENANTS if t != k.tenant)
        ask = k.ask | {"tenant": tenant, "resume": lease_id, "not_before": None, "deadline": None, "wait_s": 0.0}
        if not as_owner:
            with pytest.raises(LeaseConflict):  # another tenant's lease is neither re-attached nor replaced
                self.book.request(LeaseRequest(**ask))
            self.after(Step("conflict"))
            return
        rec = self.book.request(LeaseRequest(**ask))
        assert rec.lease_id == lease_id and rec is self.book.leases[lease_id]
        if lease_id in self.reclaimed:  # reclaimed for stalling: its keepalive's resume gets the refusal back
            assert rec.state == "refused" and not rec.active
            if lease_id not in self.known:
                self.gone.pop(lease_id)
                self.known[lease_id] = Known(tenant, k.ask | {"tenant": tenant}, "refused", self.now, self.now)
                self.known[lease_id].ended_at = self.now
            self.after(Step("refused-resume", lease_id))
            return
        assert rec.state == "granted"  # at once, whatever the book says
        assert rec.expires_at == self.now + timedelta(seconds=k.ask["ttl_s"])  # it has, in effect, just heartbeaten
        if lease_id not in self.known:
            self.gone.pop(lease_id)
            self.known[lease_id] = Known(tenant, k.ask | {"tenant": tenant}, "queued", self.now, self.now)
        k = self.known[lease_id]
        if k.state == "granted":  # still held: the resume is a heartbeat
            k.alive_until = rec.expires_at
            self.after(Step("heartbeat", lease_id))
            return
        assert rec.resumed
        k.resumed, k.ended_at = True, None
        self.after(Step("resume", lease_id))

    @precondition(lambda self: self.known)
    @rule(data=st.data(), progress=st.sampled_from([None, None, 0.25, 0.75]))
    def heartbeat(self, data: st.DataObject, progress: float | None) -> None:
        lease_id = data.draw(st.sampled_from(list(self.known)))
        k = self.known[lease_id]
        reply = self.book.heartbeat(lease_id, Heartbeat(progress=progress))
        if k.state == "expired":
            assert reply is None  # a 404: the client re-attaches with resume
        else:
            assert reply is not None and reply.state == k.state
            if k.state == "granted":
                k.alive_until = self.now + timedelta(seconds=k.ask["ttl_s"])
                assert self.book.leases[lease_id].expires_at == k.alive_until
        self.after(Step("heartbeat", lease_id))

    @precondition(lambda self: self.known)
    @rule(data=st.data())
    def poll(self, data: st.DataObject) -> None:
        lease_id = data.draw(st.sampled_from(list(self.known)))
        rec = self.book.get(lease_id)
        assert rec is not None and rec.state == self.known[lease_id].state
        self.known[lease_id].last_poll = self.now
        for unknown in ("", "no-such-lease", *self.gone):  # a 404, whatever is asked of it
            assert self.book.get(unknown) is None and self.book.heartbeat(unknown, Heartbeat()) is None
            assert self.book.release(unknown, LeaseRelease()) is None
        self.after(Step("poll", lease_id))

    @precondition(lambda self: self.known)
    @rule(data=st.data(), outcome=st.sampled_from(["ok", "failed", "cancelled"]))
    def release(self, data: st.DataObject, outcome: str) -> None:
        lease_id = data.draw(st.sampled_from(list(self.known)))
        was = self.known[lease_id].state
        rec = self.book.release(lease_id, LeaseRelease(outcome=outcome))
        assert rec is not None
        assert rec.state == ("released" if was in ("queued", "granted") else was)  # releasing an ended lease is a no-op
        self.after(Step("release", lease_id))

    @precondition(lambda self: self.evicting)
    @rule(data=st.data(), confirmed=st.booleans())
    def evictions_done(self, data: st.DataObject, confirmed: bool) -> None:
        """The broker finished a plan: the residents are gone and their memory is back, or none of it was confirmed."""
        lease_id = data.draw(st.sampled_from(list(self.evicting)))
        ids = self.evicting.pop(lease_id)
        if confirmed:
            for rid in ids:
                self.residents.pop(rid, None)
        self.book.evictions_done(lease_id, failed=[] if confirmed else ids)
        self.after(Step("evictions_done", lease_id))

    @rule(seconds=st.sampled_from([1, 31, 61, 121]))
    def advance(self, seconds: int) -> None:
        """Time passes with no tick: whatever comes next must not rely on one having run."""
        self.now += timedelta(seconds=seconds)

    @rule(seconds=st.sampled_from([0, 1, 10, 31, 61, 121, 301, 601]))
    def tick(self, seconds: int = 0) -> None:
        self.now += timedelta(seconds=seconds)
        due: dict[str, str] = {}
        forget = []
        for lease_id, k in self.known.items():
            deadline = k.ask.get("deadline")
            unpolled = (self.now - k.last_poll).total_seconds() > max(UNPOLLED_S, 2 * k.ask["wait_s"])
            silent = k.alive_until is not None and k.alive_until <= self.now
            if k.state == "queued" and deadline is not None and deadline <= self.now:
                due[lease_id] = "refused"
            elif (k.state == "queued" and unpolled) or (k.state == "granted" and silent):
                due[lease_id] = "expired"
            elif k.state in ENDED and (self.now - k.ended_at).total_seconds() > RETAIN_S:
                forget.append(lease_id)
        self.book.tick()
        for lease_id in forget:
            k = self.gone[lease_id] = self.known.pop(lease_id)
            rid = k.ask.get("request_id")
            if rid and self.by_request.get((k.tenant, rid)) == lease_id:
                del self.by_request[(k.tenant, rid)]
        self.after(Step("tick", due=due))

    @rule(
        rid=st.sampled_from(RESIDENT_IDS),
        busy=st.sampled_from([False, False, True]),
        idle_s=st.sampled_from([0.0, 59.0, 60.0, 900.0, 900.0]),
        pin=st.sampled_from([False, False, False, True]),
        agent=st.sampled_from([None, None, None, None, *sorted(CAPACITY)]),
        owner=st.sampled_from([None, None, None, *TENANTS]),
    )
    def the_world_changes(
        self,
        rid: str,
        busy: bool,
        idle_s: float,
        pin: bool = False,
        agent: str | None = None,
        owner: str | None = None,
    ) -> None:
        """A resident starts or stops work and is some tenant's own or nobody's, a pin is set or lifted, an agent
        stops or resumes reporting its ledger."""
        if rid in self.residents:
            update = {"busy": busy, "idle_s": idle_s, "tenant": owner}
            self.residents[rid] = self.residents[rid].model_copy(update=update)
        if pin:
            self.pins ^= {rid}
        if agent:
            self.blind ^= {agent}

    # --- what holds after every step -----------------------------------------------------------------------------

    @invariant()
    def a_retried_request_names_the_lease_it_made(self) -> None:
        for (tenant, request_id), lease_id in self.by_request.items():
            rec = self.book.leases[lease_id]
            assert (rec.tenant, rec.request_id) == (tenant, request_id)

    @invariant()
    def admitted_leases_fit_their_node(self) -> None:
        for node in CAPACITY:
            held = [k for i, k in self.known.items() if k.state == "granted" and self.book.leases[i].node == node]
            if node in self.blind or any(k.resumed or k.blind for k in held):
                continue  # no ledger to judge by, or a grant that by design never asked whether it fits
            leaving = self.leaving()
            needs = [self.need(k, node, leaving) for k in held]
            assert sum(needs) <= self.admissible(node) or not any(needs), (
                f"{node} admits {self.admissible(node)} MB; its granted leases need {needs}"
            )

    @invariant()
    def queue_positions_are_contiguous(self) -> None:
        queued = [r for r in self.book.leases.values() if r.state == "queued"]
        assert sorted(self.book.position(r) for r in queued) == list(range(len(queued)))
        assert all(self.book.position(r) is None for r in self.book.leases.values() if r.state != "queued")

    @invariant()
    def the_book_evicts_only_what_the_evictor_was_asked_for(self) -> None:
        for lease_id in self.book._evicting:
            assert lease_id in self.evicting, f"the book is evicting for {lease_id}, but no evictor was asked"

    @invariant()
    def an_active_lease_is_alive(self) -> None:
        for lease_id, rec in self.book.leases.items():
            assert rec.active == (rec.state in ("queued", "granted"))
            if rec.state == "granted":
                assert rec.expires_at is not None and rec.granted_at is not None
                assert rec.expires_at == self.known[lease_id].alive_until


def check(m: LeaseLifecycle) -> None:
    """Every invariant, for the pinned paths below (hypothesis checks them itself after each rule)."""
    m.a_retried_request_names_the_lease_it_made()
    m.admitted_leases_fit_their_node()
    m.queue_positions_are_contiguous()
    m.the_book_evicts_only_what_the_evictor_was_asked_for()
    m.an_active_lease_is_alive()


def test_lease_lifecycle_model() -> None:
    run_state_machine_as_test(LeaseLifecycle, settings=settings(stateful_step_count=50))


def test_a_queued_lease_is_not_granted_after_its_deadline() -> None:
    """Found by the model (#110), pinned: a lease whose deadline passed between two ticks was granted by the next
    request that served the queue."""
    m = LeaseLifecycle()
    ask = {"tenant": "a", "wants": "ollama:old:7b", "vram_mb": 0, "weights": None, "priority": "realtime"}
    ask |= {"request_id": None, "ttl_s": 60.0, "wait_s": 0.0}
    m.request(**ask, not_before=100, deadline=50)
    (late,) = m.known
    m.advance(121)
    m.request(**ask, not_before=None, deadline=None)  # serves the queue; no tick since the deadline passed
    assert m.book.leases[late].state == "refused"
    check(m)
    m.teardown()


def test_a_retried_request_keeps_its_lease_when_another_with_its_id_is_forgotten() -> None:
    """The model's rule for ``request_id``, on a path pinned here (#110): forgetting a lease record dropped the
    ``request_id`` it carried even when a newer lease had since been made under that id, so a retry of the newer
    request made a second lease."""
    m = LeaseLifecycle()
    ask = {"tenant": "a", "wants": "nowhere", "vram_mb": 0, "weights": None, "priority": "interactive"}
    ask |= {"request_id": "r1", "ttl_s": 60.0, "wait_s": 0.0, "not_before": None, "deadline": None}
    m.request(**ask)
    (first,) = m.known
    m.tick(61)  # never heartbeaten: expired
    m.tick(601)  # and forgotten, its request_id with it

    class Draw:  # stands in for hypothesis's data: always the first lease
        def draw(self, strategy):
            return first

    m.resume(Draw(), as_owner=True)  # the client re-attaches it, sending its original request again
    m.request(**(ask | {"ttl_s": 3600.0}))  # a new request under the same id makes a new lease, a long-lived one
    second = m.by_request[("a", "r1")]
    assert second != first
    m.tick(61)  # the resumed first expires again
    m.tick(601)  # ... and is forgotten a second time
    assert first not in m.book.leases and m.book.leases[second].state == "granted"
    m.request(**ask)  # the retry is answered with the second lease (the model checks it is not a third)
    assert set(m.book.leases) == {second}
    check(m)
    m.teardown()


def test_a_plan_outlives_its_forgotten_lease_until_the_evictor_reports() -> None:
    """One path through the model, pinned: forgetting a plan's lease (or resuming it) does not stop the evictor, so
    its resident stays out of every other plan until the evictor reports back."""
    m = LeaseLifecycle()
    ask = {"wants": "ollama:new:7b", "vram_mb": 3000, "weights": None, "priority": "interactive", "request_id": None}
    ask |= {"ttl_s": 60.0, "wait_s": 0.0, "not_before": None, "deadline": None}
    m.request(tenant="a", **ask)  # fits on neither node: an eviction is asked for
    (first,) = m.known
    m.tick(61)  # nobody polled it: dropped from the queue, its eviction still running
    m.tick(601)  # ... and forgotten
    assert first not in m.book.leases and first in m.book._evicting

    class Draw:  # stands in for hypothesis's data: always the first lease
        def draw(self, strategy):
            return first

    m.resume(Draw(), as_owner=True)
    leaving = set(m.evicting[first])
    m.request(tenant="b", **ask)  # the same shortfall, but that resident is already on its way out
    second = next(i for i in m.known if i != first)
    assert leaving.isdisjoint(m.evicting.get(second, ())) and m.book.leases[second].state == "queued"
    check(m)
    m.evictions_done(Draw(), confirmed=False)  # nothing was freed
    assert first not in m.book._evicting
    check(m)
    m.teardown()


def test_a_model_being_evicted_does_not_count_as_loaded() -> None:
    """Found in review of the model (#111), pinned: a lease for a model whose eviction was in flight for a queued
    lease was admitted as if the model were loaded, past the queued lease's reservation."""
    m = LeaseLifecycle()
    m.the_world_changes("n2/ollama-n2/big:13b", busy=True, idle_s=0.0)  # nothing on n2 may be evicted
    ask = {"request_id": None, "ttl_s": 600.0, "wait_s": 300.0, "not_before": None, "deadline": None}
    m.request(tenant="a", wants="ollama:new:7b", vram_mb=3000, weights=None, priority="realtime", **ask)
    (head,) = m.known
    assert m.evicting[head] == ["n1/ollama-n1/old:7b"]
    m.request(tenant="b", wants="ollama:old:7b", vram_mb=5000, weights=1.0, priority="background", **ask)
    later = next(i for i in m.known if i != head)
    assert m.book.leases[later].state == "queued"  # all of it is weights, and they are on their way out
    check(m)

    class Draw:  # stands in for hypothesis's data: always the head's plan
        def draw(self, strategy):
            return head

    m.evictions_done(Draw(), confirmed=True)
    assert (m.book.leases[head].state, m.book.leases[later].state) == ("granted", "queued")
    check(m)
    m.teardown()


def test_a_reclaimed_lease_cannot_be_resumed() -> None:
    """One path through the model, pinned: a stalled lease that blocks another is reclaimed, and stays refused when
    its keepalive resumes it, before and after the book has forgotten it."""
    m = LeaseLifecycle()
    ask = {"weights": None, "priority": "interactive", "request_id": None, "ttl_s": 3600.0, "wait_s": 300.0}
    ask |= {"not_before": None, "deadline": None}
    for rid in RESIDENT_IDS:
        m.the_world_changes(rid, busy=True, idle_s=0.0)  # nothing on either node may be evicted
    m.request(tenant="a", wants="ollama:new:7b", vram_mb=1500, **ask)  # takes what n1 has left
    (holder,) = m.known
    m.request(tenant="b", wants="xtts", vram_mb=3000, **ask)  # waits on n1 behind it
    waiter = next(i for i in m.known if i != holder)
    assert (m.known[holder].state, m.known[waiter].state) == ("granted", "queued")

    for seconds in (121, 61):  # stalled, asked to yield; then the yield ignored for lease_stall_s / 2
        m.advance(seconds)
        m.book.get(waiter)
        m.known[waiter].last_poll = m.now
        m.tick()
        check(m)
    assert m.known[holder].state == "refused" and holder in m.reclaimed

    class Draw:  # stands in for hypothesis's data: always the holder
        def draw(self, strategy):
            return holder

    m.resume(Draw(), as_owner=True)
    assert m.book.leases[holder].state == "refused"
    m.tick(601)
    assert holder not in m.book.leases
    m.resume(Draw(), as_owner=True)
    assert m.book.leases[holder].state == "refused" and not m.book.leases[holder].active
    check(m)
    m.teardown()


def test_a_model_stays_leaving_when_the_lease_it_is_evicted_for_is_resumed() -> None:
    """Found by the model, pinned: a ``resume`` of a queued lease dropped its eviction plan while the evictor went on
    unloading. A lease for that model was then granted as if it were loaded, and had to load it again once it was
    gone."""
    m = LeaseLifecycle()
    ask = {"tenant": "a", "priority": "realtime", "request_id": None, "ttl_s": 60.0, "wait_s": 0.0}
    ask |= {"not_before": None, "deadline": None}
    for _ in range(5):
        m.request(**ask, wants="ollama:old:7b", vram_mb=0, weights=None)
    m.request(**ask, wants=IN_PROCESS, vram_mb=3500, weights=None)  # fits nowhere: big:13b is to make room on n2
    waiting = list(m.known)[-1]
    assert m.evicting[waiting] == ["n2/ollama-n2/big:13b"] and m.book.leases[waiting].state == "queued"

    class Draw:  # stands in for hypothesis's data: always that lease
        def draw(self, strategy):
            return waiting

    m.resume(Draw(), as_owner=True)  # its work was running all along
    assert m.leaving() == {"n2/ollama-n2/big:13b"}
    check(m)
    m.request(**ask, wants="ollama:big:13b", vram_mb=3000, weights=0.5)  # 1500 MB beside loaded weights, 3000 without
    last = list(m.known)[-1]
    assert m.book.leases[last].state == "queued"
    check(m)
    m.evictions_done(Draw(), confirmed=True)  # gone: n2 is free, and the model is loaded from scratch
    assert (m.book.leases[last].state, m.book.leases[last].node) == ("granted", "n2")
    check(m)
    m.teardown()
