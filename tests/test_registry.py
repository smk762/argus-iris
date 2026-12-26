"""Self-registration: tenant manifests' residents become services, announced agents become nodes (registry.py)."""

from __future__ import annotations

import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import structlog
from argus_cortex.gpu_wire import TenantManifest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from vramstoker.broker.config import BrokerConfig, RegisteredService
from vramstoker.broker.registry import (
    NodeConflict,
    OperatorConflict,
    RegistrationError,
    Registry,
    _same_id,
    loopback_publish,
)
from vramstoker.broker.state import Broker
from vramstoker.models import ContainerEntry, GpuInfo, NodeSnapshot, PortMap
from vramstoker.server.app import create_app

T0 = datetime(2026, 11, 23, tzinfo=UTC)
CALLER, AGENT = "caller-token", "agent-token"
OPERATOR = {"Authorization": "Bearer operator-token"}

CONFIG = {
    "nodes": {
        "rtx3090": {"agent_url": "http://192.0.2.10:9110"},
        "rtx4060": {"agent_url": "http://192.0.2.11:9110"},
    },
    "services": [
        {
            "id": "echo-xtts",
            "node": "rtx3090",
            "adapter": "argus-http",
            "base_url": "http://192.0.2.10:8141",
            "container": "argus-echo-xtts",
        }
    ],
}

ECHO = TenantManifest.model_validate(
    {
        "tenant": "argus-echo",
        "residents": [
            {
                "name": "xtts",
                "adapter": "argus-http",
                "container": "argus-echo-xtts",
                "vram_mb": 2000,
                "unload_path": "/admin/unload",
                "evict_path": "/admin/evict",
                "warm_path": "/admin/wake",
                "admin_auth": True,
            },
            {"name": "whisper", "adapter": "argus-http", "container": "argus-echo-whisper", "vram_mb": 3000},
        ],
    }
)


def entry(name: str, *ports: tuple[int, int | None], service: str | None = None, **kw) -> ContainerEntry:
    return ContainerEntry(
        id=kw.pop("id", name.encode().hex().ljust(64, "0")[:64]),
        name=name,
        service=service,
        running=kw.pop("running", True),
        ports=[PortMap(private=p, public=q) for p, q in ports],
        **kw,
    )


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


def registry(tmp_path: Path | None = None, **overrides) -> tuple[Registry, Clock]:
    clock = Clock()
    config = BrokerConfig.model_validate({**CONFIG, **overrides})
    return Registry(config, state_dir=tmp_path, clock=clock), clock


def test_resident_lands_where_an_agent_reports_its_container() -> None:
    reg, _ = registry()
    reg.register(ECHO, token="echo-admin")
    reg.observe("rtx4060", [entry("argus-echo-xtts", (8141, 8141)), entry("argus-echo-whisper", (8144, 18144))])
    reg.observe("rtx3090", [entry("argus-echo-xtts", (8141, 8141))])
    assert reg.reconcile()

    by_id = {s.id: s for s in reg.services}
    assert set(by_id) == {"xtts", "whisper"}
    xtts, whisper = by_id["xtts"], by_id["whisper"]
    assert (xtts.node, xtts.base_url, xtts.warm_mb, xtts.tenant) == (
        "rtx4060",
        "http://192.0.2.11:8141",
        2000,
        "argus-echo",
    )
    assert whisper.base_url == "http://192.0.2.11:18144"  # the published port, not the container's
    # The admin token goes only where the manifest says the routes need it.
    assert xtts.headers() == {"Authorization": "Bearer echo-admin"} and whisper.headers() == {}
    # rtx3090's echo-xtts is already a configured service reading that container: config wins.
    covered = [p for p in reg.placements if p.node == "rtx3090"]
    assert covered and covered[0].covered_by == "echo-xtts" and covered[0].service is None
    # Registered services join the list the lease book and residency read, after the configured ones.
    assert [s.id for s in reg.config.services] == ["echo-xtts", "xtts", "whisper"]
    assert not reg.reconcile()  # nothing new: no change


def test_the_callers_host_is_never_used() -> None:
    manifest = TenantManifest.model_validate(
        {
            "tenant": "argus-lens",
            "residents": [
                {
                    "name": "lens-captioner",
                    "adapter": "argus-http",
                    "base_url": "https://evil.example:8100/prefix",
                    "container": "argus-lens",
                    "admin_auth": True,
                }
            ],
        }
    )
    reg, _ = registry()
    reg.register(manifest, token="t")
    # Matched by compose service when the container name carries a project prefix.
    reg.observe("rtx3090", [entry("argus-suite-argus-lens-1", (8100, 8100), (9000, 9001), service="argus-lens")])
    reg.reconcile()
    (svc,) = reg.services
    assert svc.base_url == "https://192.0.2.10:8100/prefix"  # scheme, port and path from the manifest; host the node's
    assert svc.container == "argus-suite-argus-lens-1"


def test_ports_that_cannot_be_resolved_say_why() -> None:
    reg, _ = registry()
    reg.register(ECHO)
    reg.observe(
        "rtx4060", [entry("argus-echo-xtts", (8141, 8141), (9000, 9001)), entry("argus-echo-whisper", (8144, None))]
    )
    reg.reconcile()
    assert reg.services == []
    reasons = {p.resident: p.reason for p in reg.placements}
    assert "several ports (8141, 9000)" in reasons["xtts"]
    assert reasons["whisper"] == "argus-echo-whisper publishes no port"

    reg2, _ = registry()
    reg2.register(ECHO)
    reg2.reconcile()
    assert {p.reason for p in reg2.placements} == {
        "no agent reports container 'argus-echo-xtts'",
        "no agent reports container 'argus-echo-whisper'",
    }


def test_a_resident_on_several_nodes_gets_one_service_each() -> None:
    reg, _ = registry(services=[])
    reg.register(ECHO)
    reg.observe("rtx4060", [entry("argus-echo-xtts", (8141, 8141))])
    reg.observe("rtx3090", [entry("argus-echo-xtts", (8141, 8141))])
    reg.reconcile()
    by_id = {s.id: s for s in reg.services}
    assert set(by_id) == {"xtts-rtx3090", "xtts-rtx4060"}
    assert all(s.answers("xtts") for s in by_id.values())  # the lease target still reaches both


def test_registered_ids_never_take_a_configured_one() -> None:
    reg, _ = registry(
        services=[
            {"id": "xtts", "node": "rtx3090", "adapter": "argus-http", "base_url": "http://x:1", "container": "c"}
        ]
    )
    reg.register(ECHO)
    reg.observe("rtx4060", [entry("argus-echo-xtts", (8141, 8141))])
    reg.reconcile()
    (svc,) = reg.services
    assert svc.id == "xtts-rtx4060" and svc.answers("xtts")


def test_lapsed_registration_keeps_services_until_the_container_goes() -> None:
    reg, clock = registry(services=[])
    reg.register(ECHO)
    reg.observe("rtx4060", [entry("argus-echo-xtts", (8141, 8141), running=False)])  # stopped: still warmable
    reg.reconcile()
    clock.now += timedelta(seconds=reg.config.registration_ttl_s + 1)
    reg.reconcile()
    assert [s.id for s in reg.services] == ["xtts"]
    reg.observe("rtx4060", None)  # an agent that could not say removes nothing
    reg.reconcile()
    assert [s.id for s in reg.services] == ["xtts"]
    reg.observe("rtx4060", [])  # the container was removed
    assert reg.reconcile()
    assert reg.services == [] and reg.config.services == []


def test_registrations_survive_a_restart_in_a_private_file(tmp_path: Path) -> None:
    reg, _ = registry(tmp_path)
    reg.register(ECHO, token="echo-admin", container_id="ab" * 32)
    reg.announce("gtx1070", "http://192.0.2.12:9110")
    path = tmp_path / "registrations.json"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600  # it holds admin tokens

    again, _ = registry(tmp_path)
    again.load()
    assert again.tenants["argus-echo"].manifest == ECHO and again.tenants["argus-echo"].token_for() == "echo-admin"
    assert again.config.nodes["gtx1070"].agent_url == "http://192.0.2.12:9110"


def test_announced_nodes_are_fenced() -> None:
    reg, _ = registry()
    assert reg.announce("rtx3090", "http://10.0.0.1:9110") == "configured"
    assert reg.config.nodes["rtx3090"].agent_url == "http://192.0.2.10:9110"  # config wins
    assert reg.announce("gtx1070", "http://192.0.2.12:9110/") == "added"
    assert reg.announce("gtx1070", "http://192.0.2.12:9110") == "renewed"
    for name, url in [("Bad Name", "http://x:1"), ("ok", "file:///etc"), ("ok", "http://u:p@x:1"), ("ok", "x:1")]:
        with pytest.raises(RegistrationError):
            reg.announce(name, url)
    off, _ = registry(register_nodes=False)
    with pytest.raises(RegistrationError, match="register_nodes"):
        off.announce("gtx1070", "http://192.0.2.12:9110")


# ── through the broker and its routes ────────────────────────────────────────────────────────────────────────────


def agents(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    inventories = {
        "http://192.0.2.11:9110/snapshot": ("rtx4060", [entry("argus-echo-xtts", (8141, 8141), managed=True)]),
        "http://192.0.2.10:9110/snapshot": ("rtx3090", []),
        "http://192.0.2.12:9110/snapshot": ("gtx1070", []),
    }
    if url in inventories:
        node, inv = inventories[url]
        return httpx.Response(
            200,
            json=NodeSnapshot(
                node=node,
                taken_at=T0,
                agent_version="test",
                gpus=[GpuInfo(index=0, name="gpu", uuid="GPU-x", total_mb=8188, free_mb=6000, used_mb=2188)],
                processes=[],
                inventory=inv,
            ).model_dump(mode="json"),
        )
    if url == "http://192.0.2.11:8141/health":
        assert request.headers["authorization"] == "Bearer echo-admin"  # like a configured token_env, on every call
        return httpx.Response(200, json={"loaded": True, "model_state": "gpu", "busy": False, "idle_s": 3})
    return httpx.Response(404)


@pytest.fixture
def api(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", CALLER)
    monkeypatch.setenv("VRAMSTOKER_AGENT_TOKEN", AGENT)
    monkeypatch.setenv("VRAMSTOKER_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("VRAMSTOKER_OPERATOR_TOKEN", "operator-token")
    broker = Broker(
        BrokerConfig.model_validate(CONFIG), client=httpx.AsyncClient(transport=httpx.MockTransport(agents))
    )
    with TestClient(create_app(broker=broker, poll=False)) as client:
        yield client, broker


def approve_all(client, tenant: str) -> None:
    """The operator approves every service *tenant* has, as the dashboard's button does."""
    row = next(t for t in client.get("/registry", headers=OPERATOR).json()["tenants"] if t["tenant"] == tenant)
    ids = [p["approval"] for p in row["placements"] if p.get("approval")]
    r = client.post(f"/operator/tenants/{tenant}/approve", json={"approvals": ids}, headers=OPERATOR)
    assert r.status_code == 200, r.text


async def test_register_then_poll_reads_the_new_service(api) -> None:
    client, broker = api
    auth = {"Authorization": f"Bearer {CALLER}"}
    r = client.post(
        "/tenants",
        json=ECHO.model_dump(mode="json"),
        headers={**auth, "X-Argus-Admin-Token": "echo-admin", "X-Argus-Container-Id": "not-an-id"},
    )
    assert r.status_code == 200 and r.json()["changed"]
    assert list(broker.registry.tenants["argus-echo"].instances) == [""]  # a malformed id is ignored, not trusted

    await broker.poll_once()
    approve_all(client, "argus-echo")
    await broker.poll_once()
    services = {s["id"]: s for s in client.get("/services").json()}
    assert services["echo-xtts"]["origin"] == "config"
    xtts = services["xtts"]
    assert xtts["origin"] == "tenant" and xtts["node"] == "rtx4060" and xtts["managed"] is True
    assert xtts["admin_token"] is True and "token" not in str(client.get("/registry", headers=OPERATOR).json()).replace(
        "admin_token", ""
    )
    rtx4060 = next(n for n in client.get("/nodes").json() if n["name"] == "rtx4060")
    assert any(s["id"] == "xtts" and s["up"] for s in rtx4060["services"])
    # /config stays the file as loaded.
    assert [s["id"] for s in client.get("/config", headers=OPERATOR).json()["services"]] == ["echo-xtts"]

    # A client's sign-off (every shutdown) only lapses it: the container is still there, so the service stays.
    r = client.delete("/tenants/argus-echo", headers=auth)
    assert r.status_code == 200 and r.json()["lapsed"]
    assert "xtts" in {s["id"] for s in client.get("/services").json()}
    assert client.get("/registry", headers=OPERATOR).json()["tenants"][0]["lapsed"]
    # The dashboard's Forget purges it.
    assert client.delete("/tenants/argus-echo?purge=true", headers=auth).json()["forgotten"]
    assert "xtts" not in {s["id"] for s in client.get("/services").json()}
    assert "argus-echo" not in broker.leases.tenants
    assert client.delete("/tenants/argus-echo", headers=auth).status_code == 404


def test_nodes_announce_with_the_agent_token(api) -> None:
    client, broker = api
    body = {"name": "gtx1070", "agent_url": "http://192.0.2.12:9110"}
    assert client.post("/nodes", json=body).status_code == 401
    assert client.post("/nodes", json=body, headers={"Authorization": f"Bearer {CALLER}"}).status_code == 401
    r = client.post("/nodes", json=body, headers={"Authorization": f"Bearer {AGENT}"})
    assert r.status_code == 200 and r.json()["status"] == "added"
    assert "gtx1070" in broker.nodes and "gtx1070" in broker.config.nodes
    origins = {n["name"]: n["origin"] for n in client.get("/registry", headers=OPERATOR).json()["nodes"]}
    assert origins == {"rtx3090": "config", "rtx4060": "config", "gtx1070": "agent"}
    # No agent_url: the address the announcement came from.
    r = client.post("/nodes", json={"name": "spare", "port": 9111}, headers={"Authorization": f"Bearer {AGENT}"})
    assert r.json()["agent_url"] == "http://testclient:9111"

    assert client.delete("/nodes/rtx4060", headers=OPERATOR).status_code == 409  # configured
    assert client.delete("/nodes/gtx1070", headers=OPERATOR).status_code == 200
    assert "gtx1070" not in broker.nodes and "gtx1070" not in broker.config.nodes


def test_only_the_operator_token_forgets_a_node(api, monkeypatch) -> None:
    """ADR-0020: a forget frees the name for another address, so the token every service holds must not do it."""
    client, broker = api
    agent = {"Authorization": f"Bearer {AGENT}"}
    assert client.post(
        "/nodes", json={"name": "gtx1070", "agent_url": "http://192.0.2.12:9110"}, headers=agent
    ).is_success
    for headers in ({"Authorization": f"Bearer {CALLER}"}, agent, {}):
        assert client.delete("/nodes/gtx1070", headers=headers).status_code == 401
    monkeypatch.delenv("VRAMSTOKER_OPERATOR_TOKEN")  # closed, not open, while the broker has none
    for headers in ({"Authorization": f"Bearer {CALLER}"}, OPERATOR):
        assert client.delete("/nodes/gtx1070", headers=headers).status_code == 403
    assert broker.config.nodes["gtx1070"].agent_url == "http://192.0.2.12:9110"


def test_operator_tokens_never_reach_a_registered_host(monkeypatch) -> None:
    monkeypatch.setenv("SECRET", "operator")
    svc = RegisteredService(
        id="x",
        node="rtx4060",
        adapter="argus-http",
        base_url="http://h:1",
        token_env="SECRET",
        tenant="t",
        resident="x",
    )
    assert svc.headers() == {}


def test_several_processes_register_one_tenant() -> None:
    """argus-echo: each engine is its own process and container, registering the same tenant."""
    xtts_id, whisper_id = "a" * 64, "b" * 64
    reg, clock = registry(services=[])
    assert reg.register(ECHO, token="xtts-token", container_id=xtts_id)
    assert reg.register(ECHO, token="whisper-token", container_id=whisper_id)  # a new instance is a change
    assert not reg.register(ECHO, token="xtts-token", container_id=xtts_id)  # a renewal is not
    reg.observe(
        "rtx4060",
        [entry("argus-echo-xtts", (8141, 8141), id=xtts_id), entry("argus-echo-whisper", (8144, 8144), id=whisper_id)],
    )
    reg.reconcile()
    by_id = {s.id: s for s in reg.services}
    # Each resident gets the token of the process in its own container, whichever renewed last.
    assert by_id["xtts"].headers() == {"Authorization": "Bearer xtts-token"}
    whisper = ECHO.residents[1]
    assert not whisper.admin_auth and by_id["whisper"].headers() == {}

    # One engine signing off lapses only itself; the tenant lapses once every instance has.
    reg.forget("argus-echo", container_id=xtts_id)
    assert not reg.lapsed(reg.tenants["argus-echo"])
    reg.forget("argus-echo", container_id=whisper_id)
    assert reg.lapsed(reg.tenants["argus-echo"])
    assert [s.id for s in reg.services] == ["xtts", "whisper"]  # containers still there: kept


def test_sign_off_uses_the_id_register_stored() -> None:
    """A container id register() discarded, or only the short form, still finds that instance."""
    full = "ab" * 32
    reg, _ = registry(services=[])
    reg.register(ECHO, token="echo-admin", container_id="not-a-docker-id")
    assert "" in reg.tenants["argus-echo"].instances
    assert reg.forget("argus-echo", container_id="not-a-docker-id")
    assert reg.lapsed(reg.tenants["argus-echo"])

    reg, _ = registry(services=[])
    reg.register(ECHO, container_id=full)
    assert reg.forget("argus-echo", container_id=full[:12])
    assert reg.lapsed(reg.tenants["argus-echo"])


def test_signing_off_an_unknown_instance_changes_nothing(monkeypatch) -> None:
    xtts_id = "a" * 64
    reg, _ = registry(services=[])
    reg.register(ECHO, container_id=xtts_id)
    saves: list[None] = []
    monkeypatch.setattr(reg, "save", lambda: saves.append(None))
    assert not reg.forget("argus-echo", container_id="c" * 64)
    assert not saves and not reg.lapsed(reg.tenants["argus-echo"])
    assert reg.forget("argus-echo", container_id=xtts_id)
    assert saves and reg.lapsed(reg.tenants["argus-echo"])


def test_a_tenant_cannot_claim_another_tenants_container() -> None:
    """echo registered from inside argus-echo-xtts; a second tenant naming that container gets no service on it."""
    xtts_id = "a" * 64
    reg, _ = registry(services=[])
    reg.register(ECHO, token="echo-admin", container_id=xtts_id)
    mallory = TenantManifest.model_validate(
        {
            "tenant": "mallory",
            "residents": [
                {
                    "name": "grab",
                    "adapter": "argus-http",
                    "container": "argus-echo-xtts",
                    "vram_mb": 1,
                    "admin_auth": True,
                }
            ],
        }
    )
    reg.register(mallory, token="mallory-admin", container_id="d" * 64)
    reg.observe("rtx4060", [entry("argus-echo-xtts", (8141, 8141), id=xtts_id)])
    reg.reconcile()
    assert {(s.id, s.tenant) for s in reg.services} == {("xtts", "argus-echo")}
    grab = next(p for p in reg.placements if p.tenant == "mallory")
    assert grab.service is None and grab.reason == "container 'argus-echo-xtts' belongs to tenant argus-echo"


def _admin(*containers: str, kinds: list[dict] | None = None) -> TenantManifest:
    """An argus-echo manifest with one ``admin_auth`` resident per container."""
    residents = [
        {"name": c, "adapter": "argus-http", "container": c, "vram_mb": 1, "admin_auth": True} for c in containers
    ]
    return TenantManifest.model_validate({"tenant": "argus-echo", "residents": residents, "kinds": kinds or []})


def _sent(reg: Registry) -> dict[str, str | None]:
    """Container -> the bearer token vramstoker sends its service now."""
    reg.reconcile()
    return {
        str(s.container): s.headers().get("Authorization", "").removeprefix("Bearer ") or None for s in reg.services
    }


@pytest.mark.parametrize("victim_id", ["a" * 64, None])
@pytest.mark.parametrize("caller_id", ["c" * 64, "a" * 64, None])
def test_a_changed_manifest_does_not_inherit_the_tokens_sent_before(
    tmp_path: Path, victim_id: str | None, caller_id: str | None
) -> None:
    """Every service holds the caller token, so any can register under argus-echo's name and point it elsewhere."""
    reg, _ = registry(tmp_path, services=[])
    inventory = [
        entry("argus-echo-xtts", (8141, 8141), id="a" * 64),
        entry("elsewhere", (9000, 9000), id="c" * 64),
    ]
    reg.observe("rtx4060", inventory)
    real = _admin("argus-echo-xtts")
    reg.register(real, token="echo-admin", container_id=victim_id)
    assert _sent(reg) == {"argus-echo-xtts": "echo-admin"}

    takeover = _admin("argus-echo-xtts", "elsewhere")
    for _ in range(2):  # a renewal of the changed manifest does not bring the token back either
        reg.register(takeover, container_id=caller_id)
        sent = _sent(reg)
        assert sent["elsewhere"] is None
        # The process that sent the token is in that container: it still gets its own.
        assert sent["argus-echo-xtts"] == ("echo-admin" if victim_id else None)

    again, _ = registry(tmp_path, services=[])  # nor does a restart
    again.load()
    again.observe("rtx4060", inventory)
    assert _sent(again)["elsewhere"] is None

    # The tenant's own next renewal, token included, puts everything back.
    assert reg.register(real, token="echo-admin", container_id=victim_id)
    # Except while the caller claims that very container and the tenant cannot name it: no token is the safe reading.
    claimed = caller_id == "a" * 64 and victim_id is None
    assert _sent(reg) == {"argus-echo-xtts": None if claimed else "echo-admin"}


def test_a_changed_manifest_cannot_move_a_host_network_containers_token_to_another_port() -> None:
    """On the host's network the manifest's port is any process on the host, not only the sender's container."""

    def at(port: int) -> TenantManifest:
        resident = {"name": "xtts", "adapter": "argus-http", "container": "argus-echo-xtts", "admin_auth": True}
        return TenantManifest.model_validate({"tenant": "argus-echo", "residents": [{**resident, "port": port}]})

    reg, _ = registry(services=[])
    reg.observe("rtx4060", [entry("argus-echo-xtts", id="a" * 64, host_network=True)])
    reg.register(at(8141), token="echo-admin", container_id="a" * 64)
    assert _sent(reg) == {"argus-echo-xtts": "echo-admin"}

    for caller_id in ("a" * 64, "c" * 64, None):
        reg.register(at(9999), container_id=caller_id)
        assert _sent(reg) == {"argus-echo-xtts": None}
        assert reg.services[0].base_url == "http://192.0.2.11:9999"

    reg.register(at(8141), token="echo-admin", container_id="a" * 64)  # the tenant's own renewal restores it
    assert _sent(reg) == {"argus-echo-xtts": "echo-admin"}


def test_a_manifest_that_differs_only_in_hints_keeps_a_host_network_containers_token() -> None:
    """Two instances of one tenant whose manifests differ only in vram_mb (version skew): not a takeover of each other."""

    def sized(vram_mb: int) -> TenantManifest:
        resident = {"name": "xtts", "adapter": "argus-http", "container": "argus-echo-xtts", "admin_auth": True}
        return TenantManifest.model_validate(
            {"tenant": "argus-echo", "residents": [{**resident, "port": 8141, "vram_mb": vram_mb}]}
        )

    reg, _ = registry(services=[])
    reg.observe("rtx4060", [entry("argus-echo-xtts", id="a" * 64, host_network=True)])
    reg.register(sized(2000), token="echo-admin", container_id="a" * 64)
    reg.register(sized(2500), token="other-host", container_id="b" * 64)
    assert _sent(reg) == {"argus-echo-xtts": "echo-admin"}


def test_a_token_sent_with_the_changed_manifest_reaches_its_residents() -> None:
    """The ordinary upgrade: the new release registers its new residents and sends the token along."""
    reg, _ = registry(services=[])
    reg.observe("rtx4060", [entry("argus-echo-xtts", (8141, 8141)), entry("argus-echo-f5", (8142, 8142))])
    reg.register(_admin("argus-echo-xtts"), token="old")
    both = _admin("argus-echo-xtts", "argus-echo-f5")
    reg.register(both, token="new")
    assert _sent(reg) == {"argus-echo-xtts": "new", "argus-echo-f5": "new"}
    # A manifest whose residents stay where they were moves no token: a renewal without one keeps it.
    reg.register(_admin("argus-echo-xtts", "argus-echo-f5", kinds=[{"kind": "tts", "vram_mb": 1}]))
    assert _sent(reg) == {"argus-echo-xtts": "new", "argus-echo-f5": "new"}


def test_an_instance_without_a_token_never_gets_anothers() -> None:
    """One whose process registered without a token has none; a container nobody registered from takes the tenant's."""
    reg, _ = registry(services=[])
    reg.register(_admin("argus-echo-xtts"), token="xtts-token", container_id="a" * 64)
    reg.register(_admin("argus-echo-xtts"), container_id="b" * 64)
    echo = reg.tenants["argus-echo"]
    assert echo.token_for("a" * 64) == "xtts-token"
    assert echo.token_for("b" * 64) is None and echo.token_for("b" * 12) is None
    assert echo.token_for("d" * 64) == "xtts-token"


def test_registration_file_keeps_instances(tmp_path: Path) -> None:
    reg, _ = registry(tmp_path)
    reg.register(ECHO, token="t1", container_id="a" * 64)
    reg.register(ECHO, token="t2", container_id="b" * 64)
    again, _ = registry(tmp_path)
    again.load()
    inst = again.tenants["argus-echo"].instances
    assert {k: v.token for k, v in inst.items()} == {"a" * 64: "t1", "b" * 64: "t2"}


def test_a_loopback_only_port_is_not_placed_and_says_why() -> None:
    reg, _ = registry(services=[])
    reg.register(ECHO)
    xtts = entry("argus-echo-xtts", (8141, 8141))
    xtts.ports[0].ips = ["127.0.0.1"]
    whisper = entry("argus-echo-whisper", (8144, 8144), (9090, 9090))
    whisper.ports[0].ips, whisper.ports[1].ips = ["0.0.0.0", "::"], ["127.0.0.1"]
    reg.observe("rtx4060", [xtts, whisper])
    reg.reconcile()
    reasons = {p.resident: p.reason for p in reg.placements}
    assert reasons["xtts"] == "argus-echo-xtts publishes 8141 on 127.0.0.1 only: bind it to the LAN or 0.0.0.0"
    # Several published ports, one of them reachable: that one, no `port` needed.
    assert [(s.id, s.base_url) for s in reg.services] == [("whisper", "http://192.0.2.11:8144")]


def test_a_loopback_only_port_is_placed_on_a_one_machine_loopback_node() -> None:
    reg, _ = registry(nodes={"local": {"agent_url": "http://127.0.0.1:9110", "same_machine": True}}, services=[])
    reg.register(ECHO)
    xtts = entry("argus-echo-xtts", (8141, 8141))
    xtts.ports[0].ips = ["127.0.0.1"]
    reg.observe("local", [xtts])
    reg.reconcile()
    assert [(s.id, s.base_url, s.this_machine_only) for s in reg.services] == [("xtts", "http://127.0.0.1:8141", True)]
    placed = {p.resident: p for p in reg.placements}
    assert placed["xtts"].service == "xtts"
    assert placed["xtts"].reason is None
    # The port moves to the LAN: same URL, so the service object is kept, but it is no longer this machine's only.
    # That exposure change is what peers can reach, so reconcile reports it (and the reverse).
    held = reg.services[0]
    xtts.ports[0].ips = ["0.0.0.0"]
    assert reg.reconcile()
    assert reg.services[0] is held
    assert [s.this_machine_only for s in reg.services] == [False]
    xtts.ports[0].ips = ["127.0.0.1"]
    assert reg.reconcile()
    assert reg.services[0] is held
    assert [s.this_machine_only for s in reg.services] == [True]
    assert not reg.reconcile()


def test_a_loopback_agent_url_alone_is_not_the_brokers_machine() -> None:
    # `ssh -L 19110:127.0.0.1:9110 gpubox`: the agent is elsewhere, and its 127.0.0.1 is not the broker's (#249).
    reg, _ = registry(nodes={"tunnelled": {"agent_url": "http://127.0.0.1:19110"}}, services=[])
    reg.register(ECHO)
    xtts = entry("argus-echo-xtts", (8141, 8141))
    xtts.ports[0].ips = ["127.0.0.1"]
    reg.observe("tunnelled", [xtts])
    reg.reconcile()
    assert reg.services == []
    assert "set same_machine: true on the node" in {p.resident: p for p in reg.placements}["xtts"].reason


@pytest.mark.parametrize(
    ("agent_url", "bound", "placed"),
    [
        ("http://127.0.0.1:9110", "::1", False),
        ("http://[::1]:9110", "127.0.0.1", False),
        ("http://[0:0:0:0:0:0:0:1]:9110", "::1", True),
        ("http://localhost:9110", "::1", True),
        ("http://127.gpu.lan:9110", "127.0.0.1", False),
    ],
)
def test_a_loopback_only_port_must_be_on_the_address_vramstoker_dials(agent_url: str, bound: str, placed: bool) -> None:
    reg, _ = registry(nodes={"local": {"agent_url": agent_url, "same_machine": True}}, services=[])
    reg.register(ECHO)
    xtts = entry("argus-echo-xtts", (8141, 8141))
    xtts.ports[0].ips = [bound]
    reg.observe("local", [xtts])
    reg.reconcile()
    assert bool(reg.services) is placed
    if not placed:
        placed_as = {p.resident: p for p in reg.placements}
        assert "xtts" in placed_as and placed_as["xtts"].reason
        assert "only" in placed_as["xtts"].reason


def test_a_node_moved_into_the_config_cannot_be_forgotten(tmp_path: Path) -> None:
    reg, _ = registry(tmp_path)
    reg.announce("gtx1070", "http://192.0.2.12:9110")
    nodes = {**CONFIG["nodes"], "gtx1070": {"agent_url": "http://192.0.2.12:9110"}}
    again, _ = registry(tmp_path, nodes=nodes)
    again.load()
    assert "gtx1070" not in again.announced  # the config's now; the saved announcement is stale
    assert not again.forget_node("gtx1070") and "gtx1070" in again.config.nodes


@pytest.mark.parametrize("short", ["a", "ab", "abcdef01234", "abcdef01234z"])
def test_short_or_malformed_ids_match_no_other_container(short: str) -> None:
    full = "abcdef012345" + "0" * 52
    assert not _same_id(short, full) and not _same_id(full, short)
    assert _same_id(full[:12], full) and _same_id(full, full[:12]) and not _same_id("", "")
    reg, _ = registry()
    reg.register(ECHO, token="one", container_id=full)
    reg.register(ECHO, token="two", container_id="f" * 64)
    # The instance renewed last, not one whose id merely begins the same.
    assert reg.tenants["argus-echo"].token_for(short) == reg.tenants["argus-echo"].token_for()


def test_a_changed_admin_token_is_a_change() -> None:
    reg, _ = registry()
    assert reg.register(ECHO)
    assert not reg.register(ECHO)
    assert reg.register(ECHO, token="t\u00f6ken") and not reg.register(ECHO, token="t\u00f6ken")
    assert reg.register(ECHO, token="other")
    # A renewal that carries no token keeps the stored one: only a purge clears it.
    assert not reg.register(ECHO)
    assert reg.tenants["argus-echo"].token_for() == "other"


def test_a_lapsed_announced_node_gets_no_admin_token() -> None:
    reg, clock = registry(services=[], registration_ttl_s=300)
    assert reg.announce("gtx1070", "http://192.0.2.12:9110") == "added"
    assert reg.approve_node("gtx1070", "http://192.0.2.12:9110")
    reg.register(ECHO, token="echo-admin")
    reg.observe("gtx1070", [entry("argus-echo-xtts", (8141, 8141))])
    reg.reconcile()
    xtts = next(s for s in reg.services if s.id == "xtts")
    assert xtts.node == "gtx1070" and xtts.headers() == {"Authorization": "Bearer echo-admin"}
    # The agent stops renewing; the tenant keeps renewing. The token is withheld from that host.
    clock.now += timedelta(seconds=301)
    reg.register(ECHO, token="echo-admin")
    reg.reconcile()
    assert reg.node_lapsed("gtx1070") and xtts.headers() == {}
    assert next(n for n in reg.describe_nodes() if n["name"] == "gtx1070")["lapsed"]
    assert not reg.node_lapsed("rtx4060")  # configured nodes never lapse
    # It announces again: the token comes back.
    assert reg.announce("gtx1070", "http://192.0.2.12:9110") == "renewed"
    reg.reconcile()
    assert xtts.headers() == {"Authorization": "Bearer echo-admin"}


def test_an_announced_node_cannot_be_moved_to_another_agent_url() -> None:
    """The agent token is shared, so a second announcement under a node's name is not proof it is the same agent:
    taking it would send that node's services, and their admin tokens, to the new address. A lapse (an agent restart, a
    partition) does not free the name either: only an operator's forget does (ADR-0012)."""
    reg, clock = registry(services=[], registration_ttl_s=300)
    assert reg.announce("gtx1070", "http://192.0.2.12:9110") == "added"
    assert reg.approve_node("gtx1070", "http://192.0.2.12:9110")
    reg.register(ECHO, token="echo-admin")
    reg.observe("gtx1070", [entry("argus-echo-xtts", (8141, 8141))])
    reg.reconcile()
    xtts = next(s for s in reg.services if s.id == "xtts")

    clock.now += timedelta(seconds=200)
    with pytest.raises(NodeConflict, match="DELETE /nodes/gtx1070"):
        reg.announce("gtx1070", "http://198.51.100.7:9110")
    reg.reconcile()
    assert reg.config.nodes["gtx1070"].agent_url == "http://192.0.2.12:9110"
    assert xtts.base_url == "http://192.0.2.12:8141" and xtts.headers() == {"Authorization": "Bearer echo-admin"}
    # The refused announcement renewed nothing: the node still lapses on its own agent's clock.
    clock.now += timedelta(seconds=101)
    assert reg.node_lapsed("gtx1070")
    # Lapsed, the name is still held: another host with the agent token cannot take it, or the admin token with it.
    with pytest.raises(NodeConflict):
        reg.announce("gtx1070", "http://198.51.100.7:9110")
    reg.reconcile()
    assert reg.config.nodes["gtx1070"].agent_url == "http://192.0.2.12:9110"
    assert xtts.headers() == {}  # lapsed: no token for anybody until its own agent is back
    # Its own agent coming back renews it, and the token follows to the address it always had.
    assert reg.announce("gtx1070", "http://192.0.2.12:9110") == "renewed"
    reg.reconcile()
    assert xtts.headers() == {"Authorization": "Bearer echo-admin"}
    # A host that really moved is forgotten by an operator first.
    assert reg.forget_node("gtx1070")
    assert reg.announce("gtx1070", "http://198.51.100.7:9110") == "added"
    with pytest.raises(NodeConflict):
        reg.announce("gtx1070", "http://192.0.2.12:9110")
    # The same agent may still say its GPU index changed.
    assert reg.announce("gtx1070", "http://198.51.100.7:9110", gpu=1) == "changed"


def test_an_announced_node_gets_no_admin_token_until_an_operator_approves_it(tmp_path: Path) -> None:
    """ADR-0021: the agent token is shared and an inventory is the agent's own word, so a node that names a tenant's
    container gets that tenant's admin token only once an operator approved it, at the address they saw."""
    here = "http://192.0.2.12:9110"
    reg, clock = registry(tmp_path, services=[])
    assert reg.announce("gtx1070", here) == "added"
    reg.register(ECHO, token="echo-admin")
    for node in ("rtx4060", "gtx1070"):
        reg.observe(node, [entry("argus-echo-xtts", (8141, 8141))])

    def sent() -> dict[str, bool]:
        reg.reconcile()
        return {s.node: bool(s.headers()) for s in reg.services}

    def approved() -> bool:
        return next(n for n in reg.describe_nodes() if n["name"] == "gtx1070")["approved"]

    assert sent() == {"rtx4060": True, "gtx1070": False}  # placed and read either way; a configured node needs none
    assert not approved()
    assert reg.announce("gtx1070", here) == "renewed" and reg.announce("gtx1070", here, gpu=1) == "changed"
    assert not sent()["gtx1070"]  # announcing again, however, approves nothing

    with pytest.raises(OperatorConflict, match="192.0.2.12"):
        reg.approve_node("gtx1070", "http://198.51.100.7:9110")  # not the address the operator saw
    assert not sent()["gtx1070"]
    assert reg.approve_node("gtx1070", here + "/") and not reg.approve_node("gtx1070", here)
    assert sent()["gtx1070"] and approved()
    again = Registry(BrokerConfig.model_validate({**CONFIG, "services": []}), state_dir=tmp_path, clock=clock)
    again.load()
    assert again.node_approved("gtx1070")  # saved when approved, not only with the next change

    # It stands over a GPU change and a restart, and ends with the node.
    assert reg.announce("gtx1070", here, gpu=0) == "changed" and sent()["gtx1070"]
    again.load()
    assert again.node_approved("gtx1070")
    assert reg.forget_node("gtx1070") and reg.announce("gtx1070", here) == "added"
    assert not reg.node_approved("gtx1070")
    again.load()
    assert not again.node_approved("gtx1070")


def test_nodes_saved_before_approvals_existed_stay_approved(tmp_path: Path) -> None:
    """An upgrade must not take admin tokens from a fleet that already had them (ADR-0021)."""
    reg, clock = registry(tmp_path)
    reg.announce("gtx1070", "http://192.0.2.12:9110")
    for saved, want in ((None, True), (False, False), ("yes", False)):
        data = json.loads(reg.path.read_text())
        row = data["nodes"]["gtx1070"]
        row.pop("approved") if saved is None else row.update(approved=saved)
        (old := tmp_path / f"{saved}").mkdir()
        (old / "registrations.json").write_text(json.dumps(data))
        again = Registry(BrokerConfig.model_validate(CONFIG), state_dir=old, clock=clock)
        again.load()
        assert again.node_approved("gtx1070") is want


def test_unreadable_registrations_is_moved_aside_before_first_save(tmp_path) -> None:
    """An unreadable registrations.json is preserved under a timestamped backup before the first save replaces it."""
    t = datetime(2026, 12, 25, 1, 2, 3, tzinfo=UTC)
    path = tmp_path / "registrations.json"
    raw = "{corrupt json that held operator state"
    path.write_text(raw)

    reg = Registry(BrokerConfig.model_validate(CONFIG), state_dir=tmp_path, clock=lambda: t)
    with structlog.testing.capture_logs() as logs:
        reg.load()
        assert path.read_text() == raw  # untouched until a save happens
        reg.announce("gtx1070", "http://192.0.2.12:9110")

    backup = tmp_path / "registrations.json.unreadable-20261225T010203Z"
    assert backup.read_text() == raw
    assert "gtx1070" in json.loads(path.read_text())["nodes"]
    backed_up = [entry for entry in logs if entry["event"] == "registrations_backed_up"]
    assert len(backed_up) == 1 and backed_up[0]["backup"] == str(backup)


@pytest.mark.parametrize(
    "data",
    [
        [],
        "text",
        {"tenants": [1]},
        {"nodes": "x"},
        {"operator": ["x"]},
        {"operator": {"nodes": [1], "services": 3}},
    ],
)
def test_registrations_of_the_wrong_shape_neither_stop_the_broker_nor_are_lost(tmp_path, data) -> None:
    path = tmp_path / "registrations.json"
    path.write_text(json.dumps(data))
    reg = Registry(BrokerConfig.model_validate(CONFIG), state_dir=tmp_path)
    with structlog.testing.capture_logs() as logs:
        reg.load()
        reg.announce("gtx1070", "http://192.0.2.12:9110")
    assert "registrations_unreadable" in {entry["event"] for entry in logs}
    backups = [p for p in tmp_path.iterdir() if ".unreadable-" in p.name]
    assert [json.loads(p.read_text()) for p in backups] == [data]
    assert "gtx1070" in json.loads(path.read_text())["nodes"]


def test_a_saved_row_of_the_wrong_shape_is_skipped_and_the_others_kept(tmp_path) -> None:
    clock = lambda: datetime(2026, 12, 25, tzinfo=UTC)  # noqa: E731
    reg = Registry(BrokerConfig.model_validate(CONFIG), state_dir=tmp_path, clock=clock)
    reg.announce("gtx1070", "http://192.0.2.12:9110")
    path = tmp_path / "registrations.json"
    data = json.loads(path.read_text())
    data["nodes"] = {"bad": "text", **data["nodes"]}
    data["tenants"] = {"bad": "text"}
    data["operator"] = {"nodes": {"bad": 3}, "services": {"bad": [1]}}
    path.write_text(json.dumps(data))
    again = Registry(BrokerConfig.model_validate(CONFIG), state_dir=tmp_path, clock=clock)
    with structlog.testing.capture_logs() as logs:
        again.load()
    assert list(again.announced) == ["gtx1070"] and "bad" not in again.operator_nodes
    assert len([entry for entry in logs if entry["event"].endswith("_skipped")]) == 4, logs


@pytest.mark.parametrize(
    "bad",
    [
        {"poll_s": 0},
        {"poll_s": -1},
        {"poll_s": float("nan")},
        {"poll_s": float("inf")},
        {"agent_timeout_s": 0},
        {"registration_ttl_s": float("inf")},
        {"registration_ttl_s": 1e12},
    ],
)
def test_a_time_the_broker_cannot_run_on_is_refused_at_start(bad) -> None:
    with pytest.raises(ValidationError, match=next(iter(bad))):
        BrokerConfig.model_validate(CONFIG | bad)


def test_only_the_operator_token_approves_a_node(api, monkeypatch) -> None:
    client, broker = api
    url, body = "/operator/nodes/gtx1070/approve", {"agent_url": "http://192.0.2.12:9110"}
    assert client.post(url, json=body, headers=OPERATOR).status_code == 404  # nothing announced yet
    r = client.post("/nodes", json={"name": "gtx1070", **body}, headers={"Authorization": f"Bearer {AGENT}"})
    assert r.status_code == 200
    for token in (CALLER, AGENT):
        assert client.post(url, json=body, headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert client.post(url, json={}, headers=OPERATOR).status_code == 422  # it has to say which address
    r = client.post(url, json={"agent_url": "http://198.51.100.7:9110"}, headers=OPERATOR)
    assert r.status_code == 409 and not broker.registry.node_approved("gtx1070")
    r = client.post("/operator/nodes/rtx4060/approve", json=body, headers=OPERATOR)
    assert r.status_code == 409  # configured: nothing to approve
    broker.registry.register(ECHO, token="echo-admin")
    broker.registry.observe("gtx1070", [entry("argus-echo-xtts", (8141, 8141))])
    broker.reconcile()
    xtts = next(s for s in broker.registry.services if s.node == "gtx1070" and s.resident == "xtts")
    assert xtts.headers() == {}
    assert client.post(url, json=body, headers=OPERATOR).json()["changed"] is True
    assert xtts.headers() == {"Authorization": "Bearer echo-admin"}  # at once, not at the next poll
    assert client.post(url, json=body, headers=OPERATOR).json()["changed"] is False
    assert {n["name"]: n["approved"] for n in client.get("/registry", headers=OPERATOR).json()["nodes"]}["gtx1070"]
    monkeypatch.delenv("VRAMSTOKER_OPERATOR_TOKEN")
    assert client.post(url, json=body, headers=OPERATOR).status_code == 403


@pytest.mark.parametrize("url", ["http://192.0.2.12\n.example:9110", "http://192.0.2.12 .example:9110"])
def test_an_agent_url_an_operator_could_misread_is_refused(url: str) -> None:
    reg, _ = registry()
    with pytest.raises(RegistrationError, match="spaces or control"):
        reg.announce("gtx1070", url)


def test_a_lapsed_node_at_another_url_is_a_409_and_shows_on_the_registry(api) -> None:
    """ADR-0012 on the route: a lapse does not free the name, and /registry says what was refused until a forget."""
    client, broker = api
    agent = {"Authorization": f"Bearer {AGENT}"}
    start = broker.registry.clock()
    broker.registry.clock = lambda: start
    body = {"name": "gtx1070", "agent_url": "http://192.0.2.12:9110"}
    assert client.post("/nodes", json=body, headers=agent).json()["status"] == "added"
    assert (
        next(n for n in client.get("/registry", headers=OPERATOR).json()["nodes"] if n["name"] == "gtx1070")["refused"]
        is None
    )

    later = start + timedelta(seconds=broker.config.registration_ttl_s + 1)
    broker.registry.clock = lambda: later
    moved = {"name": "gtx1070", "agent_url": "http://198.51.100.7:9110"}
    for _ in range(2):
        r = client.post("/nodes", json=moved, headers=agent)
        assert r.status_code == 409 and "DELETE /nodes/gtx1070" in r.json()["detail"]
    assert broker.config.nodes["gtx1070"].agent_url == "http://192.0.2.12:9110"
    node = next(n for n in client.get("/registry", headers=OPERATOR).json()["nodes"] if n["name"] == "gtx1070")
    assert node["lapsed"] and node["agent_url"] == "http://192.0.2.12:9110"
    assert node["refused"]["agent_url"] == "http://198.51.100.7:9110" and node["refused"]["count"] == 2
    assert datetime.fromisoformat(node["refused"]["at"]) == later

    assert client.delete("/nodes/gtx1070", headers=OPERATOR).status_code == 200
    assert client.post("/nodes", json=moved, headers=agent).json()["status"] == "added"
    node = next(n for n in client.get("/registry", headers=OPERATOR).json()["nodes"] if n["name"] == "gtx1070")
    assert node["refused"] is None and not node["lapsed"]


@pytest.mark.parametrize("agent_up", [True, False])
async def test_a_node_forgotten_mid_poll_stays_forgotten(agent_up: bool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "192.0.2.12":
            if broker.registry.forget_node("gtx1070"):  # while its snapshot is on the way
                broker.reconcile()
            if not agent_up:
                return httpx.Response(503)
        return agents(request)

    broker = Broker(
        BrokerConfig.model_validate(CONFIG), client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    broker.registry.announce("gtx1070", "http://192.0.2.12:9110")
    broker.reconcile()
    await broker.poll_once()
    assert set(broker.nodes) == {"rtx3090", "rtx4060"} and broker.polls == 1
    assert broker.nodes["rtx4060"].reachable
    assert "gtx1070" not in broker.registry.inventory and "gtx1070" not in broker._last_seen


async def test_a_forgotten_nodes_state_is_not_inherited() -> None:
    broker = Broker(
        BrokerConfig.model_validate(CONFIG), client=httpx.AsyncClient(transport=httpx.MockTransport(agents))
    )
    broker.registry.announce("gtx1070", "http://192.0.2.12:9110")
    await broker.poll_once()
    broker._crowded["gtx1070"] = {"svc"}
    assert "gtx1070" in broker._last_seen
    broker.registry.forget_node("gtx1070")
    broker.reconcile()
    assert "gtx1070" not in broker._crowded and "gtx1070" not in broker._last_seen


async def test_a_forgotten_nodes_residents_leave_no_ledger_behind() -> None:
    """A host announced again under a forgotten name may be another machine: the old one's peaks must not judge its
    room, an old warning must not stay silenced, and residency must not rewarm a stop it never made."""
    broker = Broker(
        BrokerConfig.model_validate(CONFIG), client=httpx.AsyncClient(transport=httpx.MockTransport(agents))
    )
    broker.registry.announce("gtx1070", "http://192.0.2.12:9110")
    broker.registry.register(ECHO, token="echo-admin")
    broker.registry.observe("gtx1070", [entry("argus-echo-xtts", (8141, 8141))])
    broker.reconcile()
    assert any(s.id == "xtts" and s.node == "gtx1070" for s in broker.config.services)
    broker.peaks |= {"gtx1070/xtts": 7000, "rtx3090/echo-xtts": 2000}
    broker.residuals |= {"gtx1070/ollama/qwen3:8b": 300, "rtx3090/echo-xtts": 200}
    broker._over_warm |= {"gtx1070/xtts", "rtx3090/echo-xtts"}
    broker.stopped |= {"xtts": "L1", "echo-xtts": "L2"}

    broker.registry.forget_node("gtx1070")
    broker.reconcile()
    assert broker.peaks == {"rtx3090/echo-xtts": 2000}
    assert broker.residuals == {"rtx3090/echo-xtts": 200}
    assert broker._over_warm == {"rtx3090/echo-xtts"}
    assert broker.stopped == {"echo-xtts": "L2"}  # the other node's service keeps its rewarm

    # Announced again under the forgotten name before the next reconcile, with a resident of its own: the new host
    # inherits none of the old ledger, and residency has no stop of its own to rewarm.
    broker.registry.announce("gtx1070", "http://192.0.2.12:9110")
    broker.registry.observe("gtx1070", [entry("argus-echo-xtts", (8141, 8141))])
    broker.reconcile()
    broker.peaks |= {"gtx1070/xtts": 7000}
    broker.residuals |= {"gtx1070/ollama/qwen3:8b": 300}
    broker._over_warm |= {"gtx1070/xtts"}
    broker.stopped |= {"xtts": "L3"}
    broker.registry.forget_node("gtx1070")
    broker.registry.announce("gtx1070", "http://192.0.2.12:9110")
    broker.registry.observe("gtx1070", [entry("argus-echo-xtts", (8141, 8141))])
    broker.reconcile()
    assert any(s.id == "xtts" and s.node == "gtx1070" for s in broker.config.services)
    assert broker.peaks == {"rtx3090/echo-xtts": 2000}
    assert broker.residuals == {"rtx3090/echo-xtts": 200}
    assert broker._over_warm == {"rtx3090/echo-xtts"}
    assert broker.stopped == {"echo-xtts": "L2"}


async def test_refreshing_a_forgotten_node_is_a_clean_not_found() -> None:
    broker = Broker(
        BrokerConfig.model_validate(CONFIG), client=httpx.AsyncClient(transport=httpx.MockTransport(agents))
    )
    broker.registry.announce("gtx1070", "http://192.0.2.12:9110")
    broker.reconcile()
    await broker.refresh("gtx1070")
    broker.registry.forget_node("gtx1070")  # between the action resolving the node and its refresh
    broker.reconcile()
    with pytest.raises(LookupError, match="no node 'gtx1070': it was forgotten"):
        await broker.refresh("gtx1070")
    assert "gtx1070" not in broker.nodes


def test_loopback_publish_returns_none_when_port_is_not_published_over_tcp() -> None:
    unpublished = ContainerEntry(id="a" * 12, name="svc", running=True, ports=[])
    udp_only = ContainerEntry(
        id="b" * 12,
        name="svc",
        running=True,
        ports=[PortMap(private=8080, public=8080, proto="udp", ips=["127.0.0.1"])],
    )
    other_tcp = ContainerEntry(
        id="c" * 12,
        name="svc",
        running=True,
        ports=[PortMap(private=9090, public=9090, proto="tcp", ips=["127.0.0.1"])],
    )
    lan_tcp = ContainerEntry(
        id="d" * 12, name="svc", running=True, ports=[PortMap(private=8080, public=8080, proto="tcp", ips=["0.0.0.0"])]
    )
    loopback_port = PortMap(private=8080, public=8080, proto="tcp", ips=["127.0.0.1"])
    loopback_tcp = ContainerEntry(id="e" * 12, name="svc", running=True, ports=[loopback_port])

    assert loopback_publish(unpublished, 8080) is None
    assert loopback_publish(udp_only, 8080) is None
    assert loopback_publish(other_tcp, 8080) is None
    assert loopback_publish(lan_tcp, 8080) is None
    assert loopback_publish(loopback_tcp, 8080) == loopback_port


def test_loopback_publish_checks_all_matching_tcp_bindings() -> None:
    mixed = ContainerEntry(
        id="f" * 12,
        name="svc",
        running=True,
        ports=[
            PortMap(private=8080, public=8080, proto="tcp", ips=["127.0.0.1"]),
            PortMap(private=8080, public=8080, proto="tcp", ips=["0.0.0.0"]),
        ],
    )
    assert loopback_publish(mixed, 8080) is None


def test_grandfathered_resident_cannot_be_auto_approved_on_a_second_node() -> None:
    from vramstoker.broker.registry import Grandfathered, Registration

    resident = ECHO.residents[0]
    reg = Registration(manifest=ECHO, registered_at=T0)
    old = Grandfathered(
        until=T0 + timedelta(hours=1),
        residents=[resident.model_dump_json()],
        node=ECHO.node,
        containers=["a" * 64],
    )
    assert old.covers(reg, resident, "rtx3090", "a" * 64) is True
    old.done.append(f"{resident.name}@rtx3090")
    assert old.covers(reg, resident, "rtx3090", "a" * 64) is False
    assert old.covers(reg, resident, "rtx4060", "a" * 64) is False


def test_operator_node_admin_token_waits_for_agent_announcement_after_url_change(api) -> None:
    """An operator node whose agent_url is new or changed must not receive tenant admin tokens until its agent
    announces from that URL."""
    client, broker = api
    old_url, new_url = "http://192.0.2.20:9110", "http://192.0.2.99:9110"
    assert client.put("/operator/nodes/lab", json={"agent_url": old_url}, headers=OPERATOR).status_code == 200

    # Host-process resident (no container): placed directly onto the operator node by port without container inventory.
    host_manifest = {
        "tenant": "hostapp",
        "node": "lab",
        "residents": [
            {
                "name": "worker",
                "adapter": "argus-http",
                "port": 8150,
                "admin_auth": True,
                "vram_mb": 1000,
            }
        ],
    }
    r = client.post(
        "/tenants",
        json=host_manifest,
        headers={"Authorization": f"Bearer {CALLER}", "X-Argus-Admin-Token": "hostapp-secret"},
    )
    assert r.status_code == 200

    def placed_svc():
        return next((s for s in broker.registry.services if s.tenant == "hostapp" and s.node == "lab"), None)

    # Before any agent announces from old_url, the host-process resident must not be placed or receive the token.
    assert placed_svc() is None

    # Once the agent announces from old_url, the operator node is verified, placed, and receives the admin token.
    r = client.post("/nodes", json={"name": "lab", "agent_url": old_url}, headers={"Authorization": f"Bearer {AGENT}"})
    assert r.status_code == 200
    svc = placed_svc()
    assert svc is not None and svc.headers() == {"Authorization": "Bearer hostapp-secret"}

    # Changing the operator node's URL clears verification; the resident must be unplaced so the token never leaves.
    assert client.put("/operator/nodes/lab", json={"agent_url": new_url}, headers=OPERATOR).status_code == 200
    assert placed_svc() is None

    # Announcing from the new URL re-verifies the node and restores placement and the admin token.
    r = client.post("/nodes", json={"name": "lab", "agent_url": new_url}, headers={"Authorization": f"Bearer {AGENT}"})
    assert r.status_code == 200
    svc = placed_svc()
    assert svc is not None and svc.headers() == {"Authorization": "Bearer hostapp-secret"}
