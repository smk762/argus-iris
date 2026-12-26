"""vLLM and SGLang: the model each serves, whether it is working, and sleep and wake where the operator asks for it.

``GET /v1/models`` names what the server serves, LoRA adapters included. The server is one resident; ``detail.models``
names them, and they are all a lease naming a model can be placed here for. Neither has an unload route, so by default
vramstoker frees their memory only by stopping the container (``evict_by: stop``).

Both can release VRAM while running: vLLM ``POST /sleep`` (level 1: weights to host RAM), SGLang
``/release_memory_occupation``. A sleeping server serves nothing until told to wake, and clients that call it directly
have nobody to do that, so vramstoker calls these only for a service with ``evict_by: sleep`` (ADR-0031), and wakes it when
it grants a lease there or is asked to warm it.

- vLLM has the routes only when started with ``--enable-sleep-mode`` and ``VLLM_SERVER_DEV_MODE=1``. vramstoker sleeps it
  with ``mode=wait``: vLLM's default aborts the requests in flight.
- SGLang keeps its weights across a release only when started with ``--enable-memory-saver`` and
  ``--enable-weights-cpu-backup``; without the second it comes back with weights nobody restored. vramstoker reads
  ``/server_info`` and refuses to release a server that does not say both. The routes need ``--admin-api-key``.
  SGLang refuses a release while requests run or wait, and holds requests that arrive while released.

Busy is the requests running and waiting: vLLM's from ``/metrics``, SGLang's from ``/v1/loads`` (which needs no launch
flag, unlike its ``/metrics``). A server that will not say is busy, one that does not answer included.

``/metrics`` also says whether a vLLM is asleep with its weights off the GPU (``vllm:engine_sleep_state``), whoever
did it. SGLang has no route that says it released its memory: vramstoker knows only what it did itself since it started,
so it resumes an SGLang before the first lease it grants there, which does nothing to one that is not released.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

import httpx
import structlog

from vramstoker.broker.adapters.base import ServiceReading, unreachable
from vramstoker.broker.config import ServiceConfig

log = structlog.get_logger("vramstoker.adapters.openai_server")


class SleepRefused(RuntimeError):
    """The server did not go to sleep or wake. ``busy``: it has work in flight, so nothing was done."""

    def __init__(self, message: str, *, busy: bool = False) -> None:
        super().__init__(message)
        self.busy = busy


SLEEP_ROUTES = frozenset({"/sleep", "/release_memory_occupation"})  # what an evict by sleep records as its route
SLEEP_TIMEOUT_S = 300.0  # weights move between the GPU and host RAM: seconds for a small model, minutes for a big one


@dataclass
class _Work:
    running: int = 0
    pending: int = 0
    asleep: bool = False  # the weights are off the GPU
    unknown: str | None = None  # why busy could not be read


class _OpenAIServerAdapter:
    def __init__(self, service: ServiceConfig) -> None:
        self.service = service
        self._unknown: str | None = None  # as last logged

    async def _get(self, client: httpx.AsyncClient, path: str) -> httpx.Response:
        resp = await client.get(f"{self.service.base_url}{path}", headers=self.service.headers())
        resp.raise_for_status()
        return resp

    async def _post(self, client: httpx.AsyncClient, path: str, **kw: object) -> httpx.Response:
        try:
            resp = await client.post(
                f"{self.service.base_url}{path}",
                headers=self.service.headers(),
                timeout=httpx.Timeout(SLEEP_TIMEOUT_S),
                **kw,
            )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise SleepRefused(f"{self.service.id} {path} failed: {type(exc).__name__}: {exc}") from exc
        if not resp.is_success:
            raise self._refused(path, resp)
        return resp

    def _refused(self, path: str, resp: httpx.Response) -> SleepRefused:
        return SleepRefused(f"{self.service.id} {path}: HTTP {resp.status_code} {resp.text[:200]}")

    sleep_route = ""  # what evict calls, for the record

    async def sleep(self, client: httpx.AsyncClient) -> None:
        """Move the weights off the GPU, the server still running. Raises :class:`SleepRefused`."""
        raise NotImplementedError

    async def wake(self, client: httpx.AsyncClient) -> None:
        """Bring the weights back. Harmless on a server that is awake. Raises :class:`SleepRefused`."""
        raise NotImplementedError

    def may_be_asleep(self, model_state: str | None) -> bool:
        """Whether a lease placed here should wake the server first; *model_state* is its resident's last reading."""
        return model_state == "cpu"

    def _asleep(self, work: _Work) -> bool:
        return work.asleep

    async def read(self, client: httpx.AsyncClient) -> ServiceReading:
        try:
            models = sorted(str(m["id"]) for m in (await self._get(client, "/v1/models")).json()["data"])
            if not models:
                raise ValueError("/v1/models lists no model")
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, TypeError, LookupError) as exc:
            # Down, and busy: nobody said it is idle, and what it still holds may be serving requests.
            return replace(unreachable(exc), busy=True)
        try:
            work = await self._work(client)
        # OverflowError: a count of infinity.
        except (httpx.HTTPError, ValueError, AttributeError, TypeError, LookupError, OverflowError) as exc:
            work = _Work(unknown=f"{type(exc).__name__}: {exc}"[:200])
        if work.unknown and work.unknown != self._unknown:
            log.warning("server_busy_unknown", service=self.service.id, reason=work.unknown)
        self._unknown = work.unknown
        asleep = self._asleep(work)
        return ServiceReading(
            up=True,
            busy=bool(work.unknown) or work.running + work.pending > 0,
            queue_running=work.running,
            queue_pending=work.pending,
            available=models,  # it can load no other: a lease naming one goes only to a server that serves it
            detail={
                "models": [] if asleep else models,
                "sleeping": models if asleep else [],
                "model_state": "cpu" if asleep else "gpu",
                **({"sleepable": True} if self.service.evict_by == "sleep" else {}),
                **({"busy_unknown": work.unknown} if work.unknown else {}),
            },
        )

    async def _work(self, client: httpx.AsyncClient) -> _Work:
        raise NotImplementedError


def _samples(text: str, name: str) -> list[tuple[str, float]]:
    """(labels, value) of each sample of the Prometheus metric *name*, one per engine."""
    out = []
    for line in text.splitlines():
        if line.startswith((f"{name}{{", f"{name} ")):
            labels, _, rest = line[len(name) :].rpartition("}")  # a label value may hold spaces
            out.append((labels, float(rest.split()[0])))
    return out


class VllmAdapter(_OpenAIServerAdapter):
    async def _work(self, client: httpx.AsyncClient) -> _Work:
        text = (await self._get(client, "/metrics")).text
        counts = []
        for name in ("vllm:num_requests_running", "vllm:num_requests_waiting"):
            if not (samples := _samples(text, name)):
                raise ValueError(f"/metrics has no {name} (vLLM started with --disable-log-stats?)")
            counts.append(sum(int(v) for _, v in samples))
        # Level 1 or 2 only: a level 0 sleep pauses scheduling and leaves the weights on the GPU.
        asleep = any(
            v == 1 and ('sleep_state="weights_offloaded"' in labels or 'sleep_state="discard_all"' in labels)
            for labels, v in _samples(text, "vllm:engine_sleep_state")
        )
        return _Work(counts[0], counts[1], asleep)

    sleep_route = "/sleep"

    def _refused(self, path: str, resp: httpx.Response) -> SleepRefused:
        if path == "/sleep" and resp.status_code in (404, 405):
            return SleepRefused(
                f"{self.service.id} has no /sleep route: start vLLM with --enable-sleep-mode and VLLM_SERVER_DEV_MODE=1"
            )
        return super()._refused(path, resp)

    async def sleep(self, client: httpx.AsyncClient) -> None:
        # Level 1 keeps the weights in host RAM, so a wake is a copy, not a load from disk. mode=wait lets requests
        # in flight finish: the default, abort, would cut them off.
        await self._post(client, "/sleep", params={"level": 1, "mode": "wait"})

    async def wake(self, client: httpx.AsyncClient) -> None:
        await self._post(client, "/wake_up")
        try:
            metrics = (await self._get(client, "/metrics")).text
            samples = _samples(metrics, "vllm:engine_sleep_state")
            awake = all((v == 1) if 'sleep_state="awake"' in labels else (v == 0) for labels, v in samples)
        except (httpx.HTTPError, ValueError, LookupError) as exc:
            raise SleepRefused(
                f"{self.service.id} /metrics could not be read after /wake_up: {type(exc).__name__}: {exc}"
            ) from exc
        if not samples:  # vLLM's other metrics are there asleep or awake, so none of them can stand in
            raise SleepRefused(
                f"{self.service.id} /metrics has no vllm:engine_sleep_state after /wake_up: cannot tell it is awake"
            )
        if not awake:
            raise SleepRefused(f"{self.service.id} /wake_up did not leave it awake")


class SglangAdapter(_OpenAIServerAdapter):
    async def _work(self, client: httpx.AsyncClient) -> _Work:
        loads = (await self._get(client, "/v1/loads?include=core")).json()["loads"]
        if not loads:
            raise ValueError("/v1/loads reports no scheduler")
        running = sum(int(load["num_running_reqs"]) for load in loads)
        return _Work(running, sum(int(load["num_waiting_reqs"]) for load in loads))

    sleep_route = "/release_memory_occupation"

    def __init__(self, service: ServiceConfig) -> None:
        super().__init__(service)
        # None: not known. SGLang never says whether its memory is released, and a broker that restarted has forgotten.
        self.released: bool | None = None

    def _asleep(self, work: _Work) -> bool:
        return self.released is True

    def may_be_asleep(self, model_state: str | None) -> bool:
        return self.released is not False

    async def _keeps_weights(self, client: httpx.AsyncClient) -> None:
        """Refuse a server that would not get its weights back: a release without a CPU backup leaves the memory
        unmapped, and a resume maps it again with nothing in it."""
        try:
            info = (await self._get(client, "/server_info")).json()
            saver, backup = info.get("enable_memory_saver"), info.get("enable_weights_cpu_backup")
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, AttributeError) as exc:
            raise SleepRefused(
                f"{self.service.id} /server_info could not be read: {type(exc).__name__}: {exc}"
            ) from exc
        if saver is not True or backup is not True:
            raise SleepRefused(
                f"{self.service.id} would lose its weights: start SGLang with --enable-memory-saver and "
                f"--enable-weights-cpu-backup (it reports {saver!r} and {backup!r})"
            )

    def _refused(self, path: str, resp: httpx.Response) -> SleepRefused:
        if path == "/release_memory_occupation":
            if resp.status_code in (401, 403):  # 403: no admin key on the server; 401: vramstoker sent none, or another
                return SleepRefused(
                    f"{self.service.id} /release_memory_occupation: HTTP {resp.status_code}: start SGLang with "
                    "--admin-api-key and give vramstoker that key in token_env"
                )
            # SGLang refuses while requests run or wait, as an error like any other: tell it by its words.
            if resp.status_code >= 400 and "running or queued" in resp.text:
                return SleepRefused(
                    f"{self.service.id} /release_memory_occupation: HTTP {resp.status_code} {resp.text[:200]}",
                    busy=True,
                )
        return super()._refused(path, resp)

    async def sleep(self, client: httpx.AsyncClient) -> None:
        await self._keeps_weights(client)
        self.released = None  # until it answers: a lost reply may still have released it, so the next lease resumes it
        await self._post(client, "/release_memory_occupation", json={})
        self.released = True

    async def wake(self, client: httpx.AsyncClient) -> None:
        await self._post(client, "/resume_memory_occupation", json={})
        self.released = False
