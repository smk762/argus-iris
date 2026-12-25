"""A tenant's services get no request until an operator approves where they are and which paths they use (ADR-0025),
and the routes that describe the install need a token (ADR-0024)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from argus_cortex.gpu_wire import TenantManifest
from fastapi.testclient import TestClient

from vramstoker import agent_read
from vramstoker.broker.config import BrokerConfig
from vramstoker.broker.state import Broker
from vramstoker.server.app import create_app

CALLER = {"Authorization": "Bearer caller-tok"}
OP = {"Authorization": "Bearer op-tok"}
CONFIG = {"nodes": {"gpu0": {"agent_url": "http://192.0.2.10:9110"}}}
SNAPSHOT = {"node": "gpu0", "taken_at": "2026-12-20T00:00:00Z", "agent_version": "t", "gpus": [], "processes": []}
ADMIN_READS = ("/config", "/policy", "/registry", "/tenants")


def manifest(warm_path: str = "/admin/shutdown") -> dict:
    resident = {"name": "r", "adapter": "argus-http", "port": 8000, "warm_path": warm_path}
    return {"tenant": "x", "node": "gpu0", "residents": [resident]}


@pytest.fixture
def env(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "caller-tok")
    monkeypatch.setenv("VRAMSTOKER_OPERATOR_TOKEN", "op-tok")
    monkeypatch.setenv("VRAMSTOKER_AGENT_TOKEN", "agent-tok")
    monkeypatch.delenv("VRAMSTOKER_AGENT_READ_TOKEN", raising=False)
    monkeypatch.setenv("VRAMSTOKER_STATE_DIR", str(tmp_path))
    return tmp_path


def make(seen: list[httpx.Request]) -> Broker:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/snapshot":
            return httpx.Response(200, json=SNAPSHOT)
        return httpx.Response(200, json={"loaded": False, "model_state": "unloaded", "busy": False})

    return Broker(BrokerConfig.model_validate(CONFIG), client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def to_service(seen: list[httpx.Request]) -> list[tuple[str, str]]:
    return [(r.method, r.url.path) for r in seen if r.url.port == 8000]


def approvals(client: TestClient) -> list[str]:
    tenant = client.get("/registry", headers=OP).json()["tenants"][0]
    return [p["approval"] for p in tenant["placements"]]


def approve(client: TestClient, ids: list[str], headers: dict = OP) -> httpx.Response:
    return client.post("/operator/tenants/x/approve", json={"approvals": ids}, headers=headers)


def test_nothing_is_sent_to_a_service_until_an_operator_approves_it(env) -> None:
    seen: list[httpx.Request] = []
    broker = make(seen)
    with TestClient(create_app(broker=broker, poll=False)) as client:
        placed = client.post("/tenants", json=manifest(), headers=CALLER).json()["placements"]
        assert [p["approved"] for p in placed] == [False]
        client.portal.call(broker.poll_once)
        r = client.post("/services/r/warm?force=true", headers=CALLER)
        assert r.status_code == 409 and "operator to approve" in r.json()["detail"]
        assert to_service(seen) == []

        ids = approvals(client)
        assert approve(client, ids, CALLER).status_code == 401  # the caller cannot approve itself
        assert approve(client, ["0" * 16]).status_code == 409
        assert approve(client, ids).json()["changed"] is True
        assert approve(client, ids).json()["changed"] is False
        client.portal.call(broker.poll_once)
        assert client.post("/services/r/warm?force=true", headers=CALLER).status_code == 200
        assert ("POST", "/admin/shutdown") in to_service(seen)

        # Another path is another approval: what was allowed does not carry over.
        seen.clear()
        client.post("/tenants", json=manifest("/admin/delete"), headers=CALLER)
        client.portal.call(broker.poll_once)
        assert client.post("/services/r/warm?force=true", headers=CALLER).status_code == 409
        assert to_service(seen) == []
        assert approve(client, ids).status_code == 409  # what the operator saw is gone
        # Going back to what was approved needs no second click.
        client.post("/tenants", json=manifest(), headers=CALLER)
        assert [s["approved"] for s in client.get("/services").json()] == [True]

        client.delete("/tenants/x?purge=true", headers=CALLER)
        client.post("/tenants", json=manifest(), headers=CALLER)
        assert [s["approved"] for s in client.get("/services").json()] == [False]


def test_an_approval_survives_a_restart_and_an_upgrade_keeps_what_was_working(env) -> None:
    with TestClient(create_app(broker=make([]), poll=False)) as client:
        client.post("/tenants", json=manifest(), headers=CALLER)
        approve(client, approvals(client))
    assert make([]).registry.services[0].approved

    state = env / "registrations.json"
    data = json.loads(state.read_text())
    del data["tenants"]["x"]["approvals"], data["tenants"]["x"]["grandfathered"]  # as an older broker saved it
    state.write_text(json.dumps(data))
    upgraded = make([])
    assert upgraded.registry.services[0].approved
    assert make([]).registry.services[0].approved  # and after a second restart

    upgraded.registry.register(TenantManifest.model_validate(manifest("/admin/delete")))
    upgraded.reconcile()
    assert not upgraded.registry.services[0].approved  # only what was saved then is taken as read


def test_admin_reads_need_the_caller_or_operator_token(env, monkeypatch) -> None:
    with TestClient(create_app(broker=make([]), poll=False)) as client:
        for path in ADMIN_READS:
            assert client.get(path).status_code == 401, path
            assert client.get(path, headers={"Authorization": "Bearer nope"}).status_code == 401, path
            assert client.get(path, headers=CALLER).status_code == 200, path
            assert client.get(path, headers=OP).status_code == 200, path
        for path in ("/health", "/nodes", "/leases", "/services", "/directory", "/metrics"):
            assert client.get(path).status_code == 200, path
        monkeypatch.delenv("ARGUS_GPU_BROKER_TOKEN")
        monkeypatch.delenv("VRAMSTOKER_OPERATOR_TOKEN")
        for path in ADMIN_READS:
            assert client.get(path, headers=CALLER).status_code == 403, path


def test_the_broker_reads_agents_with_the_read_token_never_the_agent_token(env, monkeypatch) -> None:
    async def sent() -> str | None:
        seen: list[httpx.Request] = []
        broker = make(seen)
        await broker.poll_once()
        await broker.aclose()
        return next(r for r in seen if r.url.path == "/snapshot").headers.get("authorization")

    assert asyncio.run(sent()) == f"Bearer {agent_read.read_token('agent-tok')}"
    monkeypatch.delenv("VRAMSTOKER_AGENT_TOKEN")
    assert asyncio.run(sent()) is None
    monkeypatch.setenv("VRAMSTOKER_AGENT_READ_TOKEN", "given")  # the staging broker's
    assert asyncio.run(sent()) == "Bearer given"


def test_the_staging_deploy_derives_the_same_read_token() -> None:
    script = (Path(__file__).parents[1] / "scripts/deploy/deploy-broker.sh").read_text()
    code = script.split("VRAMSTOKER_AGENT_READ_TOKEN=$(python3 -c '", 1)[1].split("')\n", 1)[0]
    out = subprocess.run(
        [sys.executable, "-c", code],
        env={"VRAMSTOKER_AGENT_TOKEN": "agent-tok"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == agent_read.read_token("agent-tok")


def test_the_registry_shows_everything_an_approval_covers(env) -> None:
    broker = make([])
    with TestClient(create_app(broker=broker, poll=False)) as client:
        client.post("/tenants", json=manifest(), headers=CALLER)
        before = client.get("/registry", headers=OP).json()["tenants"][0]["placements"][0]
        asks_token = manifest()
        asks_token["residents"][0]["admin_auth"] = True
        client.post("/tenants", json=asks_token, headers=CALLER)
        after = client.get("/registry", headers=OP).json()["tenants"][0]["placements"][0]
        assert before["approval"] != after["approval"]
        assert (before["target"]["admin_auth"], after["target"]["admin_auth"]) == (False, True)
        assert after["target"]["warm_path"] == "/admin/shutdown"

        hidden = client.post("/tenants", json=manifest("/admin/\u202estatus"), headers=CALLER).json()["placements"]
        assert "printable ASCII" in hidden[0]["reason"] and "approval" not in hidden[0]

        # A space would let a base_url's path pass for the rest of the row the operator reads.
        forged = manifest()
        forged["residents"][0]["base_url"] = "http://x:8000/ takes leases for r"
        spaced = client.post("/tenants", json=forged, headers=CALLER).json()["placements"]
        assert "spaces" in spaced[0]["reason"] and "approval" not in spaced[0]
        assert len(before["approval"]) == 64  # a whole SHA-256: a shortened one can be collided by the registrant


def test_an_unapproved_service_gets_no_lease_placed_on_it(env) -> None:
    broker = make([])
    with TestClient(create_app(broker=broker, poll=False)) as client:
        client.post("/tenants", json=manifest(), headers=CALLER)
        lease = {"tenant": "y", "target": "argus-http", "vram_mb": 100}
        r = client.post("/leases", json=lease, headers=CALLER).json()
        assert r["base_url"] is None and r["node"] is None
        approve(client, approvals(client))
        assert client.post("/leases", json=lease, headers=CALLER).json()["base_url"] == "http://192.0.2.10:8000"


def test_a_caller_cannot_move_a_grandfathered_approval(env) -> None:
    config = {"nodes": {**CONFIG["nodes"], "gpu1": {"agent_url": "http://192.0.2.11:9110"}}}
    CONFIG_TWO = BrokerConfig.model_validate(config)
    first = Broker(CONFIG_TWO)
    first.registry.register(TenantManifest.model_validate(manifest()))
    state = env / "registrations.json"
    data = json.loads(state.read_text())
    del data["tenants"]["x"]["approvals"], data["tenants"]["x"]["grandfathered"]
    state.write_text(json.dumps(data))

    upgraded = Broker(BrokerConfig.model_validate(config))
    assert upgraded.registry.services[0].approved
    upgraded.registry.register(TenantManifest.model_validate({**manifest(), "node": "gpu1"}))
    upgraded.reconcile()
    assert [(s.node, s.approved) for s in upgraded.registry.services] == [("gpu1", False)]


def test_an_approval_covers_the_lease_targets_a_resident_claims(env) -> None:
    """A manifest that keeps its address and paths but claims another service's leases needs approving again (#238)."""
    claiming = manifest()
    claiming["residents"][0]["target"] = "comfyui:flux"
    lease = {"tenant": "y", "target": "comfyui", "vram_mb": 100}
    with TestClient(create_app(broker=make([]), poll=False)) as client:
        client.post("/tenants", json=manifest(), headers=CALLER)
        seen_before = approvals(client)
        approve(client, seen_before)

        placed = client.post("/tenants", json=claiming, headers=CALLER).json()["placements"][0]
        assert placed["approved"] is False
        assert placed["target"]["lease_targets"] == ["argus-http", "comfyui", "r"]
        assert client.post("/leases", json=lease, headers=CALLER).json()["base_url"] is None
        assert approve(client, seen_before).status_code == 409

        approve(client, approvals(client))
        assert client.post("/leases", json=lease, headers=CALLER).json()["base_url"] == "http://192.0.2.10:8000"

        # Only the service half of a target claims leases: another model of it is not another approval.
        claiming["residents"][0]["target"] = "comfyui:sdxl"
        assert client.post("/tenants", json=claiming, headers=CALLER).json()["placements"][0]["approved"] is True


def test_a_grandfathered_resident_found_by_container_id_is_not_approved_without_that_container(env) -> None:
    """A resident that names no container was placed in the registrant's own container: until an inventory shows it, the
    placement vramstoker makes (a host process on the manifest's node) is not the one the saved registration had."""
    first = Broker(BrokerConfig.model_validate(CONFIG))
    first.registry.register(TenantManifest.model_validate(manifest()), container_id="a" * 64)
    state = env / "registrations.json"
    data = json.loads(state.read_text())
    del data["tenants"]["x"]["approvals"], data["tenants"]["x"]["grandfathered"]
    state.write_text(json.dumps(data))

    upgraded = Broker(BrokerConfig.model_validate(CONFIG))  # no inventory yet: no container identity known
    assert [s.approved for s in upgraded.registry.services] == [False]


def test_a_grandfathered_registration_keeps_only_the_lease_targets_it_was_saved_with(env) -> None:
    saved = manifest()
    saved["residents"][0]["target"] = "xtts"
    make([]).registry.register(TenantManifest.model_validate(saved))
    state = env / "registrations.json"
    data = json.loads(state.read_text())
    del data["tenants"]["x"]["approvals"], data["tenants"]["x"]["grandfathered"]
    before_approvals = json.dumps(data)

    state.write_text(before_approvals)
    assert make([]).registry.services[0].approved

    state.write_text(before_approvals)
    CONFIG_LATER = {**CONFIG, "nodes": {}}  # the node is not there yet, so nothing is placed before the target changes
    upgraded = Broker(BrokerConfig.model_validate(CONFIG_LATER))
    claiming = manifest()
    claiming["residents"][0]["target"] = "comfyui:x"
    upgraded.registry.register(TenantManifest.model_validate(claiming))
    upgraded.registry.announce("gpu0", "http://192.0.2.10:9110")
    upgraded.reconcile()
    assert [s.approved for s in upgraded.registry.services] == [False]
