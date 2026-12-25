from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from argus_cortex.service import ServiceHealth
from fastapi.testclient import TestClient
from pydantic import ValidationError

import vramstoker
from vramstoker.broker.adapters.http import parse_health
from vramstoker.broker.config import BrokerConfig, load_config
from vramstoker.broker.policy import Policy
from vramstoker.broker.state import Broker
from vramstoker.models import GpuInfo, GpuProcess, NodeSnapshot
from vramstoker.server.app import create_app

T0 = datetime(2026, 11, 15, tzinfo=UTC)
GIB = 1024**3

CONFIG = {
    "nodes": {
        "rtx3090": {"agent_url": "http://rtx3090:9110/", "reserve_mb": 3500},
        "rtx4060": {"agent_url": "http://rtx4060:9110"},
    },
    "services": [
        {
            "id": "comfyui",
            "node": "rtx3090",
            "adapter": "comfyui",
            "base_url": "http://rtx3090:8188",
            "container": "imagegen_comfyui",
        },
        {
            "id": "lens",
            "node": "rtx3090",
            "adapter": "argus-http",
            "base_url": "http://rtx3090:8101",
            "container": "lens",
        },
        {
            "id": "ollama",
            "node": "rtx4060",
            "adapter": "ollama",
            "base_url": "http://rtx4060:11434",
            "container": "ollama",
        },
    ],
}


def proc(pid: int, vram: int, container: str | None, idle: float = 0.0) -> GpuProcess:
    return GpuProcess(pid=pid, gpu=0, vram_mb=vram, container=container, service=container, first_seen=T0, idle_s=idle)


def snapshot(node: str, total: int, free: int, procs: list[GpuProcess]) -> dict:
    return NodeSnapshot(
        node=node,
        taken_at=T0,
        agent_version="test",
        gpus=[GpuInfo(index=0, name="gpu", uuid="GPU-x", total_mb=total, free_mb=free, used_mb=total - free)],
        processes=procs,
    ).model_dump(mode="json")


def network(*, rtx4060_agent_up: bool = True, comfy_queue: int = 0, tags: bool = True):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "http://rtx3090:9110/snapshot":
            return httpx.Response(
                200,
                json=snapshot(
                    "rtx3090",
                    24576,
                    13000,
                    [
                        proc(1, 7352, "imagegen_comfyui", 400),
                        proc(2, 2254, "lens", 30),
                        proc(3, 500, "a2f", 5),
                        proc(4, 470, None),
                    ],
                ),
            )
        if url == "http://rtx4060:9110/snapshot":
            if not rtx4060_agent_up:
                raise httpx.ConnectError("refused")
            return httpx.Response(200, json=snapshot("rtx4060", 8188, 900, [proc(10, 6400, "ollama", 12)]))
        if url == "http://rtx3090:8188/system_stats":
            return httpx.Response(
                200, json={"system": {"comfyui_version": "0.19.3"}, "devices": [{"vram_total": 24 * GIB}]}
            )
        if url == "http://rtx3090:8188/queue":
            return httpx.Response(200, json={"queue_running": [["x"]] * comfy_queue, "queue_pending": []})
        if url == "http://rtx3090:8101/health":
            return httpx.Response(200, json={"status": "ok", "vram_status": {"loaded": True}})
        if url == "http://rtx4060:11434/api/tags" and tags:
            return httpx.Response(200, json={"models": [{"name": "qwen3:8b"}, {"model": "nomic-embed-text:latest"}]})
        if url == "http://rtx4060:11434/api/ps":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "hf.co/inclusionAI/SingGuard-4b-GGUF:Q4_K_M",
                            "size": 6 * GIB,
                            "size_vram": 6 * GIB,
                            "expires_at": "2026-11-15T19:00:00.123456789Z",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_poll_composes_residents_and_ledger() -> None:
    broker = Broker(BrokerConfig.model_validate(CONFIG), client=network())
    await broker.poll_once()
    m = broker.nodes["rtx3090"]
    assert m.reachable
    by_id = {r.id: r for r in m.residents}
    assert set(by_id) == {"rtx3090/comfyui", "rtx3090/lens", "rtx3090/a2f", "rtx3090/pid-4"}
    assert by_id["rtx3090/comfyui"].vram_mb == 7352 and by_id["rtx3090/comfyui"].idle_s == 400
    assert by_id["rtx3090/lens"].detail["vram_status"] == {"loaded": True}
    assert by_id["rtx3090/a2f"].source == "process"  # observed: no service configured for it

    ledger = m.ledger
    assert ledger is not None
    assert ledger.resident_mb == 7352 + 2254 + 500 + 470
    assert ledger.unattributed_mb == (24576 - 13000) - ledger.resident_mb
    # managed (comfyui + lens) + reserve + headroom, capped by NVML free - headroom
    assert ledger.admissible_mb == min(13000 - 512, 24576 - 3500 - 512 - (7352 + 2254))

    d = broker.nodes["rtx4060"]
    (guard,) = d.residents
    assert guard.model == "hf.co/inclusionAI/SingGuard-4b-GGUF:Q4_K_M"
    assert guard.vram_mb == 6144 and guard.idle_s == 12
    assert guard.expires_at == datetime(2026, 11, 15, 19, 0, 0, 123456, tzinfo=UTC)
    # NVML free binds here; the inventory term counts the runner process (6400), larger than the model's share (6144).
    assert d.ledger is not None and d.ledger.admissible_mb == min(900 - 512, 8188 - 512 - 6400)


async def test_a_slow_poll_does_not_overwrite_a_newer_refresh() -> None:
    """A poll_once round still waiting on its snapshot must not write its older reading over what a refresh() after
    an eviction has already applied: lens would come back and admission would plan with the old free VRAM."""
    plain = network()
    release = asyncio.Event()
    started = asyncio.Event()
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if str(request.url) == "http://rtx3090:9110/snapshot":
            calls += 1
            if calls == 1:  # the background round: held until the refresh has landed, then answers as before
                started.set()
                await release.wait()
                procs = [proc(1, 7352, "imagegen_comfyui", 400), proc(2, 2254, "lens", 30)]
                return httpx.Response(200, json=snapshot("rtx3090", 24576, 13000, procs))
            procs = [proc(1, 7352, "imagegen_comfyui", 400)]  # the refresh: lens evicted
            return httpx.Response(200, json=snapshot("rtx3090", 24576, 15254, procs))
        return await plain._transport.handle_async_request(request)

    broker = Broker(
        BrokerConfig.model_validate(CONFIG), client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    slow = asyncio.create_task(broker.poll_once())
    await started.wait()
    fresh = await broker.refresh("rtx3090")
    assert [r.service for r in fresh.residents if r.vram_mb] == ["comfyui"]
    release.set()
    await slow
    m = broker.nodes["rtx3090"]
    assert [r.service for r in m.residents if r.vram_mb] == ["comfyui"], "the stale poll brought lens back"
    assert m.gpu is not None and m.gpu.free_mb == 15254
    assert broker.nodes["rtx4060"].reachable  # the other node in that round still applied


async def test_busy_comfyui_is_never_idle() -> None:
    broker = Broker(BrokerConfig.model_validate(CONFIG), client=network(comfy_queue=1))
    await broker.poll_once()
    comfy = next(r for r in broker.nodes["rtx3090"].residents if r.service == "comfyui")
    assert comfy.busy and comfy.idle_s is None


async def test_ollama_reports_its_pulled_models() -> None:
    broker = Broker(BrokerConfig.model_validate(CONFIG), client=network())
    await broker.poll_once()
    (svc,) = [s for s in broker.nodes["rtx4060"].services if s.adapter == "ollama"]
    assert (svc.up, svc.available) == (True, ["nomic-embed-text:latest", "qwen3:8b"])

    broker = Broker(BrokerConfig.model_validate(CONFIG), client=network(tags=False))
    await broker.poll_once()
    (svc,) = [s for s in broker.nodes["rtx4060"].services if s.adapter == "ollama"]
    assert (svc.up, svc.available) == (True, None)  # /api/tags failing is "unknown", not "has nothing"


async def test_unreachable_agent_keeps_ollama_residents() -> None:
    broker = Broker(BrokerConfig.model_validate(CONFIG), client=network(rtx4060_agent_up=False))
    await broker.poll_once()
    d = broker.nodes["rtx4060"]
    assert not d.reachable and "ConnectError" in (d.error or "")
    assert d.ledger is None
    assert [r.model for r in d.residents] == ["hf.co/inclusionAI/SingGuard-4b-GGUF:Q4_K_M"]


async def test_a_full_subscriber_keeps_the_newest_event() -> None:
    broker = Broker(BrokerConfig.model_validate(CONFIG), client=network())
    async with broker.subscribe() as queue:
        node = broker.nodes["rtx3090"]
        for _ in range(queue.maxsize):
            broker._publish(("node", node))
        assert queue.full()
        newest = broker.nodes["rtx4060"]
        broker._publish(("node", newest))
        last = None
        while not queue.empty():
            last = queue.get_nowait()
        assert last == ("node", newest)


async def test_events_published_only_on_change() -> None:
    broker = Broker(BrokerConfig.model_validate(CONFIG), client=network())
    async with broker.subscribe() as queue:
        await broker.poll_once()
        assert queue.qsize() == 2
        await broker.poll_once()  # nothing changed but timestamps
        assert queue.qsize() == 2


async def test_a_change_in_power_draw_alone_is_not_an_event() -> None:
    """It moves on every poll, as util_pct does, so it would send every node to every subscriber each time."""
    watts = iter([18.0, 18.4, 17.9])

    def agent(request: httpx.Request) -> httpx.Response:
        body = snapshot("rtx3090", 24576, 13000, [])
        body["gpus"][0]["power_w"] = next(watts)
        return httpx.Response(200, json=body)

    config = BrokerConfig.model_validate({"nodes": {"rtx3090": {"agent_url": "http://rtx3090:9110"}}})
    broker = Broker(config, client=httpx.AsyncClient(transport=httpx.MockTransport(agent)))
    async with broker.subscribe() as queue:
        for _ in range(3):
            await broker.poll_once()
        assert queue.qsize() == 1
        assert broker.nodes["rtx3090"].gpu.power_w == 17.9  # and /nodes still has the latest


def test_http_api() -> None:
    broker = Broker(BrokerConfig.model_validate(CONFIG), client=network())
    with TestClient(create_app(broker=broker, poll=False)) as client:
        client.portal.call(broker.poll_once)
        health = client.get("/health").json()
        assert health["agents"] == {"rtx3090": True, "rtx4060": True} and health["mode"] == "observe-only"
        # Every field /health had before argus-cortex's ServiceHealth, with the same meaning.
        assert health["status"] == "ok" and health["version"] == vramstoker.__version__
        assert {"polls", "leases", "pins_missing", "crowded_out", "registered"} <= set(health)
        assert health["report_only"] is False
        assert health["leases"] == {"active": 0, "tenants": 0}
        assert set(health["registered"]) == {"tenants", "services", "nodes"}
        # And it is the suite's contract: who it is, the wire versions it speaks, its dependency checks.
        contract = ServiceHealth.model_validate(health)
        assert contract.service == "argus-iris" and contract.checks["agents"].ok
        assert set(contract.wire) == {
            "lease_version",
            "tenant_version",
            "resident_version",
            "directory_version",
            "read_surface_version",
        }
        assert client.get("/health", params={"checks": "0"}).json()["checks"] == {}
        # An unreachable agent is degraded on the very next read (the check is not cached), and still a 200.
        broker.nodes["rtx4060"].reachable = False
        r = client.get("/health")
        assert r.status_code == 200 and r.json()["status"] == "degraded" and r.json()["agents"]["rtx4060"] is False
        assert r.json()["checks"]["agents"]["detail"] == "1 of 2 unreachable"
        broker.nodes["rtx4060"].reachable = True
        assert client.get("/health").json()["status"] == "ok"
        assert {n["name"] for n in client.get("/nodes").json()} == {"rtx3090", "rtx4060"}
        assert client.get("/nodes/gtx1070").status_code == 404
        assert [r["node"] for r in client.get("/residents", params={"node": "rtx4060"}).json()] == ["rtx4060"]
        metrics = client.get("/metrics").text
        assert 'vramstoker_agent_up{node="rtx3090"} 1.0' in metrics
        assert 'vramstoker_resident_vram_mb{model="",node="rtx3090",resident="rtx3090/comfyui"' in metrics
        # The write guard is installed: a cross-site write is refused before any route.
        r = client.post("/leases", headers={"Origin": "https://evil.example"})
        assert r.status_code == 403


def test_config_validation(tmp_path: Path) -> None:
    bad = {**CONFIG, "services": [*CONFIG["services"], {**CONFIG["services"][0], "node": "gtx1070", "id": "x"}]}
    with pytest.raises(ValidationError, match="unknown nodes"):
        BrokerConfig.model_validate(bad)
    dupe = {**CONFIG, "services": [CONFIG["services"][0], CONFIG["services"][0]]}
    with pytest.raises(ValidationError, match="duplicate service ids"):
        BrokerConfig.model_validate(dupe)

    path = tmp_path / "vramstoker.yaml"
    path.write_text("nodes:\n  gtx1070: { agent_url: 'http://gtx1070:9110/' }\n")
    cfg = load_config(path)
    assert cfg.nodes["gtx1070"].agent_url == "http://gtx1070:9110"
    assert cfg.nodes["gtx1070"].headroom_mb == 512


def test_report_only_forces_observe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "vramstoker.yaml"
    path.write_text("admission: enforce\nnodes:\n  gtx1070: { agent_url: 'http://gtx1070:9110' }\n")
    monkeypatch.delenv("VRAMSTOKER_REPORT_ONLY", raising=False)
    assert load_config(path).admission == "enforce"
    monkeypatch.setenv("VRAMSTOKER_REPORT_ONLY", "1")
    assert load_config(path).admission == "observe"
    monkeypatch.setenv("VRAMSTOKER_REPORT_ONLY", "0")
    assert load_config(path).admission == "enforce"


def test_example_config_loads() -> None:
    load_config(Path(__file__).parent.parent / "deploy" / "vramstoker.example.yaml")


def test_standalone_example_matches_its_compose_file() -> None:
    """The README quickstart's three files (deploy/standalone) agree: the node is the agent's, at the agent's port,
    and nothing is enforced."""
    import yaml  # noqa: PLC0415

    from vramstoker.broker.policy import load_policy  # noqa: PLC0415

    root = Path(__file__).parent.parent / "deploy" / "standalone"
    cfg = load_config(root / "vramstoker.yaml")
    agent = yaml.safe_load((root / "compose.yaml").read_text())["services"]["agent"]["environment"]
    assert cfg.admission == "observe"
    assert list(cfg.nodes) == [agent["VRAMSTOKER_AGENT_NODE"]]
    assert cfg.nodes[agent["VRAMSTOKER_AGENT_NODE"]].agent_url == "http://127.0.0.1:9110"
    assert agent["VRAMSTOKER_AGENT_PORT"] == "${VRAMSTOKER_AGENT_PORT:-9110}"
    policy = load_policy(root / "policy.yaml")
    assert policy.residents and not any(r.enforce for r in policy.residents)


def test_parse_health_reads_the_resident_contract() -> None:
    # ResidentHealth (argus-cortex 0.7): imagegen image-gen-diffusers, agent-composer's sidecars, extras kept
    r = parse_health(
        {"status": "ok", "model_state": "gpu", "busy": False, "idle_s": 3.5, "gpu": {"total_mb": 24576, "loaded": True}}
    )
    assert (r.busy, r.idle_s, r.detail) == (False, 3.5, {"model_state": "gpu", "status": "ok"})
    r = parse_health({"model_state": "gpu", "busy": True, "idle_s": None})
    assert (r.busy, r.idle_s) == (True, None) and "off_contract" not in r.detail


def test_parse_health_reads_shapes_off_the_contract() -> None:
    # imagegen Miso (smk762/imagegen#26): busy is an object while working, null when idle. Busy must not read as idle.
    miso = {"status": "ok", "model_state": "gpu", "idle_s": None, "gpu": {"allocated_mb": 8.1, "reserved_mb": 2004.0}}
    r = parse_health({**miso, "busy": {"request_id": "r1", "endpoint": "stream", "busy_s": 3.2}})
    assert (r.busy, r.idle_s, r.detail["model_state"]) == (True, None, "gpu")
    assert "busy" in r.detail["off_contract"]
    r = parse_health({**miso, "busy": None, "idle_s": 40})
    assert (r.busy, r.idle_s) == (False, 40.0)
    # argus-lens: the state in a gpu block
    r = parse_health(
        {"status": "ok", "gpu": {"loaded": True, "model_state": "cpu", "idle_s": 120, "free_vram_mb": None}}
    )
    assert (r.busy, r.idle_s) == (False, 120.0)
    assert {k: r.detail[k] for k in ("loaded", "model_state", "status")} == {
        "loaded": True,
        "model_state": "cpu",
        "status": "ok",
    }
    assert parse_health({"gpu": {"loaded": False, "idle_s": None}}).idle_s is None
    r = parse_health("plain text")
    assert r.up and r.detail["off_contract"]


async def test_off_contract_is_logged_once_per_change(monkeypatch) -> None:
    from vramstoker.broker.adapters import http as http_adapter
    from vramstoker.broker.config import ServiceConfig

    bodies = iter([{"busy": None}, {"busy": None}, {"model_state": "unloaded", "busy": False}])
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=next(bodies))))
    logged: list[str] = []
    monkeypatch.setattr(http_adapter.log, "warning", lambda event, **kw: logged.append(event))
    monkeypatch.setattr(http_adapter.log, "info", lambda event, **kw: logged.append(event))
    adapter = http_adapter.ArgusHttpAdapter(
        ServiceConfig(id="miso", node="rtx3090", adapter="argus-http", base_url="http://rtx3090:8034")
    )
    for _ in range(3):
        await adapter.read(client)
    assert logged == ["resident_off_contract", "resident_on_contract"]


async def test_service_idle_and_token(monkeypatch) -> None:
    monkeypatch.setenv("RAG_CHAT_TOKEN", "k3y")
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(200, json=snapshot("rtx4060", 8188, 4000, [proc(7, 1300, "xtts", idle=2)]))
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"gpu": {"loaded": True, "model_state": "gpu", "idle_s": 900}})

    cfg = BrokerConfig.model_validate(
        {
            "nodes": {"rtx4060": {"agent_url": "http://rtx4060:9110"}},
            "services": [
                {
                    "id": "xtts",
                    "node": "rtx4060",
                    "adapter": "argus-http",
                    "base_url": "http://rtx4060:9150/api/runtime/residents/xtts",
                    "container": "xtts",
                    "token_env": "RAG_CHAT_TOKEN",
                }
            ],
        }
    )
    broker = Broker(cfg, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    await broker.poll_once()
    (xtts,) = broker.nodes["rtx4060"].residents
    assert seen == ["Bearer k3y"]
    # The service's own idle time (900 s since its last request) beats the agent's (VRAM moved 2 s ago).
    assert xtts.idle_s == 900 and xtts.vram_mb == 1300


def test_config_rejects_unknown_keys() -> None:
    svc = {**CONFIG["services"][0], "evict_paht": "/admin/unload"}
    with pytest.raises(ValidationError, match="evict_paht"):
        BrokerConfig.model_validate({**CONFIG, "services": [svc]})


@pytest.mark.parametrize("path", ["admin/unload", "http://x/admin/unload", "/admin/un load"])
def test_route_paths_must_be_absolute(path: str) -> None:
    svc = {**CONFIG["services"][1], "unload_path": path}
    with pytest.raises(ValidationError):
        BrokerConfig.model_validate({**CONFIG, "services": [svc]})


def test_a_node_carries_what_its_agent_cannot_read(monkeypatch) -> None:
    from vramstoker.broker.config import NodeConfig  # noqa: PLC0415
    from vramstoker.broker.state import compose_node  # noqa: PLC0415

    snap = NodeSnapshot(
        node="gpu0",
        taken_at=datetime.now(UTC),
        agent_version="x",
        gpus=[],
        processes=[],
        nvml_error="NVMLError_LibraryNotFound: NVML Shared Library Not Found",
        docker_error="docker unreachable: [Errno 2] No such file or directory",
    )
    state = compose_node("gpu0", NodeConfig(agent_url="http://a:9110"), [], snap)
    assert state.reachable and state.nvml_error.startswith("NVMLError_LibraryNotFound")
    assert state.docker_error.startswith("docker unreachable") and state.error == state.nvml_error
    gone = compose_node("gpu0", NodeConfig(agent_url="http://a:9110"), [], None, agent_error="ConnectError: refused")
    assert (gone.error, gone.nvml_error, gone.docker_error) == ("ConnectError: refused", None, None)


@pytest.mark.parametrize("adapter", ["comfyui", "ollama", "argus-http", "external", "llama-cpp", "vllm", "sglang"])
@pytest.mark.parametrize("url", ["http://rtx3090:81x", "http://rtx3090:99999999"])
async def test_a_service_with_a_bad_port_does_not_stop_the_round(adapter: str, url: str) -> None:
    bad = {"id": "bad", "node": "rtx3090", "adapter": adapter, "base_url": url}
    config = BrokerConfig.model_validate({**CONFIG, "services": [*CONFIG["services"], bad]})
    # A real transport refuses a port out of range only when it connects; MockTransport never does, so raise for it.
    inner = network()._transport  # noqa: SLF001

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.port == 99999999:
            raise OverflowError("port must be 0-65535")
        return inner.handler(request)

    broker = Broker(config, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    await broker.poll_once()
    assert broker.polls == 1
    assert all(n.reachable for n in broker.nodes.values())
    assert broker.nodes["rtx4060"].ledger is not None
    services = {s.id: s for s in broker.nodes["rtx3090"].services}
    assert not services["bad"].up and services["comfyui"].up


@pytest.mark.parametrize(
    "health",
    [
        httpx.Response(200, json={"resident_version": "2.0", "model_state": "gpu", "busy": False}),
        httpx.Response(200, text="[" * 200_000),
        httpx.Response(200, json={"model_state": ["gpu"], "busy": False}),
        httpx.Response(200, json={"model_state": {"a": 1}}),
        httpx.Response(200, text='{"idle_s": 1' + "0" * 400 + "}"),
    ],
    ids=["newer-contract", "deep-json", "list-state", "object-state", "huge-idle"],
)
async def test_a_strange_health_body_does_not_stop_the_round(health: httpx.Response) -> None:
    inner = network()._transport  # noqa: SLF001
    rule = {"residents": [{"match": {"resident": "rtx3090/lens"}, "idle_kill": "1s"}]}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "http://rtx3090:8101/health":
            return httpx.Response(health.status_code, content=health.content)
        return inner.handler(request)

    broker = Broker(
        BrokerConfig.model_validate(CONFIG),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        policy=Policy.model_validate(rule),
    )
    await broker.poll_once()
    assert broker.polls == 1
    assert all(n.reachable for n in broker.nodes.values())


async def test_a_token_no_header_can_carry_fails_its_service_only_and_is_logged_once(monkeypatch) -> None:
    monkeypatch.setenv("LENS_TOKEN", "abc\u201dd")
    config = BrokerConfig.model_validate(CONFIG)
    next(s for s in config.services if s.id == "lens").token_env = "LENS_TOKEN"
    broker = Broker(config, client=network())
    logged: list[dict] = []
    monkeypatch.setattr(
        "vramstoker.broker.state.log.warning", lambda event, **kw: logged.append({"event": event, **kw})
    )
    await broker.poll_once()
    await broker.poll_once()
    assert broker.polls == 2 and all(n.reachable for n in broker.nodes.values())
    lens = next(s for s in broker.nodes["rtx3090"].services if s.id == "lens")
    assert not lens.up and "abc" not in (lens.error or "")
    assert [e["service"] for e in logged if e["event"] == "service_read_failed"] == ["lens"]


def test_a_newer_resident_contract_is_off_contract_not_down() -> None:
    reading = parse_health({"resident_version": "2.0", "model_state": "gpu", "busy": True})
    assert reading.up and reading.busy
    assert reading.detail["model_state"] == "gpu" and "2.0" in reading.detail["off_contract"]
