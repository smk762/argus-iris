from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from argus_cortex.gpu_broker import BrokerCoordinator, BrokerError
from argus_cortex.gpu_wire import LEASE_VERSION, GpuConstraints, Heartbeat, LeaseRelease, LeaseRequest, TenantManifest
from fastapi.testclient import TestClient

from vramstoker.broker.config import BrokerConfig, RegisteredService
from vramstoker.broker.leases import AGING_S, LeaseBook
from vramstoker.broker.policy import Policy
from vramstoker.broker.state import Broker
from vramstoker.models import GpuInfo, NodeLedger, NodeState, Resident, ResidentSource, ServiceState
from vramstoker.read_surface import StreamReady
from vramstoker.server.app import create_app, event_stream

CONFIG = BrokerConfig.model_validate(
    {
        "nodes": {
            "rtx3090": {"agent_url": "http://rtx3090:9110"},
            "rtx4060": {"agent_url": "http://rtx4060:9110"},
            "gtx1070": {"agent_url": "http://gtx1070:9110"},
        },
        "services": [
            {"id": "comfyui", "node": "rtx3090", "adapter": "comfyui", "base_url": "http://rtx3090:8188"},
            {"id": "ollama-rtx4060", "node": "rtx4060", "adapter": "ollama", "base_url": "http://rtx4060:11434"},
            {"id": "ollama-gtx1070", "node": "gtx1070", "adapter": "ollama", "base_url": "http://gtx1070:11434"},
        ],
    }
)

MANIFEST = TenantManifest(
    tenant="agent-composer",
    node="rtx4060",
    kinds=[
        {"kind": "chat", "target": "ollama:qwen3:8b", "vram_mb": 6000, "model_mb": 5200},
        {"kind": "guard", "target": "ollama:singguard", "vram_mb": 6000, "constraints": {"node": "rtx4060"}},
        {"kind": "train", "vram_mb": 20000, "priority": "background", "preemptible": True},
    ],
)


def node(
    name: str, *, admissible: int = 4000, services: dict[str, bool] | None = None, models=(), available=None
) -> NodeState:
    svc = {s.id: True for s in CONFIG.services_on(name)} | (services or {})
    return NodeState(
        name=name,
        agent_url=f"http://{name}:9110",
        reachable=True,
        gpu=GpuInfo(
            index=0, name="gpu", uuid=name, total_mb=8192, free_mb=4000, used_mb=4192, compute_capability="8.9"
        ),
        ledger=NodeLedger(
            total_mb=8192,
            free_mb=4000,
            reserve_mb=0,
            headroom_mb=512,
            resident_mb=4192,
            unattributed_mb=0,
            admissible_mb=admissible,
        ),
        services=[
            ServiceState(id=i, node=name, adapter="ollama", base_url="", up=up, available=available)
            for i, up in svc.items()
        ],
        residents=[
            Resident(id=f"{name}/{s}/{m}", node=name, service=s, source=ResidentSource.OLLAMA, model=m, vram_mb=5000)
            for s, m in models
        ],
    )


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 11, 16, 12, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, s: float) -> None:
        self.now += timedelta(seconds=s)


@pytest.fixture
def world():
    nodes = {n: node(n) for n in CONFIG.nodes}
    clock = Clock()
    book = LeaseBook(CONFIG, lambda: nodes, clock=clock)
    return book, nodes, clock


def ask(book: LeaseBook, **kw) -> object:
    return book.request(LeaseRequest(tenant=kw.pop("tenant", "agent-composer"), **kw))


# --- placement ---------------------------------------------------------------------------------------------------


def test_ollama_goes_to_the_first_service_in_config_order(world):
    book, _, _ = world
    rec = ask(book, target="ollama:qwen3:8b", vram_mb=1000)
    assert (rec.state, rec.node, rec.base_url, rec.device) == ("granted", "rtx4060", "http://rtx4060:11434", 0)


def test_a_model_resident_elsewhere_draws_the_lease_there(world):
    book, nodes, _ = world
    nodes["gtx1070"] = node("gtx1070", models=[("ollama-gtx1070", "nomic-embed-text:latest")])
    rec = ask(book, target="ollama:nomic-embed-text", vram_mb=1000)
    assert rec.node == "gtx1070"  # untagged name matches Ollama's ":latest"


def test_a_down_service_is_skipped_and_constraints_are_honoured(world):
    book, nodes, _ = world
    nodes["rtx4060"] = node("rtx4060", services={"ollama-rtx4060": False})
    assert ask(book, target="ollama:qwen3:8b").node == "gtx1070"
    pinned = ask(book, target="ollama:qwen3:8b", constraints=GpuConstraints(node="rtx4060"))
    assert pinned.node == "rtx4060"  # the only candidate, so it is placed there even while down


def test_a_service_without_the_model_pulled_is_skipped(world):
    book, nodes, _ = world
    nodes["rtx4060"] = node("rtx4060", available=["llama3:8b"])
    nodes["gtx1070"] = node("gtx1070", available=["qwen3:8b", "nomic-embed-text:latest"])
    assert ask(book, target="ollama:qwen3:8b").node == "gtx1070"
    assert ask(book, target="ollama:nomic-embed-text").node == "gtx1070"  # ":latest" implied
    assert ask(book, target="ollama:llama3:8b").node == "rtx4060"
    nodes["gtx1070"] = node("gtx1070", available=["Qwen2.5:7b"], models=[("ollama-gtx1070", "Qwen2.5:7b")])
    assert ask(book, target="ollama:qwen2.5:7B").node == "gtx1070"  # Ollama names are case-insensitive


def test_no_service_has_the_model_or_cannot_say_keeps_them_all(world):
    book, nodes, _ = world
    nodes["rtx4060"] = node("rtx4060", available=[])
    nodes["gtx1070"] = node("gtx1070", available=[])
    assert ask(book, target="ollama:new:1b").node == "rtx4060"  # nobody has it: the caller may mean to pull
    nodes["rtx4060"] = node("rtx4060", available=None)  # /api/tags unanswered: not filtered
    nodes["gtx1070"] = node("gtx1070", available=["new:1b"])
    rec = ask(book, target="ollama:new:1b")
    assert rec.node in {"rtx4060", "gtx1070"} and len(book._candidates(rec)[0]) == 2


def test_concurrent_leases_spread_over_the_services(world):
    book, nodes, _ = world
    nodes["rtx4060"] = node("rtx4060", models=[("ollama-rtx4060", "qwen3:8b")])
    first = ask(book, target="ollama:qwen3:8b", vram_mb=1000)
    second = ask(book, target="ollama:qwen3:8b", vram_mb=1000)
    assert (first.node, second.node) == ("rtx4060", "gtx1070")  # busy beats warm
    book.release(first.lease_id, LeaseRelease())
    assert ask(book, target="ollama:qwen3:8b", vram_mb=1000).node == "rtx4060"  # idle again, and warm


def test_a_comfyui_busy_with_prompts_vramstoker_did_not_grant_is_passed_over():
    # Two ComfyUIs; the first is working through prompts from clients that take no lease (#27).
    second = {"id": "comfyui-b", "node": "rtx4060", "adapter": "comfyui", "base_url": "http://rtx4060:8188"}
    config = BrokerConfig.model_validate(
        {**CONFIG.model_dump(), "services": [*CONFIG.model_dump()["services"], second]}
    )

    def comfy(name: str, sid: str, running: int, pending: int) -> NodeState:
        state = node(name)
        svc = ServiceState(
            id=sid, node=name, adapter="comfyui", base_url="", up=True, queue_running=running, queue_pending=pending
        )
        return state.model_copy(update={"services": [svc]})

    nodes = {"rtx3090": comfy("rtx3090", "comfyui", 1, 2), "rtx4060": comfy("rtx4060", "comfyui-b", 0, 0)}
    book = LeaseBook(config, lambda: nodes, clock=Clock())
    assert ask(book, target="comfyui", vram_mb=1000).node == "rtx4060"
    # A lease's own prompt is in the queue too, so it is not counted twice: one lease and one prompt is a load of 1.
    # Compare rtx4060 (1 lease, 1 prompt -> load 1) against rtx3090 (0 leases, 2 prompts -> load 2): summing would tie
    # at 2 and pick rtx3090 by config order.
    nodes["rtx3090"] = comfy("rtx3090", "comfyui", 1, 1)
    nodes["rtx4060"] = comfy("rtx4060", "comfyui-b", 1, 0)
    second_lease = ask(book, target="comfyui", vram_mb=1000)
    assert second_lease.node == "rtx4060"
    # Release the second lease so rtx4060 still holds 1 lease; with 2 prompts its load is max(1, 2) = 2,
    # tying rtx3090 (0 leases, 2 prompts -> load 2) and picking rtx3090 by config order.
    book.release(second_lease.lease_id, LeaseRelease())
    nodes["rtx4060"] = comfy("rtx4060", "comfyui-b", 1, 1)
    assert ask(book, target="comfyui", vram_mb=1000).node == "rtx3090"  # 2 and 2: config order


def test_full_node_is_still_granted_but_marked(world):
    book, nodes, _ = world
    nodes["rtx4060"] = node("rtx4060", admissible=1000)
    rec = ask(book, target="ollama:qwen3:8b", vram_mb=3000)
    assert (rec.state, rec.node, rec.fits, rec.admissible_mb) == ("granted", "rtx4060", False, 1000)
    assert "observe-only" in rec.reason


def test_fit_counts_granted_leases_and_resident_models(world):
    book, nodes, _ = world
    nodes["rtx4060"] = node("rtx4060", admissible=4000, models=[("ollama-rtx4060", "qwen3:8b")])
    first = ask(book, target="ollama:qwen3:8b", vram_mb=6000, model_mb=5200)
    assert first.fits is True  # loaded already: only the 800 MB working set is new
    big = ask(book, target="ollama:other", vram_mb=3500, constraints=GpuConstraints(node="rtx4060"))
    assert (big.fits, big.admissible_mb) == (False, 3200)  # 4000 less the first lease's 800


def test_unknown_target_is_granted_without_a_node(world):
    book, _, _ = world
    rec = ask(book, target="nosuch:model")
    assert (rec.state, rec.node, rec.base_url) == ("granted", None, None)
    assert "no configured service" in rec.reason


def test_in_process_uses_the_tenant_node(world):
    book, _, _ = world
    book.register(MANIFEST)
    assert ask(book, kind="train").node == "rtx4060"
    assert ask(book, tenant="other", constraints=GpuConstraints(node="gtx1070")).node == "gtx1070"
    assert ask(book, tenant="other", constraints=GpuConstraints(min_cc=9.0)).node is None


# --- manifest defaults -------------------------------------------------------------------------------------------


def test_manifest_fills_what_the_request_leaves_unset(world):
    book, _, _ = world
    book.register(MANIFEST)
    rec = ask(book, kind="train")
    assert (rec.vram_mb, rec.priority, rec.preemptible) == (20000, "background", True)
    assert ask(book, kind="chat").target == "ollama:qwen3:8b"  # the kind's target when the request names none
    chat = ask(book, kind="chat", target="ollama:qwen3:8b")
    assert (chat.vram_mb, chat.model_mb, chat.working_mb) == (6000, 5200, 800)
    own = ask(book, kind="chat", target="ollama:qwen3:8b", vram_mb=100, priority="batch")
    assert (own.vram_mb, own.model_mb, own.priority) == (100, None, "batch")
    # The kind's node constraint holds even though the request sends none, and rtx4060's Ollama is down.
    book._nodes()["rtx4060"] = node("rtx4060", services={"ollama-rtx4060": False})
    assert ask(book, kind="guard", target="ollama:singguard").node == "rtx4060"


def test_a_registered_tenant_cannot_ask_above_its_manifest_class(world):
    book, _, _ = world
    book.register(MANIFEST)
    # The kind's class is a ceiling: a caller may pass a lower class through, never a higher one.
    assert ask(book, kind="chat", target="ollama:qwen3:8b", priority="realtime").priority == "interactive"
    assert ask(book, kind="chat", target="ollama:qwen3:8b", priority="batch").priority == "batch"
    train = ask(book, kind="train", priority="realtime", preemptible=False)
    assert (train.priority, train.preemptible) == ("background", True)
    # A kind the manifest does not declare gets the default ceiling, interactive.
    assert ask(book, kind="other", vram_mb=100, priority="realtime").priority == "interactive"


def test_a_tenant_without_a_manifest_cannot_claim_realtime(monkeypatch):
    # Any holder of the shared caller token can name any tenant; with no manifest it is held to the configured
    # ceiling (interactive by default), so realtime, reserved for a tenant whose manifest declares it, is clamped.
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
    broker = broker_with({n: node(n) for n in CONFIG.nodes})
    client = TestClient(create_app(broker=broker, poll=False), headers={"Authorization": "Bearer tok"})
    body = {"tenant": "nobody-registered", "target": "ollama:qwen3:8b", "vram_mb": 100, "priority": "realtime"}
    rt = client.post("/leases", json=body).json()["lease_id"]
    lo = client.post("/leases", json={**body, "priority": "batch"}).json()["lease_id"]
    listed = {r["lease_id"]: r["priority"] for r in client.get("/leases").json()}
    assert (listed[rt], listed[lo]) == ("interactive", "batch")
    # An operator can lower the ceiling, and a request that names no class gets the ceiling if it is lower.
    low = LeaseBook(CONFIG.model_copy(update={"unregistered_priority_ceiling": "batch"}), dict, clock=Clock())
    assert ask(low, tenant="nobody", target="ollama:x", priority="realtime").priority == "batch"
    assert ask(low, tenant="nobody", target="ollama:x").priority == "batch"


def test_a_caller_off_the_brokers_machine_is_not_placed_on_a_loopback_only_service(monkeypatch):
    # A registered service published only on the broker machine's loopback gets base_url http://127.0.0.1:<port>,
    # which sends a caller elsewhere to itself (#249, ADR-0028). That caller is given no URL, and no 4xx.
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
    xtts = RegisteredService(
        id="xtts",
        node="rtx4060",
        adapter="argus-http",
        base_url="http://127.0.0.1:8141",
        tenant="argus-echo",
        resident="xtts",
        approved=True,
    )
    xtts._this_machine_only = True  # noqa: SLF001 - as the registry sets it at placement
    config = CONFIG.model_copy(update={"services": [*CONFIG.services, xtts]})
    broker = Broker(config, client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503))))
    broker.nodes.update({n: node(n) for n in CONFIG.nodes})
    app = create_app(broker=broker, poll=False)
    auth = {"Authorization": "Bearer tok"}
    body = {"tenant": "caller", "target": "xtts", "vram_mb": 100}
    here = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000), headers=auth)
    got = here.post("/leases", json=body).json()
    assert (got["state"], got["base_url"]) == ("granted", "http://127.0.0.1:8141")
    away = TestClient(app, base_url="http://192.0.2.1", client=("192.0.2.50", 50000), headers=auth)
    resp = away.post("/leases", json=body)
    # Like a target vramstoker does not manage: granted without a node or a URL, and it says why.
    got = resp.json()
    assert (resp.status_code, got["state"], got["node"], got["base_url"]) == (200, "granted", None, None)
    assert "published only on the broker machine's loopback" in got["reason"]
    # A service on the LAN is unaffected, wherever the caller is.
    assert away.post("/leases", json={**body, "target": "comfyui"}).json()["state"] == "granted"


def test_a_request_can_tighten_but_never_loosen_the_kinds_constraints(world):
    book, _, _ = world
    strict = TenantManifest(
        tenant="strict",
        kinds=[{"kind": "job", "vram_mb": 1000, "constraints": {"node": "rtx4060", "min_cc": 8.0, "bf16": True}}],
    )
    book.register(strict)
    # A request that tries to move the pinned node, lower the compute floor and drop bf16 keeps the manifest's.
    rec = ask(book, tenant="strict", kind="job", constraints=GpuConstraints(node="gtx1070", min_cc=6.0, bf16=False))
    assert rec.node == "rtx4060"
    assert book._constraints[rec.lease_id] == GpuConstraints(node="rtx4060", min_cc=8.0, bf16=True)
    # A stricter floor from the request is kept.
    tighter = ask(book, tenant="strict", kind="job", constraints=GpuConstraints(min_cc=8.6))
    assert book._constraints[tighter.lease_id].min_cc == 8.6
    # Where the manifest sets nothing, the request's constraints apply as before.
    assert ask(book, tenant="other", constraints=GpuConstraints(node="gtx1070")).node == "gtx1070"


def test_register_says_whether_the_manifest_changed(world):
    book, _, _ = world
    assert book.register(MANIFEST) is True
    assert book.register(MANIFEST) is False


# --- liveness ----------------------------------------------------------------------------------------------------


def test_a_retried_post_gets_the_same_lease(world):
    book, _, _ = world
    a = ask(book, request_id="r1")
    b = ask(book, request_id="r1")
    c = ask(book, request_id="r2")
    assert a.lease_id == b.lease_id != c.lease_id
    assert ask(book, tenant="someone-else", request_id="r1").lease_id != a.lease_id


def test_heartbeats_keep_a_lease_and_silence_expires_it(world):
    book, _, clock = world
    rec = ask(book, ttl_s=60)
    clock.advance(20)
    reply = book.heartbeat(rec.lease_id, Heartbeat(peak_vram_mb=900))
    assert (reply.state, reply.ttl_s, rec.peak_vram_mb) == ("granted", 60, 900)
    clock.advance(59)
    book.tick()
    assert rec.state == "granted"
    clock.advance(2)
    book.tick()
    assert (rec.state, rec.reason) == ("expired", "no heartbeat within the TTL")
    assert book.heartbeat(rec.lease_id, Heartbeat()) is None  # 404: the client re-attaches
    assert book.ended[("agent-composer", "default", "expired")] == 1


def test_heartbeat_progress_is_kept_and_published_only_when_it_changes():
    nodes = {n: node(n) for n in CONFIG.nodes}
    seen: list[tuple] = []
    book = LeaseBook(CONFIG, lambda: nodes, clock=Clock(), on_change=lambda r: seen.append((r.state, r.progress)))
    rec = ask(book)
    seen.clear()
    # A lease_version 1.1 heartbeat by attribute, so this runs on cortex before and after the fields landed.
    beat = SimpleNamespace(peak_vram_mb=None, progress=0.4, stage="checkpoint 2/5")
    book.heartbeat(rec.lease_id, beat)
    assert (rec.progress, rec.stage) == (0.4, "checkpoint 2/5") and seen == [("granted", 0.4)]
    book.heartbeat(rec.lease_id, beat)
    book.heartbeat(rec.lease_id, Heartbeat())  # a beat without progress keeps the last one
    assert rec.progress == 0.4 and len(seen) == 1
    book.heartbeat(rec.lease_id, Heartbeat(peak_vram_mb=700))
    assert len(seen) == 2


def test_a_grant_never_heartbeaten_is_reclaimed_early(world):
    book, _, clock = world
    rec = ask(book, ttl_s=300)
    clock.advance(149)
    book.tick()
    assert rec.state == "granted"  # half the TTL, since a client beats every ttl/3
    clock.advance(2)
    book.tick()
    assert (rec.state, rec.reason) == ("expired", "no heartbeat since the grant")


def test_resume_re_attaches_under_the_same_id(world):
    book, _, clock = world
    rec = ask(book, target="ollama:qwen3:8b", vram_mb=1000)
    clock.advance(100)
    book.tick()
    assert rec.state == "expired"
    back = ask(book, target="ollama:qwen3:8b", vram_mb=1000, resume=rec.lease_id)
    assert (back.lease_id, back.state, back.resumed, back.node) == (rec.lease_id, "granted", True, "rtx4060")
    # A broker that never knew it (restart) does the same.
    fresh = ask(book, resume="lost-in-a-restart")
    assert (fresh.lease_id, fresh.state, fresh.heartbeats) == ("lost-in-a-restart", "granted", 1)
    # And resuming a live lease is just a heartbeat.
    assert ask(book, resume=fresh.lease_id) is fresh and fresh.heartbeats == 2


def test_resume_placed_nowhere_forgets_the_service_the_lease_was_on(world):
    """An expired lease resumed when nothing can take it is placed nowhere: not still on the service it had."""
    clock = Clock()
    config = CONFIG.model_copy(deep=True)
    book = LeaseBook(config, dict, clock=clock)
    rec = ask(book, target="ollama:qwen3:8b", vram_mb=1000)
    placed = book.service_of(rec.lease_id)
    assert placed is not None
    clock.advance(100)
    book.tick()
    assert rec.state == "expired"
    config.services[:] = [s for s in config.services if s.adapter != "ollama"]  # its service was removed
    back = ask(book, target="ollama:qwen3:8b", vram_mb=1000, resume=rec.lease_id)
    assert (back.state, back.node) == ("granted", None)
    assert book.service_of(rec.lease_id) is None


def test_resume_refuses_another_tenants_lease(world):
    book, _, clock = world
    granted = ask(book, target="ollama:qwen3:8b", vram_mb=1000)
    with pytest.raises(ValueError, match="another tenant"):  # LeaseConflict, a caller error
        ask(book, tenant="intruder", resume=granted.lease_id)
    assert granted.heartbeats == 0  # not kept alive by someone else's beat

    queued = ask(book, target="ollama:qwen3:8b", vram_mb=1000, not_before=clock.now + timedelta(hours=1))
    assert queued.state == "queued"
    with pytest.raises(ValueError, match="another tenant"):  # LeaseConflict, a caller error
        ask(book, tenant="intruder", resume=queued.lease_id)
    assert book.leases[queued.lease_id] is queued and queued.tenant == "agent-composer"


def test_a_forgotten_lease_cannot_be_taken_by_another_tenant(world):
    book, _, clock = world
    rec = ask(book, target="ollama:qwen3:8b", vram_mb=1000)
    lid = rec.lease_id
    clock.advance(100)
    book.tick()
    assert rec.state == "expired"
    clock.advance(601)
    book.tick()
    assert lid not in book.leases
    with pytest.raises(ValueError, match="another tenant"):
        ask(book, tenant="intruder", resume=lid)
    assert lid not in book.leases  # the refusal does not recreate it under the other tenant
    back = ask(book, resume=lid)
    assert (back.lease_id, back.tenant, back.state) == (lid, "agent-composer", "granted")
    fresh = ask(book, tenant="intruder", resume="lost-in-a-restart")
    assert (fresh.lease_id, fresh.tenant, fresh.state) == ("lost-in-a-restart", "intruder", "granted")


def test_a_forgotten_leases_owner_is_pruned_after_a_day(world):
    """The owner of a forgotten lease is kept a day, like a reclaimed id, so the book does not grow with every lease."""
    book, _, clock = world
    ids = []
    for i in range(50):
        rec = ask(book, request_id=f"r{i}")
        book.release(rec.lease_id, LeaseRelease())
        ids.append(rec.lease_id)
    clock.advance(601)
    book.tick()
    assert len(book._owner) == 50
    with pytest.raises(ValueError, match="another tenant"):
        ask(book, tenant="intruder", resume=ids[0])
    clock.advance(24 * 3600 + 1)
    book.tick()
    assert book._owner == {}


def test_release_records_the_outcome(world):
    book, _, _ = world
    rec = ask(book)
    book.release(rec.lease_id, LeaseRelease(outcome="oom", peak_vram_mb=7000, detail="CUDA out of memory"))
    assert (rec.state, rec.outcome, rec.peak_vram_mb) == ("released", "oom", 7000)
    book.release(rec.lease_id, LeaseRelease())  # idempotent
    assert rec.outcome == "oom" and book.ended[("agent-composer", "default", "oom")] == 1
    assert book.release("nope", LeaseRelease()) is None


def test_not_before_queues_until_then(world):
    book, _, clock = world
    rec = ask(book, not_before=clock.now + timedelta(seconds=10), wait_s=20)
    other = ask(book, not_before=clock.now + timedelta(seconds=10), wait_s=20)
    assert (rec.state, book.position(rec), book.position(other)) == ("queued", 0, 1)
    clock.advance(11)
    book.get(rec.lease_id), book.get(other.lease_id)  # polled
    book.tick()
    assert rec.state == "granted"


def test_unpolled_queue_entries_are_dropped_and_deadlines_refuse(world):
    book, _, clock = world
    later = clock.now + timedelta(hours=1)
    rec = ask(book, not_before=later, wait_s=20)
    clock.advance(41)
    book.tick()
    assert (rec.state, rec.reason) == ("expired", "nobody polled the queued request")
    late = ask(book, deadline=clock.now - timedelta(seconds=1))
    assert (late.state, late.reason) == ("refused", "deadline already passed")
    queued = ask(book, not_before=later, deadline=clock.now + timedelta(seconds=5))
    clock.advance(6)
    book.tick()
    assert queued.state == "refused"


def test_cancel_a_queued_request(world):
    book, _, clock = world
    rec = ask(book, not_before=clock.now + timedelta(hours=1))
    book.release(rec.lease_id, LeaseRelease(outcome="cancelled"))
    assert (rec.state, rec.reason, rec.outcome) == ("released", "cancelled while queued", "cancelled")


def test_finished_leases_are_forgotten_after_a_while(world):
    book, _, clock = world
    rec = ask(book, request_id="r1")
    book.release(rec.lease_id, LeaseRelease())
    clock.advance(601)
    book.tick()
    assert rec.lease_id not in book.leases
    assert ask(book, request_id="r1").lease_id != rec.lease_id


# --- over HTTP, with argus-cortex's own client --------------------------------------------------------------------


def broker_with(nodes: dict[str, NodeState]) -> Broker:
    broker = Broker(CONFIG, client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503))))
    broker.nodes.update(nodes)
    return broker


def coordinator(app, **kw) -> BrokerCoordinator:
    return BrokerCoordinator(
        "https://vramstoker", tenant="agent-composer", async_transport=httpx.ASGITransport(app=app), **kw
    )


async def test_cortex_client_takes_and_releases_a_lease(monkeypatch):
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
    broker = broker_with({n: node(n) for n in CONFIG.nodes})
    app = create_app(broker=broker, poll=False)
    coord = coordinator(app, manifest=MANIFEST, token="tok")
    async with coord.alease(caller="rag-chat", min_vram_mb=0, kind="chat", target="ollama:qwen3:8b") as lease:
        assert (lease.via, lease.node, lease.base_url) == ("broker", "rtx4060", "http://rtx4060:11434")
        rec = broker.leases.leases[lease.lease_id]
        assert (rec.state, rec.vram_mb, rec.caller) == ("granted", 6000, "rag-chat")
        lease.peak_vram_mb = 5900
    assert (rec.state, rec.outcome, rec.peak_vram_mb) == ("released", "ok", 5900)
    assert "agent-composer" in broker.leases.tenants

    with pytest.raises(ValueError):
        async with coord.alease(caller="rag-chat", min_vram_mb=100, target="ollama:qwen3:8b") as lease:
            failed = broker.leases.leases[lease.lease_id]
            raise ValueError("boom")
    assert (failed.outcome, failed.detail) == ("failed", "ValueError: boom")


async def test_a_refusal_reads_back_over_http():
    broker = broker_with({n: node(n) for n in CONFIG.nodes})
    app = create_app(broker=broker, poll=False)
    rec = broker.leases.request(LeaseRequest(tenant="t", deadline=datetime(2020, 1, 1, tzinfo=UTC)))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://vramstoker") as client:
        body = (await client.get(f"/leases/{rec.lease_id}")).json()
    assert (body["state"], body["reason"]) == ("refused", "deadline already passed")


async def test_a_broker_without_a_caller_token_refuses_instead_of_sending_callers_to_the_fallback(monkeypatch):
    """With ARGUS_GPU_BROKER_TOKEN unset the routes that change something are closed (ADR-0013), and closed is a 4xx:
    cortex's client raises on it, where a 5xx would quietly run the work through its fallback."""
    monkeypatch.delenv("ARGUS_GPU_BROKER_TOKEN", raising=False)
    broker = broker_with({n: node(n) for n in CONFIG.nodes})
    app = create_app(broker=broker, poll=False)
    client = TestClient(app)
    body = {"tenant": "agent-composer", "target": "ollama:qwen3:8b", "vram_mb": 100}
    tenant = MANIFEST.model_dump(mode="json")
    for method, path, payload in [
        ("POST", "/leases", body),
        ("POST", "/leases/x/heartbeat", {}),
        ("POST", "/leases/x/release", {}),
        ("POST", "/tenants", tenant),
        ("DELETE", "/tenants/agent-composer", None),
    ]:
        r = client.request(method, path, json=payload, headers={"Authorization": "Bearer anything"})
        assert r.status_code == 403 and "ARGUS_GPU_BROKER_TOKEN" in r.json()["detail"], (method, path)
    assert broker.leases.leases == {} and broker.leases.tenants == {}
    with pytest.raises(BrokerError):
        async with coordinator(app, token="anything").alease(
            caller="rag-chat", min_vram_mb=0, target="ollama:qwen3:8b"
        ):
            pass


def test_routes_and_auth(monkeypatch):
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
    broker = broker_with({n: node(n) for n in CONFIG.nodes})
    client = TestClient(create_app(broker=broker, poll=False), headers={"Authorization": "Bearer tok"})
    body = {"tenant": "agent-composer", "target": "ollama:qwen3:8b", "vram_mb": 100}

    status = client.post("/leases", json=body).json()
    assert (status["state"], status["node"], status["lease_version"]) == ("granted", "rtx4060", LEASE_VERSION)
    lid = status["lease_id"]
    assert client.get(f"/leases/{lid}").json()["state"] == "granted"
    assert client.post(f"/leases/{lid}/heartbeat", json={}).json()["state"] == "granted"
    assert [r["lease_id"] for r in client.get("/leases").json()] == [lid]
    assert client.get("/health").json()["leases"] == {"active": 1, "tenants": 0}
    assert "vramstoker_leases{" in client.get("/metrics").text
    assert client.post(f"/leases/{lid}/release", json={"outcome": "ok"}).json()["state"] == "released"
    assert client.get("/leases").json() == []
    assert len(client.get("/leases", params={"all": True}).json()) == 1
    assert client.get("/leases/nope").status_code == 404
    assert client.post("/leases/nope/heartbeat", json={}).status_code == 404
    assert client.post("/leases/nope/release", json={}).status_code == 404
    assert client.post("/tenants", json=MANIFEST.model_dump(mode="json")).json()["changed"] is True
    assert [t["tenant"] for t in client.get("/tenants").json()] == ["agent-composer"]

    # A wrong token is a 401: a caller bug cortex's client surfaces instead of falling back.
    assert client.post("/leases", json=body, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.post("/leases", json=body, headers={"Authorization": ""}).status_code == 401  # and so is none
    ok = client.post("/leases", json=body, headers={"Authorization": "Bearer tok"})
    assert ok.status_code == 200
    # Only the tenant is bad, so the 422 is the slug check and not a missing field.
    bad = client.post("/leases", json={**body, "tenant": "Bad Slug"}, headers={"Authorization": "Bearer tok"})
    assert bad.status_code == 422
    assert [e["loc"][-1] for e in bad.json()["detail"]] == ["tenant"]

    # Resuming another tenant's lease is refused, not re-attached.
    theirs = ok.json()["lease_id"]
    hijack = {**body, "tenant": "someone-else", "resume": theirs}
    assert client.post("/leases", json=hijack, headers={"Authorization": "Bearer tok"}).status_code == 409


async def test_cortex_client_raises_on_a_bad_token(monkeypatch):
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
    app = create_app(broker=broker_with({}), poll=False)
    with pytest.raises(BrokerError):
        async with coordinator(app, token="wrong").alease(caller="x", min_vram_mb=0):
            pass


async def test_long_poll_returns_when_the_lease_is_granted():
    broker = broker_with({n: node(n) for n in CONFIG.nodes})
    clock = Clock()
    broker.leases._clock = clock
    rec = broker.leases.request(LeaseRequest(tenant="t", not_before=clock.now + timedelta(seconds=5)))

    async def later():
        await asyncio.sleep(0.05)
        clock.advance(6)
        broker.leases.tick()

    task = asyncio.create_task(later())
    got = await broker.leases.wait(rec.lease_id, 5)
    await task
    assert got.state == "granted"


def test_a_queued_request_under_a_long_poll_is_not_dropped(world):
    book, _, clock = world
    rec = ask(book, not_before=clock.now + timedelta(hours=1), wait_s=0)  # a GET ?wait_s=60 polls it from here

    async def run() -> None:
        poll = asyncio.create_task(book.wait(rec.lease_id, 60))
        await asyncio.sleep(0)
        clock.advance(45)  # past the 30 s unpolled limit while the long poll is still open
        book.tick()
        assert rec.state == "queued"
        poll.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await poll

    asyncio.run(run())
    assert not book._polling


def test_a_long_poll_that_times_out_leaves_no_waiter(world):
    book, _, clock = world
    rec = ask(book, not_before=clock.now + timedelta(hours=1), wait_s=0)

    async def run() -> None:
        got = await book.wait(rec.lease_id, 0.01)
        assert got is rec and rec.state == "queued"

    asyncio.run(run())
    assert rec.lease_id not in book._waiters and not book._polling


async def test_the_read_routes_and_the_stream_say_each_queued_leases_place(monkeypatch) -> None:
    """#147: the serving order is not arrival order, and a lease is sent again when only its place changes."""
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "t")
    broker = Broker(CONFIG.model_copy(update={"admission": "enforce"}), policy=Policy())
    broker.nodes["rtx3090"] = node("rtx3090", admissible=1000)
    app = create_app(broker=broker, poll=False)

    def ask(tenant: str, priority: str):
        here = GpuConstraints(node="rtx3090")
        req = LeaseRequest(tenant=tenant, target="in-process", vram_mb=5000, priority=priority, constraints=here)
        return broker.leases.request(req)

    first = ask("first", "batch")

    async def still_connected() -> bool:
        return False

    stream = event_stream(broker, StreamReady(mode="admission", report_only=False), still_connected)

    async def until(tenant: str, position: int | None) -> None:
        """Read to the lease event saying *tenant* is at *position*; a changed ``reason`` sends others between."""
        async with asyncio.timeout(5):
            async for chunk in stream:
                if not chunk.startswith("event: lease"):
                    continue
                data = json.loads(chunk.split("data: ", 1)[1])
                if (data["tenant"], data["position"]) == (tenant, position):
                    return

    try:
        await until("first", 0)  # the replay
        later = ask("later", "interactive")
        await until("later", 0)
        await until("first", 1)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://vramstoker") as client:
            listed = (await client.get("/leases")).json()
            assert {r["tenant"]: r["position"] for r in listed} == {"first": 1, "later": 0}
            queue = (await client.get("/queue")).json()
            assert [(r["tenant"], r["position"]) for r in queue] == [("first", 1), ("later", 0)]
            broker.leases.release(later.lease_id, LeaseRelease())
            await until("later", None)
            await until("first", 0)
            ended = (await client.get("/leases", params={"all": True})).json()
            assert {r["tenant"]: r["position"] for r in ended} == {"first": 0, "later": None}
    finally:
        await stream.aclose()
    assert first.state == "queued"


async def test_the_stream_sends_a_queued_lease_again_when_only_waiting_moved_it(monkeypatch) -> None:
    """A lease climbs a class by waiting (AGING_S), which changes no record: the next keepalive says so."""
    monkeypatch.setattr("vramstoker.server.app.SSE_KEEPALIVE_S", 0.01)
    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    broker = Broker(CONFIG.model_copy(update={"admission": "enforce"}), policy=Policy())
    broker.leases._clock = lambda: now[0]
    broker.nodes["rtx3090"] = node("rtx3090", admissible=1000)

    def ask(tenant: str, priority: str) -> None:
        here = GpuConstraints(node="rtx3090")
        req = LeaseRequest(tenant=tenant, target="in-process", vram_mb=5000, priority=priority, constraints=here)
        broker.leases.request(req)

    ask("old", "background")
    now[0] += timedelta(seconds=1)
    ask("new", "batch")

    async def still_connected() -> bool:
        return False

    stream = event_stream(broker, StreamReady(mode="admission", report_only=False), still_connected)
    seen: list[tuple[str, int]] = []
    ready = False
    try:
        async with asyncio.timeout(5):
            async for chunk in stream:
                if chunk.startswith("event: lease"):
                    data = json.loads(chunk.split("data: ", 1)[1])
                    seen.append((data["tenant"], data["position"]))
                if chunk.startswith("event: ready"):
                    assert sorted(seen) == [("new", 0), ("old", 1)]
                    seen.clear()
                    ready = True
                    now[0] += timedelta(
                        seconds=AGING_S - 1
                    )  # "old" has waited AGING_S: batch now, and it arrived first
                if ready and len(seen) == 2:
                    break
    finally:
        await stream.aclose()
    assert sorted(seen) == [("new", 1), ("old", 0)]


def test_candidates_skip_services_whose_node_was_removed_from_config() -> None:
    from vramstoker.broker.config import NodeConfig
    from vramstoker.models import ContainerEntry, PortMap

    cfg = BrokerConfig.model_validate({"nodes": {"rtx4060": {"agent_url": "http://192.0.2.11:9110"}}})
    broker = Broker(cfg)
    broker.registry.put_operator_node("extra", NodeConfig(agent_url="http://192.0.2.12:9110"))
    broker.registry.register(
        TenantManifest.model_validate(
            {
                "tenant": "t",
                "node": "extra",
                "residents": [{"name": "svc", "adapter": "argus-http", "port": 8000, "container": "svc"}],
            }
        )
    )
    broker.registry.observe(
        "extra",
        [
            ContainerEntry(
                id="1" * 12,
                name="svc",
                running=True,
                ports=[PortMap(private=8000, public=8000, proto="tcp", ips=["0.0.0.0"])],
            )
        ],
    )
    broker.reconcile()
    approval_ids = [p.approval for p in broker.registry.placements if p.tenant == "t" and p.approval]
    broker.registry.approve_tenant("t", approval_ids)
    broker.reconcile()
    assert any(s.id == "svc" and s.node == "extra" and not s.pending for s in broker.config.services)

    # Removing the operator node drops it from config.nodes while the registered service still sits in config.services
    # until the next reconcile().
    assert broker.registry.delete_operator_node("extra") is True
    assert "extra" not in broker.config.nodes
    rec = broker.leases.request(LeaseRequest(tenant="t", target="svc", vram_mb=0))
    assert rec.node is None
    assert rec.reason is not None and "no configured service" in rec.reason

    # When another configured service also serves the target, placement skips the removed node and picks the live one.
    broker.config.services.append(
        broker.config.services[0].model_copy(
            update={"id": "svc-live", "node": "rtx4060", "serves": ["svc"], "base_url": "http://192.0.2.11:8000"}
        )
    )
    rec_live = broker.leases.request(LeaseRequest(tenant="t", target="svc", vram_mb=0))
    assert rec_live.node == "rtx4060"


def test_loopback_guard_fails_closed_when_this_machine_only_attribute_is_missing() -> None:
    from vramstoker.broker.leases import candidates

    class ServiceWithoutFlag:
        id = "local-svc"
        node = "rtx4060"
        base_url = "http://127.0.0.1:8000"
        pending = False

        def answers(self, name: str | None) -> bool:
            return name == "local-svc"

    cfg = BrokerConfig.model_validate({"nodes": {"rtx4060": {"agent_url": "http://127.0.0.1:9110"}}})
    cfg.services.append(ServiceWithoutFlag())  # type: ignore[arg-type]
    rec = LeaseRequest(tenant="t", target="local-svc", vram_mb=0)
    with pytest.raises(AttributeError, match="this_machine_only"):
        candidates(
            SimpleNamespace(target=rec.target),  # type: ignore[arg-type]
            GpuConstraints(),
            None,
            cfg,
            {"rtx4060": node("rtx4060")},
            local=False,
        )
