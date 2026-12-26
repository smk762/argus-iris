"""vLLM and SGLang (#207, #209). No real server was run: the replies are written from their sources (vLLM v0.35.0,
SGLang v1.0.0), and the VRAM beside them is made up."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
from argus_cortex.gpu_wire import LeaseRequest

from vramstoker.broker.actions import ActionError, evict_resident
from vramstoker.broker.adapters import build_adapter
from vramstoker.broker.config import BrokerConfig, ServiceConfig
from vramstoker.broker.policy import Policy
from vramstoker.broker.state import Broker
from vramstoker.models import GpuInfo, GpuProcess, NodeSnapshot, ResidentSource

T0 = datetime(2026, 12, 20, tzinfo=UTC)
ENGINES = ["vllm", "sglang"]
MODEL = "Qwen/Qwen3-8B"


def svc(adapter: str, **kw) -> dict:
    base = {"id": "llm", "node": "gpu0", "adapter": adapter, "base_url": "http://llm:8000", "container": "llm"}
    return base | kw


def vllm_metrics(running: float = 0, waiting: float = 0, sleep_level: int | None = None) -> str:
    labels = f'engine="0",model_name="{MODEL}"'
    lines = [
        "# TYPE vllm:num_requests_running gauge",
        f"vllm:num_requests_running{{{labels}}} {running}",
        f"vllm:num_requests_waiting{{{labels}}} {waiting}",
        f'vllm:num_requests_waiting_by_reason{{{labels},reason="capacity"}} 7.0',
    ]
    states = {"awake": sleep_level is None, "weights_offloaded": sleep_level == 1, "discard_all": sleep_level == 2}
    lines += [f'vllm:engine_sleep_state{{{labels},sleep_state="{s}"}} {float(v)}' for s, v in states.items()]
    return "\n".join(lines) + "\n"


class World:
    """One server on a card whose used memory follows whether its container runs."""

    def __init__(self) -> None:
        self.running = 0
        self.waiting = 0
        self.sleep_level: int | None = None
        self.up = True  # the container
        self.replies: dict[str, httpx.Response] = {}  # path -> a reply in place of the server's own
        self.calls: list[str] = []  # everything that was not a GET
        self.gets: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "agent":
            if request.method == "POST":
                self.calls.append(str(request.url))
                self.up = not path.endswith("/stop")
                return httpx.Response(200, json={"ok": True})
            used = 1000 if self.up else 0
            procs = [GpuProcess(pid=7, gpu=0, vram_mb=used, container="llm", first_seen=T0, idle_s=900)]
            snap = NodeSnapshot(
                node="gpu0",
                taken_at=T0,
                agent_version="t",
                gpus=[GpuInfo(index=0, name="g", uuid="d", total_mb=8192, free_mb=8192 - used, used_mb=used)],
                processes=procs if used else [],
            )
            return httpx.Response(200, json=snap.model_dump(mode="json"))
        if request.method != "GET":
            self.calls.append(str(request.url))
        if not self.up:
            raise httpx.ConnectError("refused")
        self.gets.append(path)
        if path in self.replies:
            return self.replies[path]
        if path == "/v1/models":
            return httpx.Response(200, json={"object": "list", "data": [{"id": MODEL, "object": "model"}]})
        if path == "/metrics":
            return httpx.Response(200, text=vllm_metrics(self.running, self.waiting, self.sleep_level))
        if path == "/v1/loads":
            load = {"dp_rank": 0, "num_running_reqs": self.running, "num_waiting_reqs": self.waiting}
            return httpx.Response(200, json={"version": "1.0.0", "loads": [load, load | {"dp_rank": 1}]})
        return httpx.Response(404)


def client_for(world: World) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(world.handler))


async def read(world: World, adapter: str):
    async with client_for(world) as client:
        return await build_adapter(ServiceConfig(**svc(adapter))).read(client)


async def broker_for(world: World, adapter: str, policy: Policy | None = None, **kw) -> Broker:
    config = {"nodes": {"gpu0": {"agent_url": "http://agent:9110"}}, "services": [svc(adapter, **kw)]}
    config = BrokerConfig.model_validate(config | {"evict_confirm_s": 0.1})
    broker = Broker(config, client=client_for(world), policy=policy)
    await broker.poll_once()
    return broker


@pytest.mark.parametrize(("adapter", "path", "engines"), [("vllm", "/metrics", 1), ("sglang", "/v1/loads", 2)])
async def test_lists_the_model_and_says_when_it_is_busy(adapter, path, engines):
    world = World()
    reading = await read(world, adapter)
    assert (reading.up, reading.busy) == (True, False)
    assert reading.detail == {"models": [MODEL], "sleeping": [], "model_state": "gpu"}
    assert world.gets == ["/v1/models", path]

    world.running, world.waiting = 2, 1
    reading = await read(world, adapter)
    assert (reading.busy, reading.queue_running, reading.queue_pending) == (True, 2 * engines, engines)


@pytest.mark.parametrize(("level", "state"), [(0, "gpu"), (1, "cpu"), (2, "cpu")])
async def test_a_vllm_something_else_put_to_sleep(level, state):
    world = World()
    world.sleep_level = level
    reading = await read(world, "vllm")
    assert reading.detail["model_state"] == state
    assert reading.detail["sleeping"] == ([MODEL] if state == "cpu" else [])


def loads(value: str) -> httpx.Response:
    body = f'{{"loads": [{{"num_running_reqs": {value}, "num_waiting_reqs": 0}}]}}'
    return httpx.Response(200, text=body, headers={"content-type": "application/json"})


@pytest.mark.parametrize(
    ("adapter", "path", "reply"),
    [
        ("vllm", "/metrics", httpx.Response(404)),
        ("vllm", "/metrics", httpx.Response(200, text="# no gauges\n")),
        ("vllm", "/metrics", httpx.Response(200, text=vllm_metrics(float("inf")))),
        ("vllm", "/metrics", httpx.Response(200, text=vllm_metrics(waiting=float("nan")))),
        ("vllm", "/metrics", httpx.Response(200, text="vllm:num_requests_running{} \n")),
        ("sglang", "/v1/loads", httpx.Response(404)),
        ("sglang", "/v1/loads", httpx.Response(200, json={"loads": []})),
        ("sglang", "/v1/loads", httpx.Response(200, json={"loads": [{}]})),
        ("sglang", "/v1/loads", httpx.Response(200, json=[1])),
        ("sglang", "/v1/loads", loads("Infinity")),
        ("sglang", "/v1/loads", loads("NaN")),
    ],
)
async def test_a_server_that_will_not_say_is_busy(adapter, path, reply):
    world = World()
    world.replies[path] = reply
    reading = await read(world, adapter)
    assert (reading.up, reading.busy) == (True, True)
    assert reading.detail["busy_unknown"]


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(401),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json=[1]),
        httpx.Response(200, json={"data": []}),
        httpx.Response(200, json={"data": [1]}),
    ],
)
@pytest.mark.parametrize("adapter", ENGINES)
async def test_no_model_list_is_down_and_not_idle(adapter, reply):
    world = World()
    world.replies["/v1/models"] = reply
    reading = await read(world, adapter)
    assert (reading.up, reading.busy) == (False, True)


@pytest.mark.parametrize("adapter", ENGINES)
async def test_freed_only_by_stopping_it_and_never_told_to_release(adapter, monkeypatch):
    monkeypatch.setenv("VRAMSTOKER_AGENT_TOKEN", "t")
    world = World()
    broker = await broker_for(world, adapter)
    (r,) = broker.nodes["gpu0"].residents
    assert (r.source, r.vram_mb, r.idle_s) == (ResidentSource(adapter), 1000, 900)
    with pytest.raises(ActionError, match=f"a {adapter} server") as err:
        await evict_resident(broker, r.id)
    assert err.value.status == 422 and world.calls == []
    assert r.id in broker._held_on(broker.nodes["gpu0"])[0]  # admission can never free it

    broker = await broker_for(world, adapter, evict_by="stop")
    result = await evict_resident(broker, r.id, poll_s=0.01)
    assert world.calls == ["http://agent:9110/containers/llm/stop"]
    assert (result.action, result.confirmed) == ("stop", True)


@pytest.mark.parametrize("adapter", ENGINES)
async def test_idle_kill_reports_before_it_acts(adapter):
    policy = Policy.model_validate({"residents": [{"match": {"resident": "gpu0/llm"}, "idle_kill": 60}]})
    world = World()
    broker = await broker_for(world, adapter, policy, evict_by="stop")
    (r,) = broker.nodes["gpu0"].residents
    assert not r.policy.enforce
    await broker.residency.step()
    assert world.calls == []


async def enforcing(world: World, adapter: str) -> Broker:
    config = BrokerConfig.model_validate(
        {
            "nodes": {"gpu0": {"agent_url": "http://agent:9110"}},
            "services": [svc(adapter, evict_by="stop")],
            "admission": "enforce",
            "admission_min_idle_s": 0,
        }
    )
    policy = Policy.model_validate({"residents": [{"match": {"resident": "gpu0/llm"}, "enforce": True}]})
    broker = Broker(config, client=client_for(world), policy=policy)
    broker.leases._evict = lambda lease_id, ids: None
    await broker.poll_once()
    return broker


def lease(broker: Broker, target: str, **kw):
    body = {"tenant": "t", "target": target, "vram_mb": 7000, "priority": "interactive"}
    return broker.leases.request(LeaseRequest.model_validate(body | kw))


@pytest.mark.parametrize("adapter", ENGINES)
async def test_a_lease_naming_the_served_model(adapter):
    broker = await enforcing(World(), adapter)
    rec = lease(broker, f"{adapter}:{MODEL}", model_mb=6500)  # 500 MB of work beside the loaded model
    assert rec.state == "granted"
    (r,) = broker.nodes["gpu0"].residents
    assert broker.leases.in_use(r)
    broker.leases._end(rec, "released", broker.leases._clock())
    assert broker.leases.last_used(r) is not None


@pytest.mark.parametrize("adapter", ENGINES)
async def test_the_server_is_not_stopped_to_make_room_for_its_own_lease(adapter):
    broker = await enforcing(World(), adapter)
    assert lease(broker, f"{adapter}:other", vram_mb=7500).state == "queued"
    assert broker.leases._evicting == {}


@pytest.mark.parametrize("adapter", ENGINES)
async def test_a_lease_goes_to_the_server_that_serves_its_model(adapter):
    """Two servers on a node, one model each: the busier one still gets the lease naming its model."""
    other = "meta-llama/Llama-3.1-8B"
    world = World()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "other" and request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": other}]})
        return world.handler(request)

    second = svc(adapter, id="llm2", base_url="http://other:8000", container="llm2")
    config = BrokerConfig.model_validate(
        {"nodes": {"gpu0": {"agent_url": "http://agent:9110"}}, "services": [svc(adapter), second]}
    )
    broker = Broker(config, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    await broker.poll_once()
    first = lease(broker, f"{adapter}:{other}")
    assert first.base_url == "http://other:8000"
    assert lease(broker, f"{adapter}:{other}").base_url == "http://other:8000"  # loaded, but still the only one
    assert lease(broker, f"{adapter}:{MODEL}").base_url == "http://llm:8000"


@pytest.mark.parametrize(("sleep_level", "calls"), [(1, []), (None, ["http://agent:9110/containers/llm/stop"])])
async def test_unload_after_does_not_stop_a_sleeping_vllm(sleep_level, calls, monkeypatch):
    monkeypatch.setenv("VRAMSTOKER_AGENT_TOKEN", "t")
    monkeypatch.setattr("vramstoker.broker.actions.EVICT_POLL_S", 0.01)
    rule = {"match": {"resident": "gpu0/llm"}, "idle_kill": 60, "unload_after": 60, "enforce": True}
    world = World()
    world.sleep_level = sleep_level  # awake, it is idle-killed: the rule does reach it
    broker = await broker_for(world, "vllm", Policy.model_validate({"residents": [rule]}), evict_by="stop")
    await broker.residency.step()
    assert world.calls == calls
