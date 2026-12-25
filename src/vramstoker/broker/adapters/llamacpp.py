"""llama.cpp's ``llama-server``: what it has loaded and whether it is working, in router or single-model mode.

``GET /props`` says which mode it is (``role: router``). In router mode (started without a model) ``GET /models`` lists
each model's state and ``POST /models/unload`` frees one (:mod:`vramstoker.broker.actions`). A single-model server has
no unload route: vramstoker can only stop its container (``evict_by: stop``). Either way the server is one resident, as
ComfyUI is, since the agent cannot tell which of a router's processes holds which model; ``detail.models`` names them.

Busy comes from ``/metrics`` (``--metrics``), which does not count as use of the server. Without it vramstoker reads
``/slots``, which does: llama.cpp restarts its ``--sleep-idle-seconds`` timer on every read, so a server polled that
way never sleeps. Neither is asked of a sleeping model, which the read would wake. A server that will not say is busy,
one that does not answer included: what it still holds on the GPU may be serving requests (its threads all taken).
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import PurePosixPath

import httpx
import structlog

from vramstoker.broker.adapters.base import ServiceReading, unreachable
from vramstoker.broker.config import ServiceConfig

log = structlog.get_logger("vramstoker.adapters.llamacpp")

_ON_GPU = ("loaded", "loading")
_PROCESSING = "llamacpp:requests_processing"
_DEFERRED = "llamacpp:requests_deferred"


class LlamaCppAdapter:
    def __init__(self, service: ServiceConfig) -> None:
        self.service = service
        self._unknown: str | None = None  # why busy could not be read, as last logged
        self._slots = False  # the last busy read fell back to /slots, as last logged

    async def _get(self, client: httpx.AsyncClient, path: str, **params: str) -> httpx.Response:
        url = f"{self.service.base_url}{path}"
        return await client.get(url, params=params or None, headers=self.service.headers())

    async def read(self, client: httpx.AsyncClient) -> ServiceReading:
        try:
            resp = await self._get(client, "/props")
            if resp.status_code == 503 and "Loading model" in resp.text:
                # A single-model server answers nothing else until the model is in: up, and not to be interrupted.
                return ServiceReading(up=True, busy=True, detail={"server_mode": "single", "model_state": "gpu"})
            resp.raise_for_status()
            props = resp.json()
            if props.get("role") == "router":
                return await self._router(client)
            if "model_path" not in props:
                raise ValueError("/props is not llama-server's")
            return await self._single(client, props)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, AttributeError, TypeError, KeyError) as exc:
            # A body not shaped like llama-server's is no reading either. Down, and busy: nobody said it is idle.
            return replace(unreachable(exc), busy=True)

    async def _single(self, client: httpx.AsyncClient, props: dict) -> ServiceReading:
        name, path = props.get("model_alias"), str(props["model_path"])
        if not name or name == path:  # without --alias, the server's own is the file's path
            name = PurePosixPath(path).name
        asleep = bool(props.get("is_sleeping"))
        running, pending, why = (0, 0, None) if asleep else await self._work(client)
        reading = self._reading("single", [] if asleep else [name], [name] if asleep else [], running, pending, why)
        # It can load no other: a lease naming one goes only to a server that serves it.
        return replace(reading, available=[name])

    async def _router(self, client: httpx.AsyncClient) -> ServiceReading:
        resp = await self._get(client, "/models")
        resp.raise_for_status()
        states = {str(m["id"]): m["status"]["value"] for m in resp.json()["data"]}
        loaded = sorted(n for n, s in states.items() if s in _ON_GPU)
        sleeping = sorted(n for n, s in states.items() if s == "sleeping")
        # autoload=false: asking after a model that has just gone must not load it again.
        work = await asyncio.gather(
            *(self._work(client, model=n, autoload="false") for n in loaded if states[n] == "loaded")
        )
        running = sum(w[0] for w in work) + sum(states[n] == "loading" for n in loaded)
        why = next((w[2] for w in work if w[2]), None)
        return self._reading("router", loaded, sleeping, running, sum(w[1] for w in work), why)

    def _reading(
        self, mode: str, loaded: list[str], sleeping: list[str], running: int, pending: int, why: str | None
    ) -> ServiceReading:
        detail = {
            "server_mode": mode,
            "models": loaded,
            "sleeping": sleeping,
            "model_state": "gpu" if loaded else "unloaded",
            **({"busy_unknown": why} if why else {}),
        }
        if why and why != self._unknown:
            log.warning("llamacpp_busy_unknown", service=self.service.id, reason=why)
        self._unknown = why
        return ServiceReading(
            up=True,
            busy=bool(why) or running + pending > 0,
            queue_running=running,
            queue_pending=pending,
            detail=detail,
        )

    async def _work(self, client: httpx.AsyncClient, **params: str) -> tuple[int, int, str | None]:
        """(requests running, requests waiting, why neither could be read)."""
        try:
            resp = await self._get(client, "/metrics", **params)
            if resp.status_code == 200:
                values = dict(line.split()[:2] for line in resp.text.splitlines() if line.startswith("llamacpp:"))
                return int(float(values[_PROCESSING])), int(float(values[_DEFERRED])), None
            if resp.status_code != 501:  # 501: started without --metrics
                return 0, 0, f"/metrics: HTTP {resp.status_code}"
            if not self._slots:
                self._slots = True
                log.info("llamacpp_reads_slots", service=self.service.id, note="keeps the server from sleeping")
            resp = await self._get(client, "/slots", **params)
            if resp.status_code != 200:
                return 0, 0, f"/slots: HTTP {resp.status_code} (start llama-server with --metrics)"
            return sum(bool(s["is_processing"]) for s in resp.json()), 0, None
        except (httpx.HTTPError, ValueError, TypeError, KeyError, OverflowError) as exc:  # Overflow: a gauge of inf
            return 0, 0, f"{type(exc).__name__}: {exc}"[:200]
