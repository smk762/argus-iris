"""``evict_by: sleep`` for vLLM and SGLang (ADR-0031): vramstoker puts the server to sleep with its own route and wakes it
when it grants a lease there. These servers are fakes: their routes and replies are written from the vLLM and SGLang
sources as of 2026-12-22, and match what vLLM 0.35.0 and SGLang 1.0.1 answered when tried that day
(docs/compatibility.md). The VRAM beside them is made up."""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_openai_server import ENGINES, MODEL, T0, client_for, svc, vllm_metrics
from test_openai_server import World as ReadOnlyWorld

from vramstoker.broker.actions import ActionError, evict_resident, warm_service
from vramstoker.broker.adapters import openai_server
from vramstoker.broker.config import BrokerConfig, ServiceConfig
from vramstoker.broker.policy import Policy
from vramstoker.broker.state import Broker
from vramstoker.models import GpuInfo, GpuProcess, NodeSnapshot
from vramstoker.server.app import create_app

SLEEP = {"vllm": "/sleep", "sglang": "/release_memory_occupation"}
WAKE = {"vllm": "/wake_up", "sglang": "/resume_memory_occupation"}
LOADED_MB, ASLEEP_MB = 6000, 300  # asleep, a server keeps its CUDA context


class World(ReadOnlyWorld):
    """A server that can sleep: its weights leave the card, and it comes back when told to."""

    def __init__(self) -> None:
        super().__init__()
        self.asleep = False
        self.server_info = {"enable_memory_saver": True, "enable_weights_cpu_backup": True}

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "agent" and request.method == "GET":
            used = ASLEEP_MB if self.asleep else LOADED_MB
            snap = NodeSnapshot(
                node="gpu0",
                taken_at=T0,
                agent_version="t",
                gpus=[GpuInfo(index=0, name="g", uuid="d", total_mb=8192, free_mb=8192 - used, used_mb=used)],
                processes=[GpuProcess(pid=7, gpu=0, vram_mb=used, container="llm", first_seen=T0, idle_s=900)],
            )
            return httpx.Response(200, json=snap.model_dump(mode="json"))
        if request.url.host == "agent" or path in self.replies:
            return super().handler(request)
        if path == "/metrics":
            return httpx.Response(200, text=vllm_metrics(self.running, self.waiting, 1 if self.asleep else None))
        if path == "/server_info":
            return httpx.Response(200, json=self.server_info)
        if path in SLEEP.values():
            self.calls.append(f"{path}?{request.url.query.decode()}" if request.url.query else path)
            if path == SLEEP["sglang"] and self.running + self.waiting:
                message = "Memory was not released because requests are still running or queued. Finish them."
                return httpx.Response(400, json={"error": {"message": message}})
            self.asleep = True
            return httpx.Response(200, json={"status": "sleeping", "level": 1})
        if path in WAKE.values():
            self.calls.append(path)
            self.asleep = False
            return httpx.Response(200, json={"status": "awake", "tags": None})
        return super().handler(request)


async def broker_for(world: World, adapter: str, policy: Policy | None = None, **config) -> Broker:
    base = {
        "nodes": {"gpu0": {"agent_url": "http://agent:9110"}},
        "services": [svc(adapter, evict_by="sleep")],
        "evict_confirm_s": 0.1,
    }
    broker = Broker(BrokerConfig.model_validate(base | config), client=client_for(world), policy=policy)
    await broker.poll_once()
    return broker


def test_sleep_is_for_vllm_and_sglang_and_needs_no_container():
    for adapter in ENGINES:
        cfg = {"id": "llm", "node": "gpu0", "adapter": adapter, "base_url": "http://llm:8000", "evict_by": "sleep"}
        assert ServiceConfig(**cfg).evict_by == "sleep"
    with pytest.raises(ValidationError, match="evict_by: sleep needs adapter: vllm or sglang"):
        ServiceConfig(id="o", node="gpu0", adapter="external", base_url="http://o", container="o", evict_by="sleep")


@pytest.mark.parametrize("adapter", ENGINES)
async def test_evict_puts_the_server_to_sleep_and_nvml_confirms_it(adapter):
    world = World()
    broker = await broker_for(world, adapter)
    (r,) = broker.nodes["gpu0"].residents
    assert (r.vram_mb, r.detail["model_state"], r.detail["sleepable"]) == (LOADED_MB, "gpu", True)
    assert r.id not in broker._held_on(broker.nodes["gpu0"])[0]  # admission may free it

    with pytest.raises(ActionError, match="has no unload") as err:
        await evict_resident(broker, r.id, mode="unload")
    assert err.value.status == 422 and world.calls == []

    result = await evict_resident(broker, r.id, poll_s=0.01)
    # vLLM: level 1 keeps the weights in host RAM, and mode=wait lets requests in flight finish (its default aborts).
    assert world.calls == ["/sleep?level=1&mode=wait" if adapter == "vllm" else SLEEP[adapter]]
    assert (result.action, result.route, result.confirmed) == ("evict", SLEEP[adapter], True)
    assert (result.before_mb, result.after_mb, result.model_state) == (LOADED_MB, ASLEEP_MB, "cpu")
    (r,) = broker.nodes["gpu0"].residents
    assert (r.detail["models"], r.detail["sleeping"]) == ([], [MODEL])


@pytest.mark.parametrize("adapter", ENGINES)
async def test_a_busy_server_is_never_put_to_sleep(adapter):
    world = World()
    world.running = 1
    broker = await broker_for(world, adapter)
    (r,) = broker.nodes["gpu0"].residents
    with pytest.raises(ActionError, match="busy") as err:
        await evict_resident(broker, r.id)
    assert err.value.status == 409 and world.calls == []


async def test_an_sglang_that_takes_work_between_the_poll_and_the_release_refuses_as_busy(monkeypatch):
    world = World()
    broker = await broker_for(world, "sglang")
    (r,) = broker.nodes["gpu0"].residents
    world.replies["/v1/loads"] = httpx.Response(
        200, json={"loads": [{"dp_rank": 0, "num_running_reqs": 0, "num_waiting_reqs": 0}]}
    )
    world.running = 1  # vramstoker's poll still says idle; SGLang itself knows better
    with pytest.raises(ActionError, match="busy") as err:
        await evict_resident(broker, r.id)
    assert err.value.status == 409 and not world.asleep


async def test_an_sglang_whose_release_reply_was_lost_is_resumed_for_the_next_lease(monkeypatch):
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")

    class Lossy(World):
        def handler(self, request: httpx.Request) -> httpx.Response:
            reply = super().handler(request)
            if request.url.path == SLEEP["sglang"]:
                raise httpx.ReadTimeout("lost")  # it did release
            return reply

    world = Lossy()
    broker = await broker_for(world, "sglang")
    client = TestClient(create_app(broker=broker, poll=False), headers={"Authorization": "Bearer tok"})
    body = {"tenant": "t", "target": f"sglang:{MODEL}", "vram_mb": 1000}
    first = client.post("/leases", json=body).json()  # vramstoker now knows it is awake
    client.post(f"/leases/{first['lease_id']}/release", json={"outcome": "done"})
    (r,) = broker.nodes["gpu0"].residents
    with pytest.raises(ActionError, match="ReadTimeout"):
        await evict_resident(broker, r.id)
    assert world.asleep
    world.calls.clear()

    assert client.post("/leases", json=body).json()["state"] == "granted"
    assert world.calls == [WAKE["sglang"]] and not world.asleep


@pytest.mark.parametrize("flags", [{"enable_memory_saver": True}, {"enable_weights_cpu_backup": True}, {}])
async def test_an_sglang_that_would_lose_its_weights_is_never_released(flags):
    world = World()
    world.server_info = flags
    broker = await broker_for(world, "sglang")
    (r,) = broker.nodes["gpu0"].residents
    with pytest.raises(ActionError, match="--enable-memory-saver and --enable-weights-cpu-backup"):
        await evict_resident(broker, r.id)
    assert world.calls == [] and not world.asleep


async def test_a_vllm_started_without_sleep_mode_says_what_it_needs():
    world = World()
    world.replies["/sleep"] = httpx.Response(404)
    broker = await broker_for(world, "vllm")
    (r,) = broker.nodes["gpu0"].residents
    with pytest.raises(ActionError, match="--enable-sleep-mode and VLLM_SERVER_DEV_MODE=1"):
        await evict_resident(broker, r.id)


@pytest.mark.parametrize("adapter", ENGINES)
async def test_idle_kill_sleeps_it_once_and_never_tries_to_unload_it(adapter):
    rule = {"match": {"resident": "gpu0/llm"}, "idle_kill": 60, "unload_after": 0, "enforce": True}
    world = World()
    broker = await broker_for(world, adapter, Policy.model_validate({"residents": [rule]}))
    await broker.residency.step()
    assert len(world.calls) == 1 and world.asleep
    await broker.poll_once()
    await broker.residency.step()  # past unload_after too: asleep is as far as it goes
    assert len(world.calls) == 1


@pytest.mark.parametrize("adapter", ENGINES)
async def test_a_lease_granted_on_a_sleeping_server_wakes_it_before_the_caller_hears(adapter, monkeypatch):
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
    world = World()
    broker = await broker_for(world, adapter)
    (r,) = broker.nodes["gpu0"].residents
    await evict_resident(broker, r.id, poll_s=0.01)
    world.calls.clear()

    client = TestClient(create_app(broker=broker, poll=False), headers={"Authorization": "Bearer tok"})
    body = {"tenant": "t", "target": f"{adapter}:{MODEL}", "vram_mb": 1000}
    got = client.post("/leases", json=body).json()
    assert (got["state"], got["node"]) == ("granted", "gpu0")
    assert world.calls == [WAKE[adapter]] and not world.asleep
    (r,) = broker.nodes["gpu0"].residents
    assert (r.detail["model_state"], r.vram_mb) == ("gpu", LOADED_MB)  # the ledger counts the weights again

    # Awake now: neither a poll of that lease nor another lease calls the server again.
    assert client.get(f"/leases/{got['lease_id']}").json()["state"] == "granted"
    assert client.post("/leases", json=body).json()["state"] == "granted"
    assert world.calls == [WAKE[adapter]]


@pytest.mark.parametrize("adapter", ENGINES)
async def test_a_lease_poll_wakes_the_server_only_with_the_caller_token(adapter, monkeypatch):
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
    world = World()
    broker = await broker_for(world, adapter)
    client = TestClient(create_app(broker=broker, poll=False))
    caller = {"Authorization": "Bearer tok"}
    body = {"tenant": "t", "target": f"{adapter}:{MODEL}", "vram_mb": 1000}
    lease_id = client.post("/leases", json=body, headers=caller).json()["lease_id"]
    assert client.post("/residents/gpu0/llm/evict", headers=caller).status_code == 200
    world.calls.clear()

    # Anyone may read the lease, and GET /leases lists its id, but only a caller makes vramstoker act on the server.
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        resp = client.get(f"/leases/{lease_id}", headers=headers)
        assert (resp.status_code, resp.json()["state"]) == (200, "granted")
        assert world.calls == [] and world.asleep

    assert client.get(f"/leases/{lease_id}", headers=caller).json()["state"] == "granted"
    assert world.calls == [WAKE[adapter]] and not world.asleep


@pytest.mark.parametrize("adapter", ENGINES)
async def test_a_report_only_broker_grants_leases_but_never_wakes(adapter, monkeypatch):
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
    monkeypatch.setenv("VRAMSTOKER_REPORT_ONLY", "1")
    world = World()
    world.asleep = True
    broker = await broker_for(world, adapter)
    client = TestClient(create_app(broker=broker, poll=False), headers={"Authorization": "Bearer tok"})
    got = client.post("/leases", json={"tenant": "t", "target": adapter, "vram_mb": 1000}).json()
    assert got["state"] == "granted"
    assert client.get(f"/leases/{got['lease_id']}").json()["state"] == "granted"
    assert world.calls == [] and world.asleep


async def test_a_restarted_broker_resumes_an_sglang_once_since_it_cannot_ask(monkeypatch):
    # SGLang has no route that says its memory is released, and resuming one that is not released does nothing.
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
    world = World()
    world.asleep = True  # released by the broker that ran before this one
    broker = await broker_for(world, "sglang")
    client = TestClient(create_app(broker=broker, poll=False), headers={"Authorization": "Bearer tok"})
    body = {"tenant": "t", "target": "sglang", "vram_mb": 1000}
    assert client.post("/leases", json=body).json()["state"] == "granted"
    assert client.post("/leases", json=body).json()["state"] == "granted"
    assert world.calls == [WAKE["sglang"]] and not world.asleep


async def test_a_wake_that_fails_leaves_the_lease_granted(monkeypatch):
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
    world = World()
    world.asleep = True
    world.replies["/wake_up"] = httpx.Response(500, text="CUDA out of memory")
    broker = await broker_for(world, "vllm")
    client = TestClient(create_app(broker=broker, poll=False), headers={"Authorization": "Bearer tok"})
    resp = client.post("/leases", json={"tenant": "t", "target": "vllm", "vram_mb": 1000})
    assert (resp.status_code, resp.json()["state"]) == (200, "granted")


async def test_vllm_wake_up_with_empty_body_succeeds_when_metrics_report_awake(monkeypatch):
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")

    class BareWakeWorld(World):
        def handler(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/wake_up":
                self.calls.append("/wake_up")
                self.asleep = False
                return httpx.Response(200)
            return super().handler(request)

    world = BareWakeWorld()
    broker = await broker_for(world, "vllm")
    (r,) = broker.nodes["gpu0"].residents
    await evict_resident(broker, r.id, poll_s=0.01)
    world.calls.clear()

    client = TestClient(create_app(broker=broker, poll=False), headers={"Authorization": "Bearer tok"})
    body = {"tenant": "t", "target": f"vllm:{MODEL}", "vram_mb": 1000}
    got = client.post("/leases", json=body).json()
    assert (got["state"], got["node"]) == ("granted", "gpu0")
    assert world.calls == ["/wake_up"] and not world.asleep
    (r,) = broker.nodes["gpu0"].residents
    assert (r.detail["model_state"], r.vram_mb) == ("gpu", LOADED_MB)
    assert client.post("/leases", json=body).json()["state"] == "granted"
    assert world.calls == ["/wake_up"]

    await evict_resident(broker, r.id, poll_s=0.01)
    world.calls.clear()
    warm = client.post("/services/llm/warm?force=true")
    assert (warm.status_code, warm.json()["warmed"]) == (200, True)
    assert world.calls == ["/wake_up"]


async def test_vllm_wake_up_fails_when_metrics_still_report_sleeping(monkeypatch):
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
    world = World()
    world.asleep = True
    world.replies["/wake_up"] = httpx.Response(200)
    broker = await broker_for(world, "vllm")
    client = TestClient(create_app(broker=broker, poll=False), headers={"Authorization": "Bearer tok"})
    warm = client.post("/services/llm/warm?force=true")
    assert warm.status_code == 502
    assert "did not leave it awake" in warm.json()["detail"]


async def test_vllm_wake_up_fails_when_metrics_do_not_say_whether_it_sleeps(monkeypatch):
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
    world = World()
    world.asleep = True
    world.replies["/wake_up"] = httpx.Response(200)  # and it stays asleep
    lines = vllm_metrics().splitlines(keepends=True)
    metrics = "".join(line for line in lines if "engine_sleep_state" not in line)
    assert "vllm:num_requests_running{" in metrics  # exported asleep or awake: it says nothing about sleep
    world.replies["/metrics"] = httpx.Response(200, text=metrics)
    broker = await broker_for(world, "vllm")
    client = TestClient(create_app(broker=broker, poll=False), headers={"Authorization": "Bearer tok"})
    warm = client.post("/services/llm/warm?force=true")
    assert warm.status_code == 502
    assert "has no vllm:engine_sleep_state" in warm.json()["detail"]


@pytest.mark.parametrize("adapter", ENGINES)
async def test_a_server_without_evict_by_sleep_is_never_woken_or_slept(adapter, monkeypatch):
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
    world = World()
    world.asleep = True  # something else put it to sleep
    config = {"nodes": {"gpu0": {"agent_url": "http://agent:9110"}}, "services": [svc(adapter)]}
    broker = Broker(BrokerConfig.model_validate(config), client=client_for(world))
    await broker.poll_once()
    client = TestClient(create_app(broker=broker, poll=False), headers={"Authorization": "Bearer tok"})
    assert client.post("/leases", json={"tenant": "t", "target": adapter, "vram_mb": 1000}).json()["state"] == "granted"
    assert world.calls == []


@pytest.mark.parametrize("adapter", ENGINES)
async def test_warm_wakes_it(adapter):
    world = World()
    broker = await broker_for(world, adapter)
    (r,) = broker.nodes["gpu0"].residents
    await evict_resident(broker, r.id, poll_s=0.01)
    result = await warm_service(broker, "llm", force=True)
    assert (result.up, result.warmed) == (True, True)
    assert world.calls[-1] == WAKE[adapter] and not world.asleep


@pytest.mark.parametrize("adapter", ENGINES)
async def test_admission_never_sleeps_the_server_its_lease_is_for(adapter):
    world = World()
    broker = await broker_for(world, adapter, admission="enforce", admission_min_idle_s=0)
    evicted: list[list[str]] = []
    broker.leases._evict = lambda lease_id, ids: evicted.append(ids)
    from argus_cortex.gpu_wire import LeaseRequest  # noqa: PLC0415

    # Too big to fit beside what the server holds, and it names no model: the server itself is the only thing there.
    rec = broker.leases.request(LeaseRequest(tenant="t", target=adapter, vram_mb=4000))
    assert evicted == [] and rec.state in ("queued", "refused")


@pytest.mark.parametrize("adapter", ENGINES)
async def test_non_2xx_sleep_and_wake_replies_are_refused(adapter, monkeypatch):
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
    monkeypatch.setattr("vramstoker.broker.actions.EVICT_POLL_S", 0.01)
    world = World()
    broker = await broker_for(world, adapter)
    client = TestClient(create_app(broker=broker, poll=False), headers={"Authorization": "Bearer tok"})

    world.replies[SLEEP[adapter]] = httpx.Response(302, headers={"location": "/login"})
    resp = client.post("/residents/gpu0/llm/evict")
    assert resp.status_code == 502 and "HTTP 302" in resp.json()["detail"]
    (r,) = broker.nodes["gpu0"].residents
    assert (r.detail["model_state"], r.detail["models"]) == ("gpu", [MODEL])

    del world.replies[SLEEP[adapter]]
    assert client.post("/residents/gpu0/llm/evict").status_code == 200

    world.replies[WAKE[adapter]] = httpx.Response(302, headers={"location": "/login"})
    resp = client.post("/services/llm/warm?force=true")
    assert resp.status_code == 502 and "HTTP 302" in resp.json()["detail"]
    (r,) = broker.nodes["gpu0"].residents
    assert (r.detail["model_state"], r.detail["models"], r.detail["sleeping"]) == ("cpu", [], [MODEL])


@pytest.mark.parametrize("status", [302, 400, 500])
async def test_post_raises_sleep_refused_on_any_non_2xx_status(status):
    world = World()
    world.replies["/sleep"] = httpx.Response(status, text="nope")
    adapter = openai_server._OpenAIServerAdapter(ServiceConfig(**svc("vllm", evict_by="sleep")))
    async with client_for(world) as client:
        with pytest.raises(openai_server.SleepRefused, match=f"HTTP {status}"):
            await adapter._post(client, "/sleep")


@pytest.mark.parametrize("adapter_name", ENGINES)
@pytest.mark.parametrize("call", ["sleep", "wake"])
async def test_a_malformed_base_url_is_sleep_refused(adapter_name, call):
    # Config-file ServiceConfig only strips a trailing slash, so a bad port reaches sleep/wake.
    service = ServiceConfig.model_validate(svc(adapter_name, base_url="http://llm:ml", evict_by="sleep"))
    adapter = openai_server.VllmAdapter(service) if adapter_name == "vllm" else openai_server.SglangAdapter(service)
    async with httpx.AsyncClient() as client:
        with pytest.raises(openai_server.SleepRefused, match="InvalidURL"):
            await getattr(adapter, call)(client)
