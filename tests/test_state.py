"""Composing a service's reading into residents (broker/state.py)."""

from __future__ import annotations

from vramstoker.broker.adapters import ServiceReading
from vramstoker.broker.adapters.base import ModelReading
from vramstoker.broker.config import ServiceConfig
from vramstoker.broker.state import _service_residents


def test_a_busy_ollama_marks_every_model_busy() -> None:
    svc = ServiceConfig.model_validate(
        {"id": "ollama", "node": "rtx4060", "adapter": "ollama", "base_url": "http://rtx4060:11434"}
    )
    reading = ServiceReading(up=True, busy=True, models=[ModelReading("a:1", 1000), ModelReading("b:2", 500)])
    residents = _service_residents("rtx4060", svc, reading, [])
    assert [(r.model, r.busy, r.idle_s) for r in residents] == [("a:1", True, None), ("b:2", True, None)]


async def test_cancelled_eviction_task_does_not_call_evictions_done(monkeypatch) -> None:
    import asyncio
    from unittest.mock import MagicMock

    from vramstoker.broker import actions
    from vramstoker.broker.config import BrokerConfig
    from vramstoker.broker.state import Broker

    broker = Broker(BrokerConfig.model_validate({"nodes": {"rtx4060": {"agent_url": "http://192.0.2.1:9110"}}}))
    broker.leases.evictions_done = MagicMock()
    broker.leases.leases["L1"] = type("Rec", (), {"state": "queued"})()

    started = asyncio.Event()

    async def stall(*_args, **_kwargs):  # noqa: ANN002, ANN003
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(actions, "evict_resident", stall)
    task = asyncio.create_task(broker._evict_for("L1", ["rtx4060/svc"]))
    await started.wait()
    task.cancel()
    with __import__("pytest").raises(asyncio.CancelledError):
        await task
    broker.leases.evictions_done.assert_not_called()


async def test_unconfirmed_stop_eviction_is_still_recorded_in_stopped(monkeypatch) -> None:
    import asyncio
    from unittest.mock import MagicMock

    from vramstoker.broker import actions
    from vramstoker.broker.config import BrokerConfig
    from vramstoker.broker.state import Broker

    broker = Broker(BrokerConfig.model_validate({"nodes": {"rtx4060": {"agent_url": "http://192.0.2.1:9110"}}}))
    broker.leases.evictions_done = MagicMock()
    broker.leases.leases["L1"] = type("Rec", (), {"state": "queued"})()

    async def unconfirmed_stop(*_args, **_kwargs):  # noqa: ANN002, ANN003
        return actions.EvictResult(
            resident="rtx4060/svc",
            node="rtx4060",
            service="svc",
            action="stop",
            route="/containers/svc/stop",
            before_mb=1000,
            after_mb=1000,
            confirmed=False,
        )

    monkeypatch.setattr(actions, "evict_resident", unconfirmed_stop)
    await asyncio.create_task(broker._evict_for("L1", ["rtx4060/svc"]))
    assert broker.stopped == {"svc": "L1"}
    broker.leases.evictions_done.assert_called_once_with("L1", ["rtx4060/svc"], [])
