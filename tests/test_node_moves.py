"""A node whose ``agent_url`` changes may be another machine: nothing from the old one carries over (the broker's
side of an operator's edit)."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient
from test_operator import COMFY, CONFIG, OP, client_for, make_broker

from vramstoker.broker.config import BrokerConfig
from vramstoker.broker.state import Broker


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("VRAMSTOKER_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("VRAMSTOKER_OPERATOR_TOKEN", "op-tok")


def _move(client: TestClient, url: str) -> None:
    assert client.put("/operator/nodes/lab", json={"agent_url": url}, headers=OP).status_code == 200


def test_a_moved_nodes_stopped_services_are_not_rewarmed_on_the_new_machine(env):
    broker = make_broker()
    client = client_for(broker)
    _move(client, "http://192.168.1.20:9110")
    client.put("/operator/services/comfy-lab", json=COMFY, headers=OP)
    broker.stopped.update({"comfy-lab": "L1", "ollama": "L2"})
    _move(client, "http://192.168.1.99:9110")
    assert broker.stopped == {"ollama": "L2"}  # the other node's rewarm stands


async def test_a_poll_in_flight_when_a_node_moves_is_not_applied_to_the_new_machine(env):
    started, release = asyncio.Event(), asyncio.Event()
    snapshot = {
        "node": "lab",
        "taken_at": "2026-12-20T00:00:00Z",
        "agent_version": "0",
        "gpus": [{"index": 0, "name": "old card", "uuid": "old", "total_mb": 24000, "free_mb": 100, "used_mb": 23900}],
        "processes": [],
        "inventory": [{"id": "a" * 64, "name": "comfyui", "running": True, "ports": []}],
    }

    async def agent(request: httpx.Request) -> httpx.Response:
        started.set()
        await release.wait()
        return httpx.Response(200, json=snapshot)

    broker = Broker(BrokerConfig.model_validate(CONFIG), client=httpx.AsyncClient(transport=httpx.MockTransport(agent)))
    client = client_for(broker)
    _move(client, "http://192.168.1.20:9110")
    slow = asyncio.create_task(broker.refresh("lab"))
    await started.wait()
    _move(client, "http://192.168.1.99:9110")
    release.set()
    await slow

    assert broker.nodes["lab"].gpu is None and not broker.nodes["lab"].reachable
    assert "lab" not in broker.registry.inventory
