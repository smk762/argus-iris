"""llama.cpp's llama-server (#208). The replies are trimmed from a real server (b13499, CPU); the VRAM beside them
is made up, since that server had no GPU."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest
from argus_cortex.gpu_wire import LeaseRequest

from vramstoker.broker.actions import ActionError, evict_resident
from vramstoker.broker.adapters import build_adapter
from vramstoker.broker.config import BrokerConfig, ServiceConfig
from vramstoker.broker.policy import Policy
from vramstoker.broker.resident_facts import no_unload
from vramstoker.broker.state import Broker
from vramstoker.models import GpuInfo, GpuProcess, NodeSnapshot, ResidentSource

T0 = datetime(2026, 12, 20, tzinfo=UTC)
NOT_SUPPORTED = {"error": {"code": 501, "message": "Start it with `--metrics`", "type": "not_supported_error"}}
NOT_RUNNING = {"error": {"code": 400, "message": "model is not running", "type": "invalid_request_error"}}
SVC = {"id": "llama", "node": "gpu0", "adapter": "llama-cpp", "base_url": "http://llama:8080", "container": "llama"}


def metrics(processing: int = 0, deferred: int = 0) -> str:
    return (
        "# HELP llamacpp:requests_processing Number of requests processing.\n"
        "# TYPE llamacpp:requests_processing gauge\n"
        "llamacpp:prompt_tokens_total 0\n"
        f"llamacpp:requests_processing {processing}\n"
        f"llamacpp:requests_deferred {deferred}\n"
        'llamacpp:prompt_cache_disk_skips_total{reason="lora"} 0\n'
    )


class World:
    """A router with two models (or a single-model server) on a card whose used memory follows what is loaded."""

    def __init__(self, *, router: bool = True) -> None:
        self.router = router
        self.states = {"tiny-a": "loaded", "tiny-b": "unloaded"}
        self.sleeping = False  # single-model mode
        self.processing = 0
        self.has_metrics = True
        self.has_slots = True
        self.running = True
        self.keeps_memory = False  # the server says unloaded but the card does not give it back
        self.unload_reply: httpx.Response | None = None
        self.calls: list[str] = []
        self.gets: list[str] = []

    def used_mb(self) -> int:
        if not self.running:
            return 0
        if self.keeps_memory:
            return 1000
        if not self.router:
            return 100 if self.sleeping else 1000
        return 1000 * sum(s != "unloaded" for s in self.states.values())

    def handler(self, request: httpx.Request) -> httpx.Response:
        url, path = str(request.url), request.url.path
        if request.url.host == "agent":
            if request.method == "POST":
                self.calls.append(url)
                self.running = not path.endswith("/stop")
                return httpx.Response(200, json={"ok": True})
            used = self.used_mb()
            procs = [GpuProcess(pid=7, gpu=0, vram_mb=used, container="llama", first_seen=T0, idle_s=900)]
            snap = NodeSnapshot(
                node="gpu0",
                taken_at=T0,
                agent_version="t",
                gpus=[GpuInfo(index=0, name="g", uuid="d", total_mb=8192, free_mb=8192 - used, used_mb=used)],
                processes=procs if used else [],
            )
            return httpx.Response(200, json=snap.model_dump(mode="json"))
        if not self.running:
            raise httpx.ConnectError(f"refused {url}")
        if request.method == "POST":
            self.calls.append(url)
            assert path == "/models/unload"
            if self.unload_reply is not None:
                return self.unload_reply
            name = json.loads(request.content)["model"]
            if self.states[name] == "unloaded":
                return httpx.Response(400, json=NOT_RUNNING)
            self.states[name] = "unloaded"
            return httpx.Response(200, json={"success": True})
        self.gets.append(path)
        if path == "/props":
            if self.router:
                return httpx.Response(200, json={"role": "router", "max_instances": 4, "model_path": "none"})
            props = {"model_alias": "/models/tiny.gguf", "model_path": "/models/tiny.gguf"}
            return httpx.Response(200, json=props | {"is_sleeping": self.sleeping, "total_slots": 4})
        if path == "/models":
            data = [{"id": n, "object": "model", "status": {"value": s}} for n, s in self.states.items()]
            return httpx.Response(200, json={"data": data, "object": "list"})
        if path == "/metrics":
            if not self.has_metrics:
                return httpx.Response(501, json=NOT_SUPPORTED)
            return httpx.Response(200, text=metrics(self.processing))
        if path == "/slots" and self.has_slots:
            slots = [{"id": 0, "is_processing": self.processing > 0}, {"id": 1, "is_processing": False}]
            return httpx.Response(200, json=slots)
        return httpx.Response(501, json=NOT_SUPPORTED)


async def read(world: World, **svc):
    async with httpx.AsyncClient(transport=httpx.MockTransport(world.handler)) as client:
        return await build_adapter(ServiceConfig(**SVC | svc)).read(client)


def cfg(**svc) -> BrokerConfig:
    return BrokerConfig.model_validate(
        {
            "nodes": {"gpu0": {"agent_url": "http://agent:9110"}},
            "services": [SVC | svc],
            "evict_confirm_s": 0.1,
        }
    )


async def broker_for(world: World, policy: Policy | None = None, **svc) -> Broker:
    client = httpx.AsyncClient(transport=httpx.MockTransport(world.handler))
    broker = Broker(cfg(**svc), client=client, policy=policy)
    await broker.poll_once()
    return broker


async def test_router_lists_what_is_loaded_and_says_when_it_is_busy():
    world = World()
    world.states = {"tiny-a": "loaded", "tiny-b": "sleeping", "tiny-c": "unloaded"}
    reading = await read(world)
    assert (reading.up, reading.busy) == (True, False)
    assert reading.detail == {
        "server_mode": "router",
        "models": ["tiny-a"],
        "sleeping": ["tiny-b"],
        "model_state": "gpu",
    }
    assert reading.available is None  # a router loads others on demand
    assert world.gets == ["/props", "/models", "/metrics"]  # the sleeping and unloaded ones are not asked

    world.processing = 2
    reading = await read(world)
    assert (reading.busy, reading.queue_running) == (True, 2)


async def test_a_loading_model_is_busy():
    world = World()
    world.states = {"tiny-a": "loading"}
    assert (await read(world)).busy is True
    assert "/metrics" not in world.gets


async def test_single_model_server():
    world = World(router=False)
    reading = await read(world)
    assert reading.detail == {"server_mode": "single", "models": ["tiny.gguf"], "sleeping": [], "model_state": "gpu"}
    assert reading.busy is False
    assert reading.available == ["tiny.gguf"]  # what placement skips it by, for a lease naming another model

    world.sleeping, world.gets = True, []
    reading = await read(world)
    assert (reading.busy, reading.detail["model_state"], reading.detail["models"]) == (False, "unloaded", [])
    assert world.gets == ["/props"]  # nothing that could wake it


@pytest.mark.parametrize("router", [True, False])
async def test_without_metrics_busy_comes_from_slots(router):
    world = World(router=router)
    world.has_metrics, world.processing = False, 1
    reading = await read(world)
    assert (reading.busy, reading.queue_running) == (True, 1)
    world.processing = 0
    assert (await read(world)).busy is False


async def test_a_server_that_will_not_say_is_busy():
    world = World()
    world.has_metrics = world.has_slots = False
    reading = await read(world)
    assert reading.busy is True
    assert "--metrics" in reading.detail["busy_unknown"]


@pytest.mark.parametrize(
    ("reply", "up"),
    [
        (httpx.Response(503, json={"error": {"code": 503, "message": "Loading model"}}), True),
        (httpx.Response(503, text="Service Unavailable"), False),
        (httpx.Response(401, json={"error": {"code": 401}}), False),
        (httpx.Response(200, json={"status": "ok"}), False),  # some other service
        (httpx.Response(200, json=[1]), False),
    ],
)
async def test_props_that_are_not_a_ready_server(reply, up):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: reply)) as client:
        reading = await build_adapter(ServiceConfig(**SVC)).read(client)
    assert (reading.up, reading.busy) == (up, True)


async def test_router_evict_unloads_every_model_and_confirms_on_nvml():
    world = World()
    world.states = {"tiny-a": "loaded", "tiny-b": "sleeping"}
    broker = await broker_for(world)
    (r,) = broker.nodes["gpu0"].residents
    assert (r.id, r.source, r.vram_mb, r.idle_s) == ("gpu0/llama", ResidentSource.LLAMA_CPP, 2000, 900)

    result = await evict_resident(broker, r.id, poll_s=0.01)
    assert world.calls == ["http://llama:8080/models/unload?wait=1"] * 2
    assert (result.action, result.route, result.confirmed, result.after_mb) == ("unload", "/models/unload", True, 0)


async def test_router_evict_is_not_confirmed_on_the_servers_word():
    world = World()
    broker = await broker_for(world)
    world.keeps_memory = True
    result = await evict_resident(broker, "gpu0/llama", poll_s=0.01)
    assert world.states["tiny-a"] == "unloaded" and result.confirmed is False


async def test_router_evict_refusals():
    world = World()
    broker = await broker_for(world)
    with pytest.raises(ActionError) as err:
        await evict_resident(broker, "gpu0/llama", mode="evict")  # no CPU stage
    assert err.value.status == 422 and world.calls == []

    world.processing = 1
    with pytest.raises(ActionError) as err:
        await evict_resident(broker, "gpu0/llama")
    assert err.value.status == 409 and world.calls == []

    world.processing = 0
    world.unload_reply = httpx.Response(500, text="boom")
    with pytest.raises(ActionError, match="HTTP 500"):
        await evict_resident(broker, "gpu0/llama")


async def test_a_model_gone_since_the_poll_is_not_a_failure():
    world = World()
    broker = await broker_for(world)
    world.unload_reply = httpx.Response(400, json=NOT_RUNNING)
    assert (await evict_resident(broker, "gpu0/llama", poll_s=0.01)).confirmed is False


async def test_a_single_model_server_is_freed_only_by_stopping_it(monkeypatch):
    monkeypatch.setenv("VRAMSTOKER_AGENT_TOKEN", "t")
    world = World(router=False)
    broker = await broker_for(world)
    with pytest.raises(ActionError, match="not a llama.cpp router") as err:
        await evict_resident(broker, "gpu0/llama")
    assert err.value.status == 422 and world.calls == []
    assert "gpu0/llama" in broker._held_on(broker.nodes["gpu0"])[0]  # admission can never free it

    broker = await broker_for(world, evict_by="stop")
    assert broker._held_on(broker.nodes["gpu0"])[0] == {}
    result = await evict_resident(broker, "gpu0/llama", poll_s=0.01)
    assert world.calls == ["http://agent:9110/containers/llama/stop"]
    assert (result.action, result.confirmed) == ("stop", True)


@pytest.mark.parametrize(
    ("router", "note"), [(False, "due, but vramstoker has no adapter for it"), (True, "idle-kill due")]
)
async def test_idle_kill_reports_before_it_acts(router, note):
    policy = Policy.model_validate({"residents": [{"match": {"resident": "gpu0/llama"}, "idle_kill": 60}]})
    world = World(router=router)
    broker = await broker_for(world, policy)
    (r,) = broker.nodes["gpu0"].residents
    assert (r.policy.note, r.policy.enforce, no_unload(r)) == (note, False, not router)
    await broker.residency.step()
    assert world.calls == []


async def test_a_server_that_stops_answering_is_not_idle(monkeypatch):
    monkeypatch.setenv("VRAMSTOKER_AGENT_TOKEN", "t")
    world = World(router=False)
    handler = world.handler

    def hung(request):
        if request.url.host != "agent":
            raise httpx.ReadTimeout("timed out")
        return handler(request)

    world.handler = hung  # its process still holds the card
    broker = await broker_for(world, evict_by="stop")
    (r,) = broker.nodes["gpu0"].residents
    assert (r.busy, r.idle_s) == (True, None)
    with pytest.raises(ActionError) as err:
        await evict_resident(broker, r.id)
    assert err.value.status == 409 and world.calls == []


async def test_a_token_with_a_newline_is_not_quoted_into_the_error(monkeypatch):
    monkeypatch.setenv("LLAMA_KEY", "sekret\n")
    assert ServiceConfig(**SVC, token_env="LLAMA_KEY").headers() == {"Authorization": "Bearer sekret"}


def lease(broker: Broker, target: str, **kw):
    body = {"tenant": "t", "target": target, "vram_mb": 7000, "priority": "interactive"}
    return broker.leases.request(LeaseRequest.model_validate(body | kw))


async def enforcing(world: World, **svc) -> Broker:
    client = httpx.AsyncClient(transport=httpx.MockTransport(world.handler))
    config = cfg(**svc).model_copy(update={"admission": "enforce", "admission_min_idle_s": 0})
    policy = Policy.model_validate({"residents": [{"match": {"resident": "gpu0/llama"}, "enforce": True}]})
    broker = Broker(config, client=client, policy=policy)
    broker.leases._evict = lambda lease_id, ids: None
    await broker.poll_once()
    return broker


async def test_a_loaded_model_is_not_counted_again_or_evicted_for_its_own_lease():
    broker = await enforcing(World())
    rec = lease(broker, "llama-cpp:tiny-a", vram_mb=7000, model_mb=6500)  # 500 MB of work beside the loaded model
    assert rec.state == "granted"


async def test_a_single_server_is_not_stopped_to_make_room_for_its_own_lease():
    broker = await enforcing(World(router=False), evict_by="stop")
    assert lease(broker, "llama-cpp:other", vram_mb=7500).state == "queued"
    assert broker.leases._evicting == {}


async def test_a_lease_naming_a_model_holds_the_whole_server():
    broker = await enforcing(World())
    rec = lease(broker, "llama-cpp:tiny-a", vram_mb=500)
    (r,) = broker.nodes["gpu0"].residents
    assert broker.leases.in_use(r)
    broker.leases._end(rec, "released", broker.leases._clock())
    assert broker.leases.last_used(r) is not None and broker.leases._class_of(r) == "interactive"
