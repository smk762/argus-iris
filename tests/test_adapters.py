"""An adapter answers every poll with a reading: a malformed body or URL is "unreachable", never an exception that
fails the round for every node."""

from __future__ import annotations

import httpx
import pytest

from argus_iris.broker.adapters.comfyui import ComfyUIAdapter
from argus_iris.broker.adapters.external import ExternalAdapter
from argus_iris.broker.config import ServiceConfig


def _client(stats: object, queue: object) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=stats if request.url.path == "/system_stats" else queue)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


COMFY = ServiceConfig(id="comfyui", node="rtx3090", adapter="comfyui", base_url="http://rtx3090:8188")


@pytest.mark.parametrize(
    ("stats", "queue"),
    [
        ({"devices": []}, ["not", "a", "dict"]),
        (None, {"queue_running": [], "queue_pending": []}),
        ("pong", {"queue_running": [], "queue_pending": []}),
        ({"devices": ["not-a-dict"]}, {"queue_running": [], "queue_pending": []}),
        ({"devices": 5}, {"queue_running": 3, "queue_pending": []}),
    ],
)
async def test_comfyui_body_of_the_wrong_shape_is_unreachable(stats, queue) -> None:
    async with _client(stats, queue) as client:
        reading = await ComfyUIAdapter(COMFY).read(client)
    assert not reading.up and reading.error


async def test_comfyui_reading_still_parses_a_real_body() -> None:
    stats = {"system": {"comfyui_version": "0.19.3"}, "devices": [{"vram_total": 24 * 1024**3}]}
    async with _client(stats, {"queue_running": [["x"]], "queue_pending": []}) as client:
        reading = await ComfyUIAdapter(COMFY).read(client)
    assert reading.up and reading.busy and reading.detail["vram_total_mb"] == 24 * 1024


async def test_external_with_an_invalid_url_is_unreachable() -> None:
    svc = ServiceConfig(id="immich-ml", node="rtx4060", adapter="external", base_url="http://rtx4060:ml")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as client:
        reading = await ExternalAdapter(svc).read(client)
    assert not reading.up and "InvalidURL" in (reading.error or "")
