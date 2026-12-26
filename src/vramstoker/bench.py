"""``vramstoker bench`` and the dashboard's "Test my system": time a fixed text workload on one Ollama model and
report speed, VRAM and power (#318).

The benchmark is a caller (ADR-0032). It reads the broker's open routes, takes a lease on ``<service>:<model>`` like
any other client, heartbeats it, calls the service the grant names, and releases. It never runs without a grant, so it
queues behind real work, and it stops between runs when the broker asks it to yield. The broker can host one for an
operator (``POST /bench``); the code is the same, talking to the broker's own routes.

What it sends the service: ``GET /api/version`` and ``/api/tags`` before the lease (reads the broker's own poll makes
too, and only for a model the broker already lists as pulled), then, under the lease, ``POST /api/generate`` with the
fixed prompt. It pulls nothing and sends no ``keep_alive``. A model that is loaded is run with the context it was
loaded with, so the benchmark does not make Ollama reload it; one that is not is loaded with :data:`DEFAULT_CTX`.

VRAM and power come from the broker's view of the node (``GET /nodes/{name}``), one sample per broker poll. Runs
repeat until :data:`MIN_RUN_S` of generation, so that a fast card still gets a few power samples. Power is the whole
card's draw: other work on the card during the run is in it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import statistics
import time
import uuid
from collections import deque
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from typing import Literal

import httpx
from argus_cortex.gpu_wire import GpuConstraints, Heartbeat, LeaseRelease, LeaseRequest, LeaseStatus
from pydantic import BaseModel, Field, ValidationError

import vramstoker
from vramstoker.models import MIB, NodeState

BENCH_VERSION = "1"
WORKLOAD = "text-v1"
TENANT = "vramstoker-bench"
# Fixed, so two reports compare: the same prompt, sampling and output length everywhere.
PROMPT = (
    "Explain in detail how a household refrigerator works. Cover the refrigerant cycle, the compressor, the "
    "condenser, the expansion valve and the evaporator, then describe three common faults and how to diagnose each."
)
NUM_PREDICT = 256
DEFAULT_CTX = 4096
SEED = 42
MIN_RUNS, MAX_RUNS = 3, 12
MIN_RUN_S = 30.0
# What a model that is not loaded is asked for beyond its file size: context and compute buffers.
LOAD_MARGIN_MB = 1024
QUEUE_TIMEOUT_S = 300.0
LEASE_TTL_S = 60.0
LEASE_WAIT_S = 20.0  # how long one request or poll is held while queued
ABANDON_WAIT_S = 10.0  # for the reply to a POST /leases the benchmark was stopped during
SAMPLE_S = 1.0
SETTLE_S = 15.0  # three broker polls at the default poll_s
KEPT_REPORTS = 10
SERVICE_TIMEOUT = httpx.Timeout(600.0, connect=10.0)  # a large model takes minutes to load

Stage = Callable[[str], None]


class BenchError(RuntimeError):
    """The benchmark could not run or finish; the message is for the person who asked."""


class BenchRequest(BaseModel):
    service: str = Field(max_length=200, description="A service id from GET /services; an Ollama for now.")
    model: str = Field(max_length=200, description="A model that service has pulled.")


class BenchTarget(BaseModel):
    """One thing that can be benchmarked now: a pulled model on an Ollama vramstoker reads."""

    service: str
    node: str
    model: str
    loaded: bool


class BenchRun(BaseModel):
    tokens: int
    tokens_per_s: float
    ttft_s: float = Field(description="Request sent to first token received, by the benchmark's clock.")
    prompt_tokens: int | None = None
    total_s: float


class BenchReport(BaseModel):
    bench_version: str = BENCH_VERSION
    workload: str = WORKLOAD
    vramstoker_version: str
    started_at: datetime
    duration_s: float
    node: str
    gpu: str | None = None
    gpu_total_mb: int | None = None
    service: str
    runtime: str = "ollama"
    runtime_version: str | None = None
    model: str
    digest: str | None = None
    parameter_size: str | None = None
    quantization: str | None = None
    num_ctx: int | None = Field(None, description="The context the model ran with; None when Ollama did not say.")
    num_predict: int = NUM_PREDICT
    was_loaded: bool = Field(description="The model was in VRAM before the benchmark, so no load was timed.")
    load_s: float | None = None
    waited_s: float = Field(description="How long the lease was queued.")
    runs: list[BenchRun]
    tokens_per_s: float = Field(description="Median over the runs.")
    ttft_s: float = Field(description="Median over the runs.")
    model_vram_mb: int | None = Field(None, description="The most VRAM the model held, as its service reports it.")
    gpu_used_peak_mb: int | None = Field(None, description="The most VRAM in use on the card, whoever held it.")
    partial_offload: bool | None = Field(None, description="Ollama split the model between GPU and CPU.")
    power_w: float | None = Field(None, description="Mean draw of the whole card over the runs; None if unreported.")
    power_samples: int = 0
    energy_wh: float | None = None
    tokens_per_wh: float | None = None
    notes: list[str] = Field(default_factory=list)


class BenchStatus(BaseModel):
    state: Literal["running", "done", "failed"]
    service: str
    model: str
    started_at: datetime
    stage: str | None = None
    error: str | None = None
    report: BenchReport | None = None


class BenchView(BaseModel):
    """``GET /bench``: what can be benchmarked, the run in progress or last ended, and the reports kept in memory."""

    targets: list[BenchTarget]
    current: BenchStatus | None = None
    reports: list[BenchReport] = Field(default_factory=list)


def targets(nodes: list[NodeState], services: list[dict]) -> list[BenchTarget]:
    """Every (service, model) that can be benchmarked: Ollama services that are up, and the models each has pulled."""
    by_node = {n.name: n for n in nodes}
    out: list[BenchTarget] = []
    for svc in services:
        if svc.get("adapter") != "ollama":
            continue
        node = by_node.get(svc.get("node"))
        state = next((s for s in node.services if s.id == svc.get("id")), None) if node else None
        if state is None or not state.up:
            continue
        loaded = {r.model for r in node.residents if r.service == state.id}
        out += [
            BenchTarget(service=state.id, node=node.name, model=m, loaded=m in loaded) for m in state.available or []
        ]
    return out


def _detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        body = None
    said = (body.get("detail") or body.get("error")) if isinstance(body, dict) else None
    return f"HTTP {resp.status_code}: {said if isinstance(said, str) else resp.text[:200]}"


async def _get(client: httpx.AsyncClient, url: str, what: str, **kwargs) -> httpx.Response:
    try:
        resp = await client.get(url, **kwargs)
    except httpx.HTTPError as exc:
        raise BenchError(f"{what}: {type(exc).__name__}: {exc}") from exc
    if resp.status_code != 200:
        raise BenchError(f"{what}: {_detail(resp)}")
    return resp


class _Sampler:
    """The node as the broker sees it, once per broker poll, while the runs are in flight."""

    def __init__(self, broker: httpx.AsyncClient, node: str, service: str, model: str) -> None:
        self._broker, self._node, self._service, self._model = broker, node, service, model
        self._seen: datetime | None = None
        self.power: list[float] = []
        self.model_vram_mb: int | None = None
        self.gpu_used_mb: int | None = None
        self.partial_offload: bool | None = None
        self.num_ctx: int | None = None

    async def read(self, *, power: bool) -> bool:
        """Take the broker's latest view; True when it is a poll not counted before."""
        try:
            state = NodeState.model_validate((await _get(self._broker, f"/nodes/{self._node}", "node")).json())
        except (BenchError, ValueError):
            return False  # a missed sample, not a failed benchmark
        if state.last_seen is None or state.last_seen == self._seen:
            return False
        self._seen = state.last_seen
        if state.gpu is not None:
            self.gpu_used_mb = max(self.gpu_used_mb or 0, state.gpu.used_mb)
            if power and state.gpu.power_w is not None:
                self.power.append(state.gpu.power_w)
        for r in state.residents:
            if r.service == self._service and r.model == self._model:
                self.model_vram_mb = max(self.model_vram_mb or 0, r.vram_mb)
                self.partial_offload = r.detail.get("partial_offload", self.partial_offload)
                self.num_ctx = r.detail.get("context_length", self.num_ctx)
        return True

    async def run(self) -> None:
        await self.read(power=False)  # the poll before the runs: its power reading is not the workload's
        while True:
            await asyncio.sleep(SAMPLE_S)
            await self.read(power=True)

    async def settle(self) -> None:
        """One more poll after the runs, so a short benchmark still sees the model it left loaded."""
        end = time.monotonic() + SETTLE_S
        while time.monotonic() < end and not await self.read(power=False):
            await asyncio.sleep(SAMPLE_S)


async def _generate(
    service: httpx.AsyncClient, base_url: str, model: str, num_ctx: int | None, headers: dict
) -> BenchRun:
    options = {"num_predict": NUM_PREDICT, "temperature": 0, "seed": SEED}
    if num_ctx:
        options["num_ctx"] = num_ctx
    body = {"model": model, "prompt": PROMPT, "stream": True, "options": options}
    sent = time.monotonic()
    first: float | None = None
    done: dict | None = None
    try:
        async with service.stream(
            "POST", f"{base_url}/api/generate", json=body, headers=headers, timeout=SERVICE_TIMEOUT
        ) as resp:
            if resp.status_code != 200:
                await resp.aread()
                raise BenchError(f"{model} would not run: {_detail(resp)}")
            async for line in resp.aiter_lines():
                if not line.strip():
                    continue
                chunk = json.loads(line)
                if chunk.get("error"):
                    raise BenchError(f"{model} failed: {chunk['error']}")
                if first is None and (chunk.get("response") or chunk.get("thinking")):
                    first = time.monotonic()
                if chunk.get("done"):
                    done = chunk
    except (httpx.HTTPError, ValueError) as exc:
        raise BenchError(f"{model} did not finish a run: {type(exc).__name__}: {exc}") from exc
    total = time.monotonic() - sent
    tokens, eval_ns = int((done or {}).get("eval_count") or 0), int((done or {}).get("eval_duration") or 0)
    if not tokens or not eval_ns or first is None:
        raise BenchError(f"{model} produced no tokens, so there is nothing to time")
    return BenchRun(
        tokens=tokens,
        tokens_per_s=round(tokens / (eval_ns / 1e9), 2),
        ttft_s=round(first - sent, 3),
        prompt_tokens=done.get("prompt_eval_count"),
        total_s=round(total, 3),
    )


async def _lease(broker: httpx.AsyncClient, req: LeaseRequest, say: Stage) -> tuple[LeaseStatus, float]:
    """Ask for the lease and wait while it is queued. Returns the grant and how long it waited."""
    asked = time.monotonic()
    lease_id: str | None = None

    def parsed(resp: httpx.Response) -> LeaseStatus:
        if resp.status_code != 200:
            raise BenchError(f"the broker refused the lease request: {_detail(resp)}")
        try:
            return LeaseStatus.model_validate(resp.json())
        except (ValueError, ValidationError) as exc:
            raise BenchError(f"the broker's lease reply was not a lease: {exc}") from exc

    post: asyncio.Task[httpx.Response] | None = None
    try:
        # A task of its own, shielded: a stop while it is in flight can still read the id of the lease it made.
        post = asyncio.create_task(broker.post("/leases", json=req.model_dump(mode="json"), timeout=req.wait_s + 30))
        status = parsed(await asyncio.shield(post))
        while status.state == "queued":
            waited = time.monotonic() - asked
            if waited > QUEUE_TIMEOUT_S:
                await _release(broker, status.lease_id, "cancelled", detail="gave up waiting in the queue")
                raise BenchError(
                    f"still queued after {waited:.0f} s ({status.reason or 'the GPU is busy'}): try again when it is free"
                )
            say(f"queued: {status.reason or 'waiting for the GPU'}")
            lease_id = status.lease_id
            status = parsed(
                await broker.get(
                    f"/leases/{status.lease_id}", params={"wait_s": LEASE_WAIT_S}, timeout=LEASE_WAIT_S + 30
                )
            )
    except httpx.HTTPError as exc:
        raise BenchError(f"the broker did not answer: {type(exc).__name__}: {exc}") from exc
    except asyncio.CancelledError:
        if post is not None:  # stopped while asking or queued: give the lease up now, not when the broker notices
            await asyncio.shield(_abandon(broker, post, lease_id))
        raise
    if status.state != "granted":
        raise BenchError(f"the lease was {status.state}: {status.reason or 'no reason given'}")
    return status, time.monotonic() - asked


async def _abandon(broker: httpx.AsyncClient, post: asyncio.Task[httpx.Response], lease_id: str | None) -> None:
    """Release the lease of a benchmark stopped before its grant was used. Never raises: the caller is being
    cancelled and must stay cancelled. What this cannot release the broker expires by itself."""
    with contextlib.suppress(Exception):
        if lease_id is None:  # the first reply has not been read yet
            lease_id = LeaseStatus.model_validate((await asyncio.wait_for(post, ABANDON_WAIT_S)).json()).lease_id
        await _release(broker, lease_id, "cancelled", detail="the benchmark was stopped")


async def _release(
    broker: httpx.AsyncClient, lease_id: str, outcome: str, *, peak_mb: int | None = None, detail: str | None = None
) -> None:
    body = LeaseRelease(outcome=outcome, peak_vram_mb=peak_mb, detail=detail[:2000] if detail else None)
    with contextlib.suppress(httpx.HTTPError):  # the lease expires by its ttl if this does not arrive
        await broker.post(f"/leases/{lease_id}/release", json=body.model_dump(mode="json", exclude_none=True))


class _Stop:
    """Why no further run may start, once there is a reason."""

    reason: str | None = None


async def _heartbeats(broker: httpx.AsyncClient, lease_id: str, ttl_s: float, stop: _Stop) -> None:
    """Renew the lease until there is a reason to stop at the next run: the broker asks for the GPU, the lease is gone,
    or nothing has renewed it for its whole ttl, after which the broker may have given the GPU to someone else. A beat
    that got no answer, or a 5xx, says nothing about the lease and is sent again."""
    renewed = time.monotonic()
    while True:
        sent = time.monotonic()
        with contextlib.suppress(httpx.HTTPError, ValueError):
            resp = await broker.post(f"/leases/{lease_id}/heartbeat", json=Heartbeat(stage="benchmark").model_dump())
            if resp.status_code < 500:
                body = resp.json() if resp.status_code == 200 else None
                if not isinstance(body, dict) or body.get("state") != "granted":
                    said = body.get("state") if isinstance(body, dict) else f"HTTP {resp.status_code}"
                    stop.reason = f"the lease ended ({said})"
                    return
                if body.get("yield_requested"):
                    stop.reason = "the broker asked the benchmark to make way"
                    return
                renewed = sent
        left = renewed + ttl_s - time.monotonic()
        if left <= 0:
            stop.reason = "the broker stopped answering, so the lease could not be renewed"
            return
        await asyncio.sleep(min(ttl_s / 3, left))


async def run_bench(
    broker: httpx.AsyncClient,
    service: httpx.AsyncClient,
    req: BenchRequest,
    *,
    service_headers: dict[str, str] | None = None,
    on_stage: Stage | None = None,
    min_run_s: float | None = None,
) -> BenchReport:
    """Benchmark *req* through *broker* (a client whose base URL is the broker and whose headers carry the caller
    token). *service* is the client the model's server is called with."""
    say = on_stage or (lambda _stage: None)
    headers = service_headers or {}
    started, t0 = datetime.now(UTC), time.monotonic()
    min_run_s = MIN_RUN_S if min_run_s is None else min_run_s

    say("checking the service")
    rows = (await _get(broker, "/services", "the broker's service list")).json()
    svc = next((s for s in rows if isinstance(s, dict) and s.get("id") == req.service), None)
    if svc is None:
        raise BenchError(f"no service {req.service!r} on this broker")
    if svc.get("adapter") != "ollama":
        raise BenchError(f"{req.service} is {svc.get('adapter')}: the benchmark runs Ollama text models only, for now")
    node_name, base_url = svc["node"], str(svc["base_url"]).rstrip("/")
    try:
        node = NodeState.model_validate((await _get(broker, f"/nodes/{node_name}", f"node {node_name}")).json())
    except ValidationError as exc:
        raise BenchError(f"the broker's view of {node_name} was not a node: {exc}") from exc
    state = next((s for s in node.services if s.id == req.service), None)
    if state is None or not state.up:
        raise BenchError(f"{req.service} is not answering on {node_name}: warm it first")
    if req.model not in (state.available or []):
        raise BenchError(f"{req.service} has not pulled {req.model}: the benchmark downloads nothing")
    resident = next((r for r in node.residents if r.service == req.service and r.model == req.model), None)

    tags = (await _get(service, f"{base_url}/api/tags", f"{req.service} /api/tags", headers=headers)).json()
    entry = next(
        (m for m in tags.get("models") or [] if req.model in (m.get("name"), m.get("model"))),
        {},
    )
    size_mb = int(entry.get("size") or 0) // MIB
    details = entry.get("details") if isinstance(entry.get("details"), dict) else {}
    version = None
    with contextlib.suppress(BenchError, ValueError, AttributeError):
        version = (await _get(service, f"{base_url}/api/version", "version", headers=headers)).json().get("version")
    notes: list[str] = []

    num_ctx = (resident.detail.get("context_length") if resident else DEFAULT_CTX) or None
    if resident:
        vram_mb = model_mb = resident.vram_mb
    else:
        model_mb = size_mb or None
        vram_mb = size_mb + LOAD_MARGIN_MB if size_mb else 0
        if not size_mb:
            notes.append("Ollama gave no size for the model, so the lease declared no footprint.")
    say("asking for a lease")
    try:
        asked = LeaseRequest(
            tenant=TENANT,
            caller="vramstoker bench",
            kind=WORKLOAD,
            target=f"{req.service}:{req.model}",
            vram_mb=vram_mb,
            model_mb=model_mb if vram_mb else None,
            priority="batch",
            preemptible=True,
            constraints=GpuConstraints(node=node_name),
            request_id=uuid.uuid4().hex,
            ttl_s=LEASE_TTL_S,
            wait_s=min(2.0, LEASE_WAIT_S),  # short, so a queued benchmark says so at once; the polls wait longer
        )
    except ValidationError as exc:
        raise BenchError(
            f"{req.service}:{req.model} is not a lease target vramstoker accepts: {exc.errors()[0]['msg']}"
        ) from exc
    lease, waited_s = await _lease(broker, asked, say)
    # A target can be served by more than one service on a node (another Ollama, a ``serves`` entry). The benchmark
    # is of *this* one, and its token must go nowhere else.
    if not lease.base_url or lease.base_url.rstrip("/") != base_url:
        await _release(broker, lease.lease_id, "cancelled", detail="granted on another service")
        raise BenchError(
            f"the lease for {req.service}:{req.model} was placed on another service ({lease.base_url or 'none'}), not "
            f"{req.service}: nothing was run"
        )
    stop = _Stop()
    sampler = _Sampler(broker, node_name, req.service, req.model)
    beat = asyncio.create_task(_heartbeats(broker, lease.lease_id, lease.ttl_s, stop))
    watch: asyncio.Task | None = None
    runs: list[BenchRun] = []
    load_s: float | None = None
    outcome, failure = "failed", "the benchmark stopped on an error"
    try:
        if resident is None:
            say("loading the model")
            body = {"model": req.model, "prompt": "", "stream": False, "options": {"num_ctx": num_ctx}}
            sent = time.monotonic()
            try:
                # A timed call, sent once on the client the grant was checked against: RemoteBackend retries, blocks
                # and cannot stream, so neither this load nor the runs go through it.
                url = f"{base_url}/api/generate"
                # nosemgrep: model-call-bypass timed once and never retried
                resp = await service.post(url, json=body, headers=headers, timeout=SERVICE_TIMEOUT)
            except httpx.HTTPError as exc:
                raise BenchError(f"{req.model} did not load: {type(exc).__name__}: {exc}") from exc
            if resp.status_code != 200:
                raise BenchError(f"{req.model} did not load: {_detail(resp)}")
            load_s = round(time.monotonic() - sent, 2)
        watch = asyncio.create_task(sampler.run())
        run_t0 = time.monotonic()
        while len(runs) < MAX_RUNS and (len(runs) < MIN_RUNS or time.monotonic() - run_t0 < min_run_s):
            if stop.reason:
                if not runs:
                    raise BenchError(f"{stop.reason} before the first run finished")
                done = f"{len(runs)} of {MIN_RUNS}" if len(runs) < MIN_RUNS else len(runs)
                notes.append(f"Stopped after {done} runs: {stop.reason}.")
                break
            say(f"run {len(runs) + 1}")
            runs.append(await _generate(service, base_url, req.model, num_ctx, headers))
        run_s = time.monotonic() - run_t0
        watch.cancel()
        say("reading the result")
        await sampler.settle()
        outcome, failure = "ok", None
    except BenchError as exc:
        outcome, failure = "failed", str(exc)
        raise
    except asyncio.CancelledError:
        outcome, failure = "cancelled", "the benchmark was stopped"
        raise
    finally:
        for task in (beat, watch):
            if task is not None:
                task.cancel()
        await asyncio.shield(_release(broker, lease.lease_id, outcome, peak_mb=sampler.model_vram_mb, detail=failure))

    tokens = sum(r.tokens for r in runs)
    power_w = round(statistics.fmean(sampler.power), 1) if sampler.power else None
    energy_wh = round(power_w * run_s / 3600, 3) if power_w is not None else None
    if power_w is None:
        notes.append(
            "No power reading: the card or driver reports none, the agent is older than 0.8.0, or the runs ended "
            "between two polls."
        )
    if sampler.partial_offload:
        notes.append("Ollama split the model between GPU and CPU: it does not fit in VRAM here, so it runs slower.")
    return BenchReport(
        vramstoker_version=vramstoker.__version__,
        started_at=started,
        duration_s=round(time.monotonic() - t0, 1),
        node=node_name,
        gpu=node.gpu.name if node.gpu else None,
        gpu_total_mb=node.gpu.total_mb if node.gpu else None,
        service=req.service,
        runtime_version=version if isinstance(version, str) else None,
        model=req.model,
        digest=str(entry["digest"])[:12] if entry.get("digest") else None,
        parameter_size=details.get("parameter_size"),
        quantization=details.get("quantization_level"),
        num_ctx=sampler.num_ctx or num_ctx,
        was_loaded=resident is not None,
        load_s=load_s,
        waited_s=round(waited_s, 1),
        runs=runs,
        tokens_per_s=round(statistics.median(r.tokens_per_s for r in runs), 2),
        ttft_s=round(statistics.median(r.ttft_s for r in runs), 3),
        model_vram_mb=sampler.model_vram_mb,
        gpu_used_peak_mb=sampler.gpu_used_mb,
        partial_offload=sampler.partial_offload,
        power_w=power_w,
        power_samples=len(sampler.power),
        energy_wh=energy_wh,
        tokens_per_wh=round(tokens / energy_wh, 1) if energy_wh else None,
        notes=notes,
    )


class BenchHost:
    """The broker's one benchmark at a time, and the last few reports. In memory: gone on a restart."""

    def __init__(self) -> None:
        self.current: BenchStatus | None = None
        self.reports: deque[BenchReport] = deque(maxlen=KEPT_REPORTS)
        self._task: asyncio.Task | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self, req: BenchRequest, run: Callable[[Stage], Coroutine[None, None, BenchReport]]) -> BenchStatus:
        if self.running:
            raise BenchError("a benchmark is already running")
        status = BenchStatus(state="running", service=req.service, model=req.model, started_at=datetime.now(UTC))
        self.current = status

        def stage(text: str) -> None:
            status.stage = text

        async def job() -> None:
            try:
                status.report = await run(stage)
            except BenchError as exc:
                status.state, status.error = "failed", str(exc)
            except Exception as exc:  # noqa: BLE001 - a bug in a run must end as a failed run, not a task nobody reads
                status.state, status.error = "failed", f"{type(exc).__name__}: {exc}"
            else:
                status.state = "done"
                self.reports.appendleft(status.report)
            finally:
                status.stage = None

        self._task = asyncio.create_task(job(), name="vramstoker-bench")
        return status

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        if self.current is not None and self.current.state == "running":
            self.current.state, self.current.error, self.current.stage = "failed", "stopped: the broker shut down", None


def summary(report: BenchReport) -> list[str]:
    """The report as lines for a terminal."""

    def gb(mb: int | None) -> str:
        return f"{mb / 1024:.1f} GB" if mb is not None else "not seen"

    card = f"{report.gpu or 'unknown card'} ({gb(report.gpu_total_mb)})"
    model = " ".join(x for x in (report.model, report.parameter_size, report.quantization) if x)
    lines = [
        f"{model} on {report.node}: {card}",
        f"  speed          {report.tokens_per_s:.1f} tokens/s (median of {len(report.runs)} runs)",
        f"  first token    {report.ttft_s:.2f} s",
        f"  load           {'already loaded' if report.was_loaded else f'{report.load_s:.1f} s'}",
        f"  model VRAM     {gb(report.model_vram_mb)} at context {report.num_ctx or 'unknown'}",
        f"  card VRAM peak {gb(report.gpu_used_peak_mb)}",
    ]
    if report.power_w is not None:
        lines.append(f"  power          {report.power_w:.0f} W mean ({report.power_samples} samples)")
    if report.tokens_per_wh is not None:
        lines.append(f"  efficiency     {report.tokens_per_wh:.0f} tokens/Wh")
    return lines + [f"  note: {n}" for n in report.notes]
