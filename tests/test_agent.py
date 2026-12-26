from __future__ import annotations

import dataclasses
import json
import threading
from pathlib import Path

import httpx
import pytest
import structlog
from argus_cortex.service import ServiceHealth
from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

import vramstoker
from vramstoker import agent_read
from vramstoker.agent.app import Agent, AgentSettings, create_app
from vramstoker.agent.docker import DockerClient, DockerError
from vramstoker.agent.nvml import RawProcess, Sample
from vramstoker.models import ContainerAction, GpuInfo

COMFY_ID = "a" * 64
COMFY_SCOPE = f"/system.slice/docker-{COMFY_ID}.scope"
TOKEN = "s3cret"


class FakeDocker:
    """Docker Engine API over httpx.MockTransport; records calls."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.listing = [
            {
                "Id": COMFY_ID,
                "Names": ["/imagegen_comfyui"],
                "State": "running",
                "Labels": {
                    "com.docker.compose.service": "comfyui",
                    "com.docker.compose.project": "imagegen",
                    "argus.peer": "comfyui",
                    "traefik.http.routers.x.middlewares": "basic-auth secret",
                },
                "Ports": [
                    {"PrivatePort": 8188, "PublicPort": 8188, "Type": "tcp", "IP": "0.0.0.0"},
                    {"PrivatePort": 8188, "PublicPort": 8188, "Type": "tcp", "IP": "::"},
                ],
                "HostConfig": {"NetworkMode": "imagegen_default"},
            },
            {
                "Id": "e" * 64,
                "Names": ["/echo"],
                "State": "exited",
                "Labels": {"vramstoker.manage": "true"},
                "Ports": [{"PrivatePort": 8141, "Type": "tcp"}],
                "HostConfig": {"NetworkMode": "host"},
            },
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(f"{request.method} {request.url.path}")
        path = request.url.path
        if request.method == "GET" and path in (f"/containers/{COMFY_ID}/json", "/containers/imagegen_comfyui/json"):
            return httpx.Response(
                200,
                json={
                    "Id": COMFY_ID,
                    "Name": "/imagegen_comfyui",
                    "Config": {"Labels": {"com.docker.compose.service": "comfyui"}},
                    "State": {"Running": True, "Pid": 100},
                },
            )
        if request.method == "GET" and path == "/containers/json":
            return httpx.Response(200, json=self.listing)
        if request.method == "GET" and path == "/containers/echo/json":
            return httpx.Response(
                200,
                json={
                    "Id": "e" * 64,
                    "Name": "/echo",
                    "Config": {"Labels": {"vramstoker.manage": "true"}},
                    "State": {"Running": True, "Pid": 300},
                },
            )
        if request.method == "POST" and path.startswith("/containers/echo/"):
            return httpx.Response(204)
        if request.method == "POST" and path == "/containers/imagegen_comfyui/start":
            return httpx.Response(304)
        if request.method == "POST" and path.startswith("/containers/imagegen_comfyui/"):
            return httpx.Response(204)
        return httpx.Response(404, json={"message": "no such container"})


@pytest.fixture
def host(tmp_path: Path) -> tuple[Path, Path]:
    proc, cgroup = tmp_path / "proc", tmp_path / "cgroup"
    for pid, line in ((100, f"0::{COMFY_SCOPE}"), (200, "0::/user.slice/user-1000.slice/session-1.scope")):
        (proc / str(pid)).mkdir(parents=True)
        (proc / str(pid) / "cgroup").write_text(line + "\n")
    (proc / "meminfo").write_text("MemTotal: 31722496 kB\nMemAvailable: 18841600 kB\n")
    (cgroup / COMFY_SCOPE.lstrip("/")).mkdir(parents=True)
    (cgroup / COMFY_SCOPE.lstrip("/") / "memory.stat").write_text(f"anon {6 * 1024**3}\n")
    return proc, cgroup


def make_agent(host: tuple[Path, Path], docker: FakeDocker, *, token: str | None = TOKEN) -> Agent:
    proc, cgroup = host
    settings = AgentSettings(
        node="rtx3090",
        token=token,
        containers=frozenset({"imagegen_comfyui"}),
        proc_root=proc,
        cgroup_root=cgroup,
    )
    sample = Sample(
        gpus=[
            GpuInfo(index=0, name="RTX 3090", uuid="GPU-x", total_mb=24576, free_mb=14000, used_mb=10576, util_pct=50)
        ],
        processes=[RawProcess(0, 100, 7352), RawProcess(0, 200, 300)],
        proc_util={0: {100: 60}},
    )
    return Agent(
        settings,
        sample=lambda: sample,
        docker=DockerClient(transport=httpx.MockTransport(docker.handler)),
        clock=lambda: 1000.0,
    )


async def test_poll_resolves_containers_and_memory(host) -> None:
    docker = FakeDocker()
    agent = make_agent(host, docker)
    snap = await agent.poll_once()
    comfy, desktop = sorted(snap.processes, key=lambda p: p.pid)
    assert (comfy.container, comfy.service, comfy.vram_mb, comfy.sm_util_pct) == (
        "imagegen_comfyui",
        "comfyui",
        7352,
        60,
    )
    assert desktop.container is None and desktop.container_id is None
    assert [(c.container, c.anon_mb) for c in snap.containers] == [("imagegen_comfyui", 6144)]
    assert snap.host is not None and snap.host.available_mb == 18400

    # A second poll does not inspect the container again (one lookup per new container ID).
    await agent.poll_once()
    assert docker.calls.count(f"GET /containers/{COMFY_ID}/json") == 1


async def test_a_failed_cgroup_read_is_retried_next_poll(host) -> None:
    proc, _ = host
    cgroup_file = proc / "100" / "cgroup"
    line = cgroup_file.read_text()
    cgroup_file.unlink()  # /proc not readable for that PID yet
    agent = make_agent(host, FakeDocker())
    snap = await agent.poll_once()
    assert next(p for p in snap.processes if p.pid == 100).container is None
    cgroup_file.write_text(line)
    snap = await agent.poll_once()
    assert next(p for p in snap.processes if p.pid == 100).container == "imagegen_comfyui"


async def test_nvml_failure_keeps_idle_tracking(host) -> None:
    agent = make_agent(host, FakeDocker())
    await agent.poll_once()
    agent._sample = lambda: Sample(error="NVMLError: GPU is lost")
    snap = await agent.poll_once()
    assert snap.nvml_error and snap.processes == []
    assert len(agent.tracker._records) == 2


async def test_a_reused_pid_is_mapped_from_its_current_cgroup(host) -> None:
    proc, _ = host
    docker = FakeDocker()
    agent = make_agent(host, docker)
    snap = await agent.poll_once()
    assert next(p for p in snap.processes if p.pid == 100).container == "imagegen_comfyui"
    (proc / "100" / "cgroup").write_text("0::/user.slice/user-1000.slice/session-1.scope\n")
    snap = await agent.poll_once()
    reused = next(p for p in snap.processes if p.pid == 100)
    assert reused.container is None and reused.container_id is None


async def test_nvml_failure_keeps_the_container_and_cgroup_caches(host) -> None:
    docker = FakeDocker()
    agent = make_agent(host, docker)
    await agent.poll_once()
    good = agent._sample
    agent._sample = lambda: Sample(error="NVMLError: GPU is lost")
    await agent.poll_once()
    assert agent._containers and agent._pid_cgroup
    agent._sample = good
    await agent.poll_once()
    assert docker.calls.count(f"GET /containers/{COMFY_ID}/json") == 1  # not inspected again after the hiccup


async def test_act_refuses_a_container_off_the_allowlist_whoever_calls_it(host) -> None:
    docker = FakeDocker()
    agent = make_agent(host, docker)
    with pytest.raises(PermissionError, match="allowlist"):  # ContainerNotAllowed
        await agent.act("postgres", ContainerAction.STOP)
    assert "POST /containers/postgres/stop" not in docker.calls
    assert (await agent.act("imagegen_comfyui", ContainerAction.RESTART)).ok


def test_snapshot_health_and_metrics(host) -> None:
    agent = make_agent(host, FakeDocker(), token=None)
    with TestClient(create_app(agent=agent, poll=False)) as client:
        assert client.get("/snapshot").status_code == 503
        early = client.get("/health")  # no sample yet: degraded as before, and a 200 (never "starting")
        assert early.status_code == 200 and early.json()["status"] == "degraded"
        assert early.json()["checks"]["nvml"]["detail"] == "no sample yet"
        client.portal.call(agent.poll_once)
        body = client.get("/snapshot").json()
        assert body["node"] == "rtx3090" and len(body["processes"]) == 2
        health = client.get("/health").json()
        assert health["status"] == "ok"
        # Every field /health had before argus-cortex's ServiceHealth, with the same meaning.
        assert health["node"] == "rtx3090" and health["version"] == vramstoker.__version__
        assert (
            health["nvml_error"] is None
            and health["docker_error"] is None
            and isinstance(health["last_poll_age_s"], float)
        )
        assert health["actions_enabled"] is bool(agent.settings.token)
        contract = ServiceHealth.model_validate(health)
        assert contract.service == "argus-iris" and contract.checks["nvml"].ok
        metrics = client.get("/metrics").text
        assert 'vramstoker_agent_process_vram_mb{container="imagegen_comfyui"' in metrics
        assert 'vramstoker_agent_container_anon_mb{container="imagegen_comfyui",node="rtx3090"} 6144.0' in metrics
        agent._sample = lambda: Sample(error="NVMLError: GPU is lost")
        client.portal.call(agent.poll_once)
        lost = client.get("/health").json()
        assert lost["status"] == "degraded" and lost["nvml_error"] and not lost["checks"]["nvml"]["ok"]


def test_container_actions_are_token_and_allowlist_gated(host) -> None:
    docker = FakeDocker()
    with TestClient(create_app(agent=make_agent(host, docker), poll=False)) as client:
        auth = {"Authorization": f"Bearer {TOKEN}"}
        assert client.post("/containers/imagegen_comfyui/restart").status_code == 401
        assert (
            client.post("/containers/imagegen_comfyui/restart", headers={"Authorization": "Bearer no"}).status_code
            == 401
        )
        assert client.post("/containers/postgres/stop", headers=auth).status_code == 403
        assert client.post("/containers/imagegen_comfyui/explode", headers=auth).status_code == 422

        r = client.post("/containers/imagegen_comfyui/restart", headers=auth)
        assert r.status_code == 200 and r.json() == {
            "container": "imagegen_comfyui",
            "action": "restart",
            "ok": True,
            "detail": "done",
        }
        assert client.post("/containers/imagegen_comfyui/start", headers=auth).json()["detail"] == "unchanged"
    assert "POST /containers/postgres/stop" not in docker.calls


def test_actions_disabled_without_token(host) -> None:
    with TestClient(create_app(agent=make_agent(host, FakeDocker(), token=None), poll=False)) as client:
        r = client.post("/containers/imagegen_comfyui/start", headers={"Authorization": "Bearer anything"})
        assert r.status_code == 403
        assert "VRAMSTOKER_AGENT_TOKEN" in r.json()["detail"]


@pytest.mark.parametrize("ref", ["x/../../images/prune?", "x/../../containers/create?", "a#b", "../etc", "", "-x"])
async def test_docker_client_rejects_refs_outside_name_grammar(ref) -> None:
    docker = FakeDocker()
    client = DockerClient(transport=httpx.MockTransport(docker.handler))
    with pytest.raises(DockerError, match="not a container name"):
        await client.inspect(ref)
    with pytest.raises(DockerError, match="not a container name"):
        await client.act(ref, ContainerAction.STOP)
    assert docker.calls == []  # nothing reached the socket


async def test_docker_error_clears_once_docker_recovers(host) -> None:
    docker = FakeDocker()
    agent = make_agent(host, docker)
    # "sidecar" is allow-listed but not on the GPU, so every poll inspects it in the allowlist loop.
    agent.settings = dataclasses.replace(agent.settings, containers=frozenset({"imagegen_comfyui", "sidecar"}))
    await agent.poll_once()  # caches the GPU container's ID
    assert agent.docker_error is None

    down = True
    agent.docker = DockerClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(500) if down else docker.handler(r))
    )
    await agent.poll_once()
    assert agent.docker_error and "HTTP 500" in agent.docker_error
    assert agent.snapshot.docker_error == agent.docker_error  # the broker reads it from the snapshot

    down = False
    await agent.poll_once()
    assert agent.docker_error is None and agent.snapshot.docker_error is None


async def test_inventory_lists_every_container_with_ports_and_management(host) -> None:
    agent = make_agent(host, FakeDocker())
    snap = await agent.poll_once()
    inv = {e.name: e for e in snap.inventory}
    comfy, echo = inv["imagegen_comfyui"], inv["echo"]
    assert comfy.running and comfy.service == "comfyui" and comfy.project == "imagegen"
    assert [(p.private, p.public) for p in comfy.ports] == [(8188, 8188)]  # IPv4 and IPv6 bindings fold into one
    assert comfy.ports[0].ips == ["0.0.0.0", "::"]
    assert comfy.managed  # allow-listed
    assert comfy.labels == {"argus.peer": "comfyui"}  # argus.* only: other labels never leave the host
    assert not echo.running and echo.host_network and echo.ports[0].public is None
    assert not echo.managed  # labelled, but this agent has not opted in to the label


def test_manage_label_is_opt_in_per_agent(host) -> None:
    docker = FakeDocker()
    agent = make_agent(host, docker)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(create_app(agent=agent, poll=False)) as client:
        assert client.post("/containers/echo/restart", headers=auth).status_code == 403
    assert "GET /containers/echo/json" not in docker.calls  # no label lookup unless opted in
    agent = make_agent(host, docker)  # the first app closed its Docker client on the way out
    agent.settings = dataclasses.replace(agent.settings, manage_label="vramstoker.manage")
    with TestClient(create_app(agent=agent, poll=False)) as client:
        assert client.post("/containers/echo/restart", headers=auth).status_code == 200
        # The label does not open containers that lack it.
        assert client.post("/containers/postgres/stop", headers=auth).status_code == 403
    assert "POST /containers/postgres/stop" not in docker.calls


@pytest.mark.parametrize(
    ("raw", "want"), [("", None), ("0", None), ("1", "vramstoker.manage"), ("my.label", "my.label")]
)
def test_manage_label_setting(raw, want) -> None:
    from vramstoker.agent.app import _label_setting

    assert _label_setting(raw) == want


async def test_announce_posts_node_with_agent_token(host) -> None:
    agent = make_agent(host, FakeDocker())
    agent.settings = dataclasses.replace(agent.settings, broker_url="http://broker:8120", advertise_url=None)
    seen: list[httpx.Request] = []

    def broker(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": "added"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(broker)) as client:
        assert await agent.announce(client)
    req = seen[0]
    assert req.url == "http://broker:8120/nodes" and req.headers["authorization"] == f"Bearer {TOKEN}"
    assert json.loads(req.content) == {"name": "rtx3090", "agent_url": None, "port": 9110, "gpu": 0}


async def test_a_timed_out_announce_says_so_in_the_log(host) -> None:
    agent = make_agent(host, FakeDocker())
    agent.settings = dataclasses.replace(agent.settings, broker_url="http://broker:8120")

    def firewall(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("")  # what httpx raises: no text

    async with httpx.AsyncClient(transport=httpx.MockTransport(firewall)) as client:
        with structlog.testing.capture_logs() as logs:
            assert not await agent.announce(client)
    assert logs[0]["event"] == "announce_failed" and "ConnectTimeout" in logs[0]["error"]


def test_a_failing_announce_is_retried_and_never_breaks_shutdown(host, monkeypatch) -> None:
    agent = make_agent(host, FakeDocker())
    agent.settings = dataclasses.replace(agent.settings, broker_url="http://broker:8120", announce_s=0.01, poll_s=0.01)
    calls: list[int] = []
    closed: list[bool] = []
    again = threading.Event()

    async def announce(client: httpx.AsyncClient) -> bool:
        calls.append(1)
        if len(calls) >= 2:
            again.set()
        raise httpx.InvalidURL("no such broker")

    async def aclose() -> None:
        closed.append(True)

    monkeypatch.setattr(agent, "announce", announce)
    monkeypatch.setattr(agent, "aclose", aclose)
    with TestClient(create_app(agent=agent)):
        assert again.wait(5)
    assert closed == [True]


def test_snapshot_inventory_and_ports_stay_behind_the_broker_token(host) -> None:
    """An open /snapshot must not be a map of the host: inventory and published ports need the broker→agent token.

    With no token configured there is nothing to present, so those fields are omitted. /metrics stays open and
    carries series only, not the snapshot's inventory.
    """
    agent = make_agent(host, FakeDocker(), token=None)
    with TestClient(create_app(agent=agent, poll=False)) as client:
        client.portal.call(agent.poll_once)
        open_snap = client.get("/snapshot")
        assert open_snap.status_code == 200
        body = open_snap.json()
        assert body.get("inventory") is None
        assert "8188" not in open_snap.text  # the published port
        assert "argus.peer" not in open_snap.text  # compose / argus labels
        assert body["processes"] and body["host"]["available_mb"]  # accounting, not the service map
        # A bearer that is not the broker→agent token does not unlock the map either.
        posed = client.get("/snapshot", headers={"Authorization": "Bearer not-the-agent-token"})
        assert posed.status_code == 200 and posed.json().get("inventory") is None
        metrics = client.get("/metrics")
        assert metrics.status_code == 200
        assert "vramstoker_agent_gpu_vram_free_mb" in metrics.text
        assert "8188" not in metrics.text and "argus.peer" not in metrics.text

    agent = make_agent(host, FakeDocker())
    with TestClient(create_app(agent=agent, poll=False)) as client:
        client.portal.call(agent.poll_once)
        read = {"Authorization": f"Bearer {agent_read.read_token(TOKEN)}"}
        allowed = client.get("/snapshot", headers=read)
        inventory = allowed.json()["inventory"]
        assert inventory and any(port.get("public") == 8188 for entry in inventory for port in entry["ports"])
        again = client.get("/snapshot", headers={"Authorization": f"Bearer {TOKEN}"})
        assert again.json()["inventory"]


@pytest.mark.parametrize(
    ("client_host", "headers", "shown"),
    [
        ("127.0.0.1", {}, True),
        ("::1", {}, True),
        ("192.0.2.7", {}, False),
        ("127.0.0.1", {"X-Forwarded-For": "192.0.2.7"}, False),  # a proxy on this machine, asking for someone else
        ("127.0.0.1", {"Forwarded": "for=192.0.2.7"}, False),
        ("127.0.0.1", {"X-Real-IP": "192.0.2.7"}, False),
        ("::ffff:127.0.0.1", {"Host": "localhost:9110"}, True),
        ("::1", {"Host": "[::1]:9110"}, True),
        ("::ffff:192.0.2.7", {}, False),
        ("127.0.0.1", {"Host": "evil.local:9110"}, False),  # a page's name rebound to loopback, in a browser here
        ("127.0.0.1", {"Host": "192.0.2.1:9110"}, False),
    ],
)
def test_a_token_less_agent_shows_its_inventory_to_this_machine_only(host, client_host, headers, shown) -> None:
    agent = make_agent(host, FakeDocker(), token=None)
    app = create_app(agent=agent, poll=False)
    with TestClient(app, base_url="http://127.0.0.1", client=(client_host, 5000)) as client:
        client.portal.call(agent.poll_once)
        assert bool(client.get("/snapshot", headers=headers).json()["inventory"]) is shown


def test_a_forwarded_loopback_address_is_not_this_machine_even_when_uvicorn_trusts_it(host) -> None:
    """``FORWARDED_ALLOW_IPS=*`` has uvicorn take the caller's word for its address."""
    agent = make_agent(host, FakeDocker(), token=None)
    app = ProxyHeadersMiddleware(create_app(agent=agent, poll=False), trusted_hosts="*")
    with TestClient(app, base_url="http://127.0.0.1", client=("192.0.2.7", 5000)) as client:
        client.portal.call(agent.poll_once)
        assert client.get("/snapshot", headers={"X-Forwarded-For": "127.0.0.1"}).json()["inventory"] is None


def test_snapshot_needs_the_read_token_once_the_agent_has_a_token(host) -> None:
    agent = make_agent(host, FakeDocker())
    with TestClient(create_app(agent=agent, poll=False)) as client:
        client.portal.call(agent.poll_once)
        assert client.get("/snapshot").status_code == 401
        assert client.get("/snapshot", headers={"Authorization": "Bearer nope"}).status_code == 401
        read = {"Authorization": f"Bearer {agent_read.read_token(TOKEN)}"}
        assert client.get("/snapshot", headers=read).status_code == 200
        # The read token reads, and does nothing else.
        assert client.post("/containers/imagegen_comfyui/stop", headers=read).status_code == 401


@pytest.mark.parametrize(
    ("config", "waits"),
    [
        ({}, 40.0),  # Docker's default 10 s
        ({"StopTimeout": 0}, 40.0),
        ({"StopTimeout": 90}, 120.0),
        ({"StopTimeout": 3600}, 150.0),  # capped
        ({"StopTimeout": -1}, 150.0),  # Docker waits forever; the agent does not
    ],
)
@pytest.mark.parametrize("action", [ContainerAction.STOP, ContainerAction.RESTART])
async def test_a_stop_is_waited_for_as_long_as_the_container_may_take(config, waits, action) -> None:
    read: list[float] = []

    def docker(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"Id": "a" * 64, "Name": "/vllm", "Config": config, "State": {}})
        read.append(request.extensions["timeout"]["read"])
        return httpx.Response(204)

    assert await DockerClient(transport=httpx.MockTransport(docker)).act("vllm", action) == "done"
    assert read == [waits]


async def test_a_stop_docker_has_not_finished_says_so(host) -> None:
    """Not "docker unreachable: " with no reason: Docker has the request and will usually finish it."""

    class Slow(FakeDocker):
        def handler(self, request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                raise httpx.ReadTimeout("", request=request)
            return super().handler(request)

    result = await make_agent(host, Slow()).act("imagegen_comfyui", ContainerAction.STOP)
    assert not result.ok
    assert "not finished after 40s" in result.detail and "may still complete" in result.detail


def test_a_label_docker_cannot_read_is_dockers_failure_not_a_refusal(host) -> None:
    class Failing(FakeDocker):
        def handler(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/echo/json"):
                self.calls.append(f"{request.method} {request.url.path}")
                return httpx.Response(500, json={"message": "containerd"})
            return super().handler(request)

    docker = Failing()
    agent = make_agent(host, docker)
    agent.settings = dataclasses.replace(agent.settings, manage_label="vramstoker.manage")
    with TestClient(create_app(agent=agent, poll=False)) as client:
        r = client.post("/containers/echo/restart", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 502 and "inspect echo: HTTP 500" in r.text
    assert not [c for c in docker.calls if c.startswith("POST")]  # and nothing was done


async def test_the_broker_outwaits_the_agent_on_a_stop() -> None:
    from vramstoker.agent.docker import MAX_STOP_TIMEOUT_S, STOP_MARGIN_S
    from vramstoker.broker.actions import AGENT_ACTION_TIMEOUT_S

    assert AGENT_ACTION_TIMEOUT_S > MAX_STOP_TIMEOUT_S + STOP_MARGIN_S
