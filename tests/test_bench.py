"""The benchmark (#318, ADR-0032): a caller that takes a lease, runs a fixed workload on an Ollama model and reports
speed, VRAM and power. The broker here is the real app; Ollama is a MockTransport that also plays the broker's poll."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from vramstoker import bench
from vramstoker.bench import BenchRequest, run_bench, targets
from vramstoker.broker.config import BrokerConfig
from vramstoker.broker.state import Broker
from vramstoker.cli import app as cli
from vramstoker.models import MIB, GpuInfo, NodeLedger, NodeState, Resident, ResidentSource, ServiceState
from vramstoker.server.app import create_app

TOKEN = "VRAMSTOKER_TEST_BENCH_CALLER"
MODEL = "qwen3:8b"
CONFIG = {
    "caller_token_env": TOKEN,
    "nodes": {"rtx4060": {"agent_url": "http://rtx4060:9110"}},
    "services": [
        {"id": "ollama", "node": "rtx4060", "adapter": "ollama", "base_url": "http://rtx4060:11434"},
        {"id": "comfyui", "node": "rtx4060", "adapter": "comfyui", "base_url": "http://rtx4060:8188"},
    ],
}
AUTH = {"Authorization": "Bearer tok"}


def node(*, loaded: bool = False, admissible: int = 7000, available=(MODEL,)) -> NodeState:
    return NodeState(
        name="rtx4060",
        agent_url="http://rtx4060:9110",
        reachable=True,
        last_seen=datetime(2026, 1, 1, tzinfo=UTC),
        gpu=GpuInfo(index=0, name="RTX 4060", uuid="u", total_mb=8192, free_mb=7000, used_mb=1192, power_w=18.0),
        ledger=NodeLedger(
            total_mb=8192,
            free_mb=7000,
            reserve_mb=0,
            headroom_mb=512,
            resident_mb=0,
            unattributed_mb=0,
            admissible_mb=admissible,
        ),
        services=[
            ServiceState(
                id="ollama", node="rtx4060", adapter="ollama", base_url="", up=True, available=list(available)
            ),
            ServiceState(id="comfyui", node="rtx4060", adapter="comfyui", base_url="", up=True),
        ],
        residents=[resident()] if loaded else [],
    )


def resident(ctx: int = 8192) -> Resident:
    return Resident(
        id=f"rtx4060/ollama/{MODEL}",
        node="rtx4060",
        service="ollama",
        source=ResidentSource.OLLAMA,
        model=MODEL,
        vram_mb=5600,
        detail={"context_length": ctx, "partial_offload": False},
    )


class World:
    """A broker with one node, and an Ollama that records what it is sent and whether a lease covered it."""

    def __init__(self, monkeypatch, *, enforce: bool = False, **node_kw) -> None:
        monkeypatch.setenv(TOKEN, "tok")
        for name, value in (("SAMPLE_S", 0.005), ("SETTLE_S", 0.05), ("MIN_RUN_S", 0.0), ("LEASE_WAIT_S", 0.05)):
            monkeypatch.setattr(bench, name, value)
        self.generates: list[dict] = []
        self.uncovered = 0
        cfg = BrokerConfig.model_validate(CONFIG | {"admission": "enforce" if enforce else "observe"})
        self.broker = Broker(cfg, client=httpx.AsyncClient(transport=httpx.MockTransport(self.ollama)))
        self.broker.nodes["rtx4060"] = node(**node_kw)
        self.app = create_app(broker=self.broker, poll=False)

    def polled(self) -> None:
        """What the broker's next poll would show: the model resident, the card drawing power."""
        state = self.broker.nodes["rtx4060"]
        self.broker.nodes["rtx4060"] = state.model_copy(
            update={
                "last_seen": state.last_seen + timedelta(seconds=5),
                "residents": [resident(state.residents[0].detail["context_length"] if state.residents else 4096)],
                "gpu": state.gpu.model_copy(update={"used_mb": 6800, "power_w": 110.0}),
            }
        )

    async def ollama(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/version":
            return httpx.Response(200, json={"version": "0.9.1"})
        if path == "/api/tags":
            details = {"parameter_size": "8.2B", "quantization_level": "Q4_K_M"}
            return httpx.Response(
                200,
                json={
                    "models": [{"name": MODEL, "size": 5000 * MIB, "digest": "abcdef0123456789", "details": details}]
                },
            )
        assert path == "/api/generate"
        body = json.loads(request.content)
        self.generates.append(body)
        granted = [r for r in self.broker.leases.active() if r.tenant == bench.TENANT and r.state == "granted"]
        self.uncovered += not granted
        self.polled()
        await asyncio.sleep(0.03)  # a run takes long enough for the benchmark to sample the node
        if not body["stream"]:
            return httpx.Response(200, json={"done": True, "load_duration": 2_000_000_000})
        lines = [
            {"response": "A", "done": False},
            {"response": "", "done": True, "eval_count": 256, "eval_duration": 4_000_000_000, "prompt_eval_count": 40},
        ]
        return httpx.Response(200, content="\n".join(json.dumps(x) for x in lines) + "\n")

    def link(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1", headers=AUTH)

    async def finished(self, link: httpx.AsyncClient) -> dict:
        for _ in range(400):
            view = (await link.get("/bench")).json()
            if view["current"] and view["current"]["state"] != "running":
                return view
            await asyncio.sleep(0.01)
        raise AssertionError("the benchmark never ended")


async def test_a_benchmark_takes_a_lease_runs_the_workload_and_reports(monkeypatch) -> None:
    world = World(monkeypatch)
    async with world.link() as link:
        started = await link.post("/bench", json={"service": "ollama", "model": MODEL})
        assert started.status_code == 202 and started.json()["current"]["state"] == "running"
        view = await world.finished(link)
    assert view["current"]["error"] is None
    report = view["current"]["report"]
    assert view["reports"] == [report]
    # A load, then the fixed workload three times, and never a call the lease did not cover.
    assert [g["stream"] for g in world.generates] == [False, True, True, True]
    assert world.uncovered == 0
    assert all(g["prompt"] == bench.PROMPT and g["options"]["num_predict"] == 256 for g in world.generates[1:])
    assert all("keep_alive" not in g for g in world.generates)
    assert (report["tokens_per_s"], len(report["runs"]), report["was_loaded"]) == (64.0, 3, False)
    assert report["load_s"] is not None and report["num_ctx"] == 4096
    assert (report["model_vram_mb"], report["gpu_used_peak_mb"]) == (5600, 6800)
    assert (report["gpu"], report["runtime_version"], report["quantization"]) == ("RTX 4060", "0.9.1", "Q4_K_M")
    # The idle 18 W from before the runs is not the workload's.
    assert report["power_w"] == 110.0 and report["power_samples"] >= 1 and report["tokens_per_wh"] > 0
    (rec,) = [r for r in world.broker.leases.leases.values() if r.tenant == bench.TENANT]
    assert (rec.state, rec.outcome, rec.target, rec.node) == ("released", "ok", f"ollama:{MODEL}", "rtx4060")
    assert (rec.vram_mb, rec.model_mb, rec.priority, rec.preemptible) == (
        5000 + bench.LOAD_MARGIN_MB,
        5000,
        "batch",
        True,
    )


async def test_a_loaded_model_keeps_its_context_and_is_not_reloaded(monkeypatch) -> None:
    world = World(monkeypatch, loaded=True)
    async with world.link() as link:
        await link.post("/bench", json={"service": "ollama", "model": MODEL})
        report = (await world.finished(link))["current"]["report"]
    assert world.generates
    assert all(g["stream"] and g["options"]["num_ctx"] == 8192 for g in world.generates)
    assert (report["was_loaded"], report["load_s"], report["num_ctx"]) == (True, None, 8192)


async def test_a_benchmark_that_stays_queued_sends_the_service_no_work(monkeypatch) -> None:
    world = World(monkeypatch, enforce=True, admissible=100)
    monkeypatch.setattr(bench, "QUEUE_TIMEOUT_S", -1.0)
    async with world.link() as link:
        await link.post("/bench", json={"service": "ollama", "model": MODEL})
        current = (await world.finished(link))["current"]
    assert current["state"] == "failed" and "still queued" in current["error"]
    assert world.generates == []
    (rec,) = [r for r in world.broker.leases.leases.values() if r.tenant == bench.TENANT]
    assert (rec.state, rec.outcome) == ("released", "cancelled")


@pytest.mark.parametrize(
    ("request_body", "why"),
    [
        ({"service": "comfyui", "model": MODEL}, "Ollama text models only"),
        ({"service": "ollama", "model": "llama3:70b"}, "downloads nothing"),
    ],
    ids=["not-ollama", "not-pulled"],
)
async def test_what_cannot_be_benchmarked_fails_before_any_lease_or_service_call(
    monkeypatch, request_body, why
) -> None:
    world = World(monkeypatch)
    async with world.link() as link:
        await link.post("/bench", json=request_body)
        current = (await world.finished(link))["current"]
    assert current["state"] == "failed" and why in current["error"]
    assert world.generates == [] and not world.broker.leases.leases


async def test_asked_to_yield_it_stops_at_the_next_run_and_releases(monkeypatch) -> None:
    """Against a broker that grants and at once asks for the GPU back: one run, which was already in flight."""
    monkeypatch.setattr(bench, "SETTLE_S", 0.0)
    seen: list[tuple[str, dict]] = []
    generated: list[str] = []
    state = node(loaded=True).model_dump(mode="json")

    def broker(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST":
            seen.append((path, json.loads(request.content)))
        if path == "/services":
            return httpx.Response(200, json=CONFIG["services"])
        if path == "/nodes/rtx4060":
            return httpx.Response(200, json=state)
        if path == "/leases/L1/heartbeat":
            return httpx.Response(200, json={"state": "granted", "yield_requested": True, "ttl_s": 60})
        return httpx.Response(
            200,
            json={
                "lease_id": "L1",
                "state": "granted",
                "node": "rtx4060",
                "base_url": "http://rtx4060:11434",
                "ttl_s": 60,
            },
        )

    async def ollama(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/api/generate":
            return httpx.Response(200, json={"models": [], "version": "0.9.1"})
        generated.append(request.url.path)
        await asyncio.sleep(0.02)  # the heartbeat's answer arrives while this run is in flight
        done = {"response": "A", "done": True, "eval_count": 100, "eval_duration": 1_000_000_000}
        return httpx.Response(200, content=json.dumps(done) + "\n")

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(broker), base_url="http://vramstoker") as link,
        httpx.AsyncClient(transport=httpx.MockTransport(ollama)) as service,
    ):
        report = await run_bench(link, service, BenchRequest(service="ollama", model=MODEL))
    assert len(generated) == 1 < bench.MIN_RUNS and "make way" in report.notes[0]
    assert seen[-1][0] == "/leases/L1/release" and seen[-1][1]["outcome"] == "ok"


async def test_a_grant_on_another_service_gets_no_work_and_no_token() -> None:
    """A target can match a second service on the node. The benchmark's service token must not follow the grant there."""
    released: list[dict] = []
    state = node(loaded=True).model_dump(mode="json")

    def broker(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/services":
            return httpx.Response(200, json=CONFIG["services"])
        if path == "/nodes/rtx4060":
            return httpx.Response(200, json=state)
        if path.endswith("/release"):
            released.append(json.loads(request.content))
        other = "http://rtx4060:11435"
        return httpx.Response(200, json={"lease_id": "L1", "state": "granted", "node": "rtx4060", "base_url": other})

    def ollama(request: httpx.Request) -> httpx.Response:
        assert request.url.port == 11434 and request.url.path != "/api/generate"
        return httpx.Response(200, json={"models": [], "version": "0.9.1"})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(broker), base_url="http://vramstoker") as link,
        httpx.AsyncClient(transport=httpx.MockTransport(ollama)) as service,
    ):
        with pytest.raises(bench.BenchError, match="another service"):
            await run_bench(
                link,
                service,
                BenchRequest(service="ollama", model=MODEL),
                service_headers={"Authorization": "Bearer s"},
            )
    assert [r["outcome"] for r in released] == ["cancelled"]


def test_starting_a_benchmark_needs_the_caller_token_and_a_broker_that_acts(monkeypatch) -> None:
    world = World(monkeypatch)
    body = {"service": "ollama", "model": MODEL}
    with TestClient(world.app) as client:
        assert client.post("/bench", json=body).status_code == 401
        assert client.post("/bench", json=body, headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.post("/bench", json={"service": "nope", "model": MODEL}, headers=AUTH).status_code == 404
        monkeypatch.setenv("VRAMSTOKER_REPORT_ONLY", "1")
        assert client.post("/bench", json=body, headers=AUTH).status_code == 403
        monkeypatch.delenv("VRAMSTOKER_REPORT_ONLY")
        monkeypatch.delenv(TOKEN)
        assert client.post("/bench", json=body, headers=AUTH).status_code == 403
        # Reading what can be benchmarked changes nothing and needs no token.
        assert client.get("/bench").json()["targets"] == [
            {"service": "ollama", "node": "rtx4060", "model": MODEL, "loaded": False}
        ]
    assert world.generates == [] and not world.broker.leases.leases


async def test_one_benchmark_at_a_time(monkeypatch) -> None:
    world = World(monkeypatch, enforce=True, admissible=100)  # the first stays queued
    async with world.link() as link:
        assert (await link.post("/bench", json={"service": "ollama", "model": MODEL})).status_code == 202
        again = await link.post("/bench", json={"service": "ollama", "model": MODEL})
        assert again.status_code == 409 and "already running" in again.json()["detail"]
        await asyncio.sleep(0.1)  # long enough to be in the queue
        async with world.app.router.lifespan_context(world.app):
            pass  # shutting down stops the run
        current = (await link.get("/bench")).json()["current"]
    assert current["state"] == "failed" and "shut down" in current["error"]
    (rec,) = [r for r in world.broker.leases.leases.values() if r.tenant == bench.TENANT]
    assert (rec.state, rec.outcome) == ("released", "cancelled")  # not left in the queue


def test_targets_are_the_pulled_models_of_ollamas_that_are_up() -> None:
    state = node(loaded=True, available=(MODEL, "gemma3:4b"))
    down = state.model_copy(
        update={"name": "gtx1070", "services": [state.services[0].model_copy(update={"up": False})]}
    )
    services = [*CONFIG["services"], {"id": "ollama", "node": "gtx1070", "adapter": "ollama"}]
    found = targets([state, down], services)
    assert [(t.node, t.model, t.loaded) for t in found] == [("rtx4060", MODEL, True), ("rtx4060", "gemma3:4b", False)]


def test_the_command_lists_targets_and_says_why_a_run_failed(monkeypatch) -> None:
    world = World(monkeypatch)
    real = httpx.AsyncClient

    def client(**kw) -> httpx.AsyncClient:
        # The broker link goes to the app in this process; the service client to the fake Ollama.
        transport = httpx.ASGITransport(app=world.app) if "base_url" in kw else httpx.MockTransport(world.ollama)
        return real(transport=transport, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
    monkeypatch.setenv("ARGUS_GPU_BROKER_URL", "http://127.0.0.1:8120")
    runner = CliRunner()
    listed = runner.invoke(cli, ["bench"])
    assert listed.exit_code == 0 and f"ollama {MODEL}  (rtx4060)" in listed.output
    ran = runner.invoke(cli, ["bench", "ollama", MODEL])
    assert ran.exit_code == 0, ran.output
    assert "64.0 tokens/s" in ran.output and "110 W" in ran.output
    as_json = runner.invoke(cli, ["bench", "ollama", MODEL, "--json"])
    # The broker is in this process here, so its log lines share the output.
    assert json.loads(as_json.stdout[as_json.stdout.index("{\n") :])["workload"] == bench.WORKLOAD
    failed = runner.invoke(cli, ["bench", "comfyui", MODEL])
    assert failed.exit_code == 1 and "Ollama text models only" in failed.output


@pytest.mark.parametrize("state", ["queued", "granted"])
async def test_stopped_while_asking_for_the_lease_it_gives_the_lease_up(state: str) -> None:
    asked, answer = asyncio.Event(), asyncio.Event()
    released: list[str] = []

    async def broker(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/leases":
            asked.set()
            await answer.wait()  # the broker has made the lease, and its reply is still on the way
            return httpx.Response(200, json={"lease_id": "l-1", "state": state})
        released.append(request.url.path)
        return httpx.Response(200, json={})

    req = bench.LeaseRequest(tenant="bench", vram_mb=1, request_id="r-1")
    async with httpx.AsyncClient(transport=httpx.MockTransport(broker), base_url="http://broker") as link:
        task = asyncio.create_task(bench._lease(link, req, lambda _: None))
        await asked.wait()
        task.cancel()
        answer.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert released == ["/leases/l-1/release"]


async def test_bench_host_start_rejects_second_concurrent_run() -> None:
    host = bench.BenchHost()
    gate = asyncio.Event()

    async def slow(_stage) -> bench.BenchReport:
        await gate.wait()
        raise bench.BenchError("stopped")

    first = host.start(BenchRequest(service="ollama", model=MODEL), slow)
    try:
        with pytest.raises(bench.BenchError, match="already running"):
            host.start(BenchRequest(service="ollama", model=MODEL), slow)
        assert host.current is first
    finally:
        await host.aclose()


async def test_bench_refuses_to_send_service_token_when_lease_has_no_base_url() -> None:
    released: list[str] = []
    service_calls: list[httpx.Request] = []

    def broker_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/services":
            return httpx.Response(
                200,
                json=[{"id": "ollama", "node": "rtx4060", "adapter": "ollama", "base_url": "http://rtx4060:11434"}],
            )
        if request.url.path == "/nodes/rtx4060":
            return httpx.Response(200, json=node(loaded=True).model_dump(mode="json"))
        if request.url.path == "/leases":
            return httpx.Response(
                200,
                json={
                    "lease_id": "L-empty-url",
                    "state": "granted",
                    "node": "rtx4060",
                    "base_url": None,
                    "ttl_s": 60,
                },
            )
        if request.url.path == "/leases/L-empty-url/release":
            released.append(request.url.path)
            return httpx.Response(200, json={"state": "released"})
        raise AssertionError(f"unexpected broker call: {request.method} {request.url.path}")

    def service_handler(request: httpx.Request) -> httpx.Response:
        service_calls.append(request)
        return httpx.Response(200, json={})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(broker_handler), base_url="http://broker") as broker_client,
        httpx.AsyncClient(transport=httpx.MockTransport(service_handler)) as svc_client,
    ):
        with pytest.raises(bench.BenchError, match="another service"):
            await run_bench(
                broker_client,
                svc_client,
                BenchRequest(service="ollama", model=MODEL),
                service_headers={"Authorization": "Bearer secret-svc-token"},
            )
    assert [r.url.path for r in service_calls] == ["/api/tags", "/api/version"]
    assert released == ["/leases/L-empty-url/release"]


async def test_heartbeats_stop_after_yield_or_lease_loss() -> None:
    calls = 0

    def broker_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"state": "granted", "yield_requested": True})

    stop = bench._Stop()
    async with httpx.AsyncClient(transport=httpx.MockTransport(broker_handler), base_url="http://broker") as client:
        await asyncio.wait_for(bench._heartbeats(client, "L1", 0.03, stop), timeout=1.0)
    assert stop.reason == "the broker asked the benchmark to make way" and calls == 1


@pytest.mark.parametrize(
    ("last", "reason"),
    [
        ((200, {"state": "granted", "yield_requested": True}), "asked the benchmark to make way"),
        ((200, {"state": "expired"}), r"the lease ended \(expired\)"),
        ((404, {"detail": "unknown lease"}), r"the lease ended \(HTTP 404\)"),
        (None, "stopped answering"),
    ],
)
async def test_one_failed_heartbeat_is_sent_again_and_the_reason_to_stop_is_the_real_one(last, reason) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503)
        if last is None:  # never again: the lease runs out unrenewed
            raise httpx.ConnectError("refused", request=request)
        if calls == 2:
            return httpx.Response(200, json={"state": "granted"})
        return httpx.Response(last[0], json=last[1])

    stop = bench._Stop()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://broker") as client:
        await asyncio.wait_for(bench._heartbeats(client, "L1", 0.3, stop), timeout=5.0)
    assert calls >= 3
    assert re.search(reason, stop.reason)
