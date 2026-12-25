"""Preemption by priority (``preempt_by_priority``, ADR-0022): who is asked to yield, what happens to one that does
not, and that with the switch off nothing changes."""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
import structlog
from argus_cortex.gpu_wire import Heartbeat, LeaseRelease
from fastapi.testclient import TestClient
from test_admission import World, config, node, res
from test_leases import CONFIG
from test_leases import node as lease_node

from vramstoker.broker.config import BrokerConfig
from vramstoker.broker.leases import PREEMPT_REASON
from vramstoker.broker.state import Broker
from vramstoker.models import ResidentSource
from vramstoker.server.app import create_app


def world(**over) -> World:
    """One 8 GB node with ``admissible`` MB free, preemption on."""
    w = World(config(**({"preempt_by_priority": True} | over)))
    w.nodes = {"rtx4060": node("rtx4060", 6000), "gtx1070": node("gtx1070", 0)}
    return w


def bake(w: World, *, vram: int = 5000, priority: str = "background", preemptible: bool = True, **kw):
    """A granted lease that heartbeats and reports progress: busy and healthy."""
    kw.setdefault("tenant", "argus-atlas")
    kw.setdefault("target", "in-process")
    rec = w.ask(vram_mb=vram, priority=priority, preemptible=preemptible, ttl_s=600, **kw)
    assert rec.state == "granted", rec.reason
    return rec


def waiter(w: World, *, vram: int = 4000, priority: str = "interactive", **kw):
    kw.setdefault("target", "in-process")
    return w.ask(vram_mb=vram, priority=priority, **kw)


def beat(w: World, rec, **hb):
    return w.book.heartbeat(rec.lease_id, Heartbeat(**hb))


def advance(w: World, seconds: float, *alive) -> None:
    """Move the clock in steps, the leases in *alive* heartbeating (or, queued, polling) all the way."""
    assert seconds >= 0, f"seconds must be non-negative, got {seconds}"
    remaining = seconds
    while remaining > 0:
        step = min(10, remaining)
        w.now += timedelta(seconds=step)
        remaining -= step
        for rec in alive:
            beat(w, rec) if rec.state == "granted" else w.book.get(rec.lease_id)
        w.book.tick()


def test_advance_does_not_drop_remainder_seconds():
    w = world()
    start = w.now
    advance(w, 15)
    assert (w.now - start).total_seconds() == 15
    advance(w, 9)
    assert (w.now - start).total_seconds() == 24


def test_a_busy_background_lease_is_asked_when_an_interactive_request_cannot_fit():
    w = world()
    held = bake(w)
    assert beat(w, held, progress=0.1).yield_requested is False
    rec = waiter(w)
    assert (rec.state, held.yield_requested) == ("queued", True)
    assert rec.reason == "waiting on rtx4060: yield: asked argus-atlas/default (background) to yield"
    reply = beat(w, held, progress=0.2)
    assert (reply.state, reply.yield_requested, reply.reason) == ("granted", True, PREEMPT_REASON)
    assert w.book.preemptions[("rtx4060", "asked")] == 1


def test_it_yields_the_waiter_is_granted_and_the_requeued_lease_waits_behind_it():
    w = world()
    held = bake(w)
    rec = waiter(w)
    beat(w, held)
    w.book.release(held.lease_id, LeaseRelease())
    assert rec.state == "granted"
    again = w.ask(tenant="argus-atlas", vram_mb=5000, priority="background", preemptible=True)
    assert (again.state, again.yield_requested, rec.yield_requested) == ("queued", False, False)


@pytest.mark.parametrize(
    ("holder", "asking"),
    [("batch", "batch"), ("interactive", "interactive"), ("background", "background")],
)
def test_nobody_is_asked_for_a_request_of_its_own_class(holder, asking):
    w = world()
    held = bake(w, priority=holder)
    rec = waiter(w, priority=asking)
    assert (rec.state, held.yield_requested, beat(w, held).yield_requested) == ("queued", False, False)


def test_a_batch_request_asks_a_background_lease():
    w = world()
    held = bake(w)
    waiter(w, priority="batch")
    assert held.yield_requested


@pytest.mark.parametrize(
    ("priority", "preemptible"), [("background", False), ("batch", False), ("realtime", True), ("realtime", False)]
)
def test_a_non_preemptible_or_realtime_lease_is_never_asked(priority, preemptible):
    w = world()
    held = bake(w, priority=priority, preemptible=preemptible)
    rec = waiter(w, priority="realtime")
    assert rec.state == "queued" and not held.yield_requested
    advance(w, 300, held, rec)
    assert held.state == "granted" and not held.yield_requested


def test_the_lowest_class_then_the_youngest_grant_and_only_as_many_as_needed():
    w = world()
    w.nodes["rtx4060"] = node("rtx4060", 6000)
    batch = bake(w, vram=2000, priority="batch")
    older = bake(w, vram=2000)
    w.now += timedelta(seconds=10)
    younger = bake(w, vram=2000)
    rec = waiter(w, vram=2000)
    assert [r.yield_requested for r in (batch, older, younger)] == [False, False, True]
    w.book.release(rec.lease_id, LeaseRelease())
    waiter(w, vram=4000, tenant="other")  # the one already asked stays asked, and one more will do
    assert [r.yield_requested for r in (batch, older, younger)] == [False, True, True]


def test_a_lease_the_others_already_cover_is_not_asked():
    w = world()
    big = bake(w, vram=5000, priority="batch")
    small = bake(w, vram=1000)
    waiter(w, vram=4000)
    assert (big.yield_requested, small.yield_requested) == (True, False)


def test_nobody_is_asked_when_it_would_not_be_enough():
    w = world()
    held = bake(w, vram=1000)
    pinned = bake(w, vram=5000, preemptible=False, priority="interactive")
    rec = waiter(w, vram=4000)
    assert rec.state == "queued" and not held.yield_requested and not pinned.yield_requested


def test_a_lease_that_ignores_the_request_ends_at_the_grace_and_the_waiter_waits_for_nvml():
    w = world(yield_grace_s=120)
    held = bake(w)
    rec = waiter(w)
    w.now += timedelta(seconds=25)  # the grace runs from the reply that told it, not from the decision
    told = w.now
    beat(w, held)
    assert held.expires_at == told + timedelta(seconds=120)
    advance(w, 110, held, rec)
    assert (held.state, held.expires_at) == ("granted", told + timedelta(seconds=120))
    # Its process still holds the memory: NVML decides, not the lease's end (ADR-0005).
    w.nodes["rtx4060"] = node("rtx4060", 1000, [res("rtx4060", "bake", 5000, source=ResidentSource.PROCESS)])
    advance(w, 20, held, rec)
    assert (held.state, rec.state) == ("refused", "queued")
    assert held.reason == "preempted: did not yield within 120 s to a higher-priority lease"
    assert w.book.ended[("argus-atlas", "default", "preempted")] == 1
    assert beat(w, held).state == "refused"
    resumed = w.ask(tenant="argus-atlas", vram_mb=5000, resume=held.lease_id)
    assert resumed.state == "refused"
    w.nodes["rtx4060"] = node("rtx4060", 6000)
    w.book.tick()
    assert rec.state == "granted"


def test_past_the_grace_a_lease_is_not_ended_while_that_would_not_make_room():
    w = world(yield_grace_s=120)
    held = bake(w, vram=3000)
    rec = waiter(w, vram=5000)
    beat(w, held)
    # Something vramstoker cannot evict grows beside the holder, whose own 3000 MB NVML does tie to it.
    own = res("rtx4060", "bake", 3000, source=ResidentSource.PROCESS).model_copy(update={"tenant": "argus-atlas"})
    other = res("rtx4060", "game", 5000, source=ResidentSource.PROCESS)
    w.nodes["rtx4060"] = node("rtx4060", 0, [own, other])
    advance(w, 300, held, rec)
    assert (held.state, held.yield_requested, rec.state) == ("granted", True, "queued")
    assert held.expires_at == w.now + timedelta(seconds=600)
    w.nodes["rtx4060"] = node("rtx4060", 6000)
    w.book.tick()
    assert held.state == "refused" and held.reason.startswith("preempted")


def test_a_lease_kept_past_the_grace_still_expires_without_heartbeats():
    w = world(yield_grace_s=120)
    held = bake(w)
    rec = waiter(w)
    beat(w, held)
    w.nodes["rtx4060"] = node("rtx4060", 0, [res("rtx4060", "game", 8000, source=ResidentSource.EXTERNAL)])
    advance(w, 700, rec)
    assert held.state == "expired"


def test_leases_due_together_are_ended_together():
    w = world(yield_grace_s=120)
    first, second = bake(w, vram=2500), bake(w, vram=2500)
    rec = waiter(w, vram=5000)
    beat(w, first)
    beat(w, second)
    advance(w, 120, first, second, rec)
    assert (first.state, second.state) == ("refused", "refused")


def test_a_forgotten_preempted_lease_still_cannot_be_resumed():
    w = world()
    held = bake(w)
    rec = waiter(w)
    beat(w, held)
    advance(w, 130, held, rec)
    advance(w, 610)
    again = w.ask(tenant="argus-atlas", vram_mb=5000, resume=held.lease_id)
    assert again.state == "refused" and again.reason.startswith("preempted")


@pytest.mark.parametrize("gone", ["released", "dropped", "deadline"])
def test_the_flag_clears_when_the_waiting_request_goes_away(gone):
    w = world()
    held = bake(w)
    deadline = w.now + timedelta(seconds=60) if gone == "deadline" else None
    rec = waiter(w, deadline=deadline)
    beat(w, held)
    assert held.yield_requested
    if gone == "released":
        w.book.release(rec.lease_id, LeaseRelease(outcome="cancelled"))
    else:
        advance(w, 70, held)  # unpolled, or past its deadline
    assert not rec.active and not held.yield_requested
    assert beat(w, held).yield_requested is False
    assert held.expires_at == w.now + timedelta(seconds=600)  # extended again
    advance(w, 200, held)
    assert held.state == "granted"


def test_the_flag_clears_when_the_waiter_spills_elsewhere():
    w = world()
    held = bake(w, target="ollama:big")
    rec = waiter(w, target="ollama:qwen3:8b")
    assert (rec.node, held.yield_requested) == ("rtx4060", True)
    w.nodes["gtx1070"] = node("gtx1070", 6000)
    w.book.tick()
    assert (rec.state, rec.node, held.yield_requested) == ("granted", "gtx1070", False)


def test_the_grace_runs_on_when_another_waiter_takes_over_the_ask():
    w = world()
    held = bake(w)
    first = waiter(w, tenant="a")
    told = w.now
    beat(w, held)
    second = waiter(w, tenant="b")
    advance(w, 100, held, first, second)
    w.book.release(first.lease_id, LeaseRelease(outcome="cancelled"))
    assert beat(w, held).yield_requested
    assert held.expires_at == told + timedelta(seconds=120)
    advance(w, 20, held, second)
    assert held.state == "refused"


def test_the_ask_is_withdrawn_once_an_eviction_alone_makes_room():
    w = world()
    held = bake(w)
    rec = waiter(w, vram=3000)
    beat(w, held)
    w.nodes["rtx4060"] = node("rtx4060", 6000, [res("rtx4060", "xtts", 3000)])
    w.book.tick()
    assert w.evicted == [(rec.lease_id, ["rtx4060/xtts"])]
    assert not held.yield_requested and held.expires_at == w.now + timedelta(seconds=600)


def test_a_yield_is_not_counted_twice_for_a_waiter_of_the_same_tenant():
    w = world()
    held = bake(w, tenant="t")
    own = res("rtx4060", "t", 5000, source=ResidentSource.PROCESS).model_copy(update={"tenant": "t"})
    w.nodes["rtx4060"] = node("rtx4060", 1000, [own])
    rec = waiter(w, vram=7000, tenant="t")  # the yield leaves 6000 MB
    assert rec.state == "queued" and not held.yield_requested


def test_an_aged_background_waiter_does_not_keep_a_batch_one_from_asking():
    w = world()
    held = bake(w)
    old = waiter(w, priority="background", tenant="other", preemptible=True)
    advance(w, 400, held, old)
    new = waiter(w, priority="batch", tenant="third")
    assert w.book.position(new) == 0
    assert held.yield_requested


def test_the_batch_tie_split_leaves_an_aged_interactive_level_with_a_realtime_one():
    w = world()
    w.nodes["rtx4060"] = node("rtx4060", 0)
    old = waiter(w, priority="interactive", tenant="a")
    advance(w, 400, old)
    fresh = waiter(w, priority="realtime", tenant="b")
    assert (w.book.position(old), w.book.position(fresh)) == (0, 1)


def comfy_world(**over) -> tuple[World, object]:
    """A ComfyUI bake with its 9000 MB checkpoint loaded and busy, on a 24 GB card."""
    cfg = config(
        services=[{"id": "comfyui", "node": "rtx4060", "adapter": "comfyui", "base_url": "http://rtx4060:8188"}],
        **({"preempt_by_priority": True} | over),
    )
    w = World(cfg)
    w.nodes = {"rtx4060": node("rtx4060", 20000, total=24576), "gtx1070": node("gtx1070", 0)}
    held = bake(w, vram=12000, model_mb=9000, target="comfyui")
    busy = res("rtx4060", "comfyui", 12000, busy=True, idle=None, source=ResidentSource.COMFYUI)
    w.nodes["rtx4060"] = node("rtx4060", 9000, [busy], total=24576)
    return w, held


def test_yield_and_evict_when_the_model_left_loaded_is_in_the_way():
    w, held = comfy_world()
    rec = waiter(w, vram=16000)
    assert held.yield_requested
    assert rec.reason == (
        "waiting on rtx4060: yield + evict: asked argus-atlas/default (background) to yield, then evict comfyui"
    )
    assert w.evicted == []  # not before it has yielded
    beat(w, held)
    w.nodes["rtx4060"] = node(
        "rtx4060", 11000, [res("rtx4060", "comfyui", 12000, idle=5, source=ResidentSource.COMFYUI)], total=24576
    )
    w.book.release(held.lease_id, LeaseRelease())
    assert rec.state == "queued" and w.evicted == []  # idle less than admission_min_idle_s
    w.nodes["rtx4060"] = node(
        "rtx4060", 11000, [res("rtx4060", "comfyui", 12000, idle=70, source=ResidentSource.COMFYUI)], total=24576
    )
    w.book.tick()
    assert w.evicted == [(rec.lease_id, ["rtx4060/comfyui"])]


def test_no_second_lease_is_asked_while_the_first_ones_memory_settles():
    w = world()
    w.nodes["rtx4060"] = node("rtx4060", 6000)
    older = bake(w, vram=3000)
    w.now += timedelta(seconds=10)
    younger = bake(w, vram=3000)
    rec = waiter(w, vram=3000)
    assert (older.yield_requested, younger.yield_requested) == (False, True)
    beat(w, younger)
    w.nodes["rtx4060"] = node("rtx4060", 3000)  # NVML has not seen the memory come back yet
    w.book.release(younger.lease_id, LeaseRelease())
    assert rec.state == "queued" and not older.yield_requested
    advance(w, 100, older, rec)
    assert older.yield_requested


def test_waiting_never_lifts_a_lease_to_a_fresh_interactive_one():
    w = world()
    w.nodes["rtx4060"] = node("rtx4060", 0)
    old = [waiter(w, priority=p, preemptible=True) for p in ("background", "batch")]
    advance(w, 3600, *old)
    fresh = waiter(w, priority="interactive")
    assert w.book.position(fresh) == 0
    assert sorted(w.book.position(r) for r in old) == [1, 2]


def test_with_the_switch_off_aging_is_as_before():
    w = world(preempt_by_priority=False)
    w.nodes["rtx4060"] = node("rtx4060", 0)
    old = waiter(w, priority="background")
    advance(w, 900, old)
    fresh = waiter(w, priority="interactive")
    assert (w.book.position(old), w.book.position(fresh)) == (0, 1)


def test_the_default_is_off():
    cfg = BrokerConfig.model_validate({"nodes": {"a": {"agent_url": "http://a:9110"}}})
    assert (cfg.preempt_by_priority, cfg.yield_grace_s) == (False, 120.0)


@pytest.mark.parametrize("admission", ["enforce", "observe"])
def test_report_only_logs_whom_it_would_ask_and_changes_nothing(admission):
    w = world(preempt_by_priority=False, admission=admission)
    held = bake(w)
    with structlog.testing.capture_logs() as logs:
        rec = waiter(w)
        advance(w, 300, held, rec) if admission == "enforce" else advance(w, 300, held)
    would = [e for e in logs if e["event"] == "lease_would_yield"]
    assert [e["message"] for e in would] == [f"would ask lease {held.lease_id} to yield for {rec.lease_id}"]
    assert w.book.preemptions == {("rtx4060", "would_ask"): 1}
    assert (held.state, held.yield_requested, held.expires_at) == ("granted", False, w.now + timedelta(seconds=600))
    assert beat(w, held).yield_requested is False
    if admission == "enforce":
        assert (rec.state, rec.reason) == ("queued", "waiting for 3000 MB on rtx4060: nothing idle to evict")
    else:
        assert rec.granted_at is not None


def test_observe_admission_never_asks_even_with_the_switch_on():
    w = world(admission="observe")
    held = bake(w)
    assert waiter(w).state == "granted"
    assert not held.yield_requested and w.book.preemptions == {("rtx4060", "would_ask"): 1}


def test_waiting_for_a_yield_is_never_a_4xx(monkeypatch):
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
    cfg = CONFIG.model_copy(update={"admission": "enforce", "preempt_by_priority": True})
    broker = Broker(cfg, client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503))))
    broker.nodes.update({n: lease_node(n, admissible=4000) for n in cfg.nodes})
    client = TestClient(create_app(broker=broker, poll=False), headers={"Authorization": "Bearer tok"})
    ask = {"tenant": "argus-atlas", "target": "ollama:bake", "vram_mb": 3000, "priority": "background"}
    held = client.post("/leases", json=ask | {"preemptible": True, "constraints": {"node": "rtx4060"}}).json()
    assert held["state"] == "granted", held
    chat = {"tenant": "composer", "target": "ollama:chat", "vram_mb": 3000, "constraints": {"node": "rtx4060"}}
    response = client.post("/leases", json=chat)
    assert (response.status_code, response.json()["state"]) == (200, "queued"), response.text
    reply = client.post(f"/leases/{held['lease_id']}/heartbeat", json={})
    assert (reply.status_code, reply.json()["yield_requested"]) == (200, True)
    assert client.get(f"/leases/{response.json()['lease_id']}").status_code == 200
    assert 'vramstoker_lease_preemptions_total{node="rtx4060",outcome="asked"} 1.0' in client.get("/metrics").text
