"""The read surface outside clients rely on (ADR-0016): its committed schema, its version, and the routes behind it."""

from __future__ import annotations

from pathlib import Path

import pytest
from argus_cortex.gpu_wire import LeaseRelease, LeaseRequest
from fastapi.testclient import TestClient
from pydantic import TypeAdapter
from test_broker import CONFIG, network

from argus_iris.broker.config import BrokerConfig
from argus_iris.broker.state import Broker
from argus_iris.read_surface import (
    READ_SCHEMA_FILE,
    READ_SURFACE_VERSION,
    ReadEvents,
    ReadSurface,
    StreamReady,
    read_surface_schema,
)
from argus_iris.server.app import create_app, event_stream

ROOT = Path(__file__).resolve().parents[1]
LEASE = {"tenant": "agent-composer", "target": "ollama:qwen3:8b", "vram_mb": 100}


def test_committed_schema_is_current() -> None:
    committed = (ROOT / READ_SCHEMA_FILE).read_text(encoding="utf-8")
    assert committed == read_surface_schema(), f"{READ_SCHEMA_FILE} is stale: run make schema"


def test_the_surface_description_names_events_as_the_one_stream_not_a_plain_get() -> None:
    """``events`` is itself a ``GET`` route (``GET /events``, Server-Sent Events), so the description must name it as the
    exception to the rule that the other fields are plain ``GET`` routes, not claim it is no route at all."""
    doc = " ".join(ReadSurface.__doc__.split())
    assert "``events`` is ``GET /events``" in doc
    assert "but ``read_surface_version`` and ``events`` is" not in doc


def test_every_route_answers_what_the_surface_promises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each field of ReadSurface is a GET route whose reply validates as the field's type, on a broker with nodes,
    residents, services, a granted lease and a queued one."""
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
    config = BrokerConfig.model_validate({**CONFIG, "admission": "enforce"})
    broker = Broker(config, client=network())
    with TestClient(create_app(broker=broker, poll=False), headers={"Authorization": "Bearer tok"}) as client:
        client.portal.call(broker.poll_once)
        assert client.post("/leases", json=LEASE).json()["state"] == "granted"
        assert client.post("/leases", json={**LEASE, "vram_mb": 5000}).json()["state"] == "queued"

        health = client.get("/health").json()
        assert health["wire"]["read_surface_version"] == READ_SURFACE_VERSION

        seen = {}
        for name, field in ReadSurface.model_fields.items():
            if name in ("read_surface_version", "events"):
                continue
            reply = client.get(f"/{name}")
            assert reply.status_code == 200, name
            seen[name] = TypeAdapter(field.annotation).validate_python(reply.json())
        assert seen["health"].mode == "admission" and seen["health"].agents == {"rtx3090": True, "rtx4060": True}
        assert {n.name for n in seen["nodes"]} == set(CONFIG["nodes"])
        assert seen["residents"] and all(r.node in CONFIG["nodes"] for r in seen["residents"])
        assert {s.id for s in seen["services"]} == {s["id"] for s in CONFIG["services"]}
        assert all(s.origin == "config" for s in seen["services"])
        assert [r.state for r in seen["leases"]] == ["granted", "queued"]
        assert [r.state for r in seen["queue"]] == ["queued"]
        one = client.get("/nodes/rtx3090").json()
        assert one == next(n for n in client.get("/nodes").json() if n["name"] == "rtx3090")


async def test_the_stream_replays_then_says_ready_and_sends_only_promised_kinds() -> None:
    broker = Broker(BrokerConfig.model_validate(CONFIG), client=network())
    await broker.poll_once()
    held = broker.leases.request(LeaseRequest(**LEASE))

    async def connected() -> bool:
        return False

    stream = event_stream(broker, StreamReady(mode="observe-only", report_only=False), connected)
    seen: list[tuple[str, str]] = []

    async def read(n: int) -> None:
        for _ in range(n):
            name, data = (await anext(stream)).strip().split("\n")
            kind = name.removeprefix("event: ")
            assert kind in ReadEvents.model_fields, kind
            TypeAdapter(ReadEvents.model_fields[kind].annotation).validate_json(data.removeprefix("data: "))
            seen.append((kind, data))

    try:
        await read(4)  # the replay: both nodes, the active lease, then ready
        assert [k for k, _ in seen] == ["node", "node", "lease", "ready"]
        assert f'"read_surface_version":"{READ_SURFACE_VERSION}"' in seen[-1][1]
        broker.leases.release(held.lease_id, LeaseRelease())
        await read(1)
        assert seen[-1][0] == "lease" and '"state":"released"' in seen[-1][1]
    finally:
        await stream.aclose()
    assert {k for k, _ in seen} == set(ReadEvents.model_fields)


def test_a_client_can_check_a_caller_token_without_changing_anything(monkeypatch: pytest.MonkeyPatch) -> None:
    broker = Broker(BrokerConfig.model_validate(CONFIG), client=network())
    with TestClient(create_app(broker=broker, poll=False)) as client:
        monkeypatch.delenv("ARGUS_GPU_BROKER_TOKEN", raising=False)
        assert client.get("/auth/caller", headers={"Authorization": "Bearer tok"}).status_code == 403
        monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "tok")
        assert client.get("/auth/caller").status_code == 401
        assert client.get("/auth/caller", headers={"Authorization": "Bearer wrong"}).status_code == 401
        ok = client.get("/auth/caller", headers={"Authorization": "Bearer tok"})
        assert (ok.status_code, ok.content) == (204, b"")
