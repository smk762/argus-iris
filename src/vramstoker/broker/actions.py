"""Lifecycle actions: warm a service, evict a resident. The dashboard and operators ask for them by hand; admission and
idle-kill (later rollout steps) call :func:`evict_resident` themselves.

Warming a service means making it answer again: if its health check fails and it has a container, the node's agent
starts that container (subject to the agent's own allowlist), then vramstoker waits for the health check to pass. If it then
has a ``warm_path`` (argus-http), vramstoker calls that to load its model onto the GPU. This is what brings ComfyUI back
after an idle watcher left it down.

Evicting a resident frees its VRAM through its adapter (DESIGN.md, "Adapters"): Ollama is sent ``keep_alive: 0`` for
the model, ComfyUI ``POST /free`` (all its models: it is one resident), and an argus-http service its ``evict_path``
(GPU to CPU, kept warm) or ``unload_path``, and a llama.cpp router ``POST /models/unload`` for each model it runs. An
external service, vLLM, SGLang or a single-model llama.cpp server has no such route: one configured with
``evict_by: stop`` is freed by having its node's agent stop its container, a vLLM or SGLang configured with
``evict_by: sleep`` is put to sleep with its own route and woken by a warm or a lease (ADR-0031), and every other is
refused. A busy
resident is refused with 409, never interrupted. vramstoker then re-polls the node until the memory is back by the agent's
NVML view, and reports what the resident still holds: an unloaded
service often keeps its CUDA context (modernbert, about 94 MB) or allocator cache (Miso, about 2 GB), which only a
container restart returns.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import TYPE_CHECKING, Literal
from urllib.parse import quote

import httpx
import structlog
from argus_cortex.gpu_wire import ResidentActionReply, ResidentBusyReply
from pydantic import BaseModel, ValidationError

from vramstoker import declared
from vramstoker.broker.adapters.openai_server import SleepRefused
from vramstoker.broker.config import RegisteredService, ServiceConfig
from vramstoker.broker.resident_facts import RESIDUAL_SLACK_MB, no_unload, on_gpu, sleepable
from vramstoker.models import NodeState, Resident, ResidentSource

if TYPE_CHECKING:
    from vramstoker.broker.state import Broker

log = structlog.get_logger("vramstoker.actions")

WARM_POLL_S = 2.0

# Docker's own container-name rule. The name goes into the agent's URL path with the agent token: a '/', '..', '?' or
# '#' in it would point that token at another agent route, so anything else is refused before a request is made.
_CONTAINER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


class ActionError(RuntimeError):
    """The action could not be done. ``status`` is the HTTP status the API should answer with."""

    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.status = status


# The agent answers a stop once the container has stopped. It gives up first (agent/docker.py: MAX_STOP_TIMEOUT_S plus
# STOP_MARGIN_S), so its reason is what the operator reads.
AGENT_ACTION_TIMEOUT_S = 170.0


class WarmResult(BaseModel):
    service: str
    node: str
    started_container: bool = False  # the agent started it
    warmed: bool = False  # warm_path was called, or a sleeping vLLM or SGLang was woken
    model_state: str | None = None  # from the wake reply (ResidentActionReply), when the service sends one
    up: bool
    waited_s: float = 0.0
    detail: str | None = None


def _require_approval(svc: ServiceConfig) -> None:
    if isinstance(svc, RegisteredService) and not svc.approved:
        raise ActionError(
            f"{svc.id} is waiting for an operator to approve it (tenant {svc.tenant}): vramstoker sends it nothing yet",
            409,
        )


async def _start_container(broker: Broker, svc: ServiceConfig) -> None:
    await container_action(broker, svc, "start")


async def container_action(broker: Broker, svc: ServiceConfig, action: Literal["start", "stop", "restart"]) -> None:
    """Ask the node's agent to start, stop or restart *svc*'s container (the agent's own allowlist still applies)."""
    _require_approval(svc)
    if not svc.container or not _CONTAINER_NAME.fullmatch(svc.container):
        raise ActionError(f"cannot {action} {svc.id}: {svc.container!r} is not a container name", 409)
    node = broker.config.nodes.get(svc.node)
    if node is None:
        raise ActionError(f"cannot {action} {svc.container}: node {svc.node!r} is not known", 409)
    if not broker.registry.agent_token_allowed(svc.node, node.agent_url):
        raise ActionError(
            f"cannot {action} {svc.container}: node {svc.node!r} was added from Manage, and its agent has not yet "
            f"announced itself from {node.agent_url}, so vramstoker does not send it the agent token (ADR-0015). Start the "
            f"agent with VRAMSTOKER_AGENT_NODE={svc.node} and VRAMSTOKER_BROKER_URL set to this broker, or put the node in vramstoker.yaml",
            409,
        )
    token = declared.named(broker.config.agent_token_env)
    if not token:
        raise ActionError(
            f"cannot {action} {svc.container}: {broker.config.agent_token_env} is not set on the broker", 503
        )
    try:
        resp = await broker.client.post(
            f"{node.agent_url}/containers/{quote(svc.container, safe='')}/{action}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(10.0, read=AGENT_ACTION_TIMEOUT_S),
        )
    except httpx.ReadTimeout as exc:
        raise ActionError(
            f"agent on {svc.node} did not answer within {AGENT_ACTION_TIMEOUT_S:g}s: the {action} of {svc.container} "
            "may still complete"
        ) from exc
    except httpx.HTTPError as exc:
        raise ActionError(f"agent on {svc.node} unreachable: {exc}") from exc
    if resp.status_code != 200:
        try:
            body = resp.json()
        except ValueError:
            body = None
        # Not every refusal is the agent's own JSON object: a proxy's list, string or null body is shown as text.
        detail = body.get("detail") if isinstance(body, dict) else resp.text[:200]
        raise ActionError(f"agent on {svc.node} refused to {action} {svc.container}: HTTP {resp.status_code} {detail}")


def _reply[M: (ResidentActionReply, ResidentBusyReply)](resp: httpx.Response, model: type[M]) -> M | None:
    """The reply as the resident contract's model, or None when the service does not follow it yet."""
    try:
        return model.model_validate(resp.json())
    except (ValueError, ValidationError):
        return None


def _warm_room(broker: Broker, svc: ServiceConfig) -> None:
    """Refuse a warm the node has no room for: a model loading into a full card fails part way (an OOM that leaves the
    service holding memory in an error state) and can take a running job down with it."""
    state = broker.nodes.get(svc.node)
    if state is None or state.ledger is None:
        return
    base = f"{svc.node}/{svc.id}"
    seen = [mb for rid, mb in broker.peaks.items() if rid == base or rid.startswith(base + "/")]
    want = svc.warm_mb if svc.warm_mb is not None else max(seen, default=0)
    if not want:
        return
    ledger = state.ledger
    held = sum(r.vram_mb for r in state.residents if r.service == svc.id)
    need = want - held
    if need > ledger.admissible_mb:
        raise ActionError(
            f"{svc.node} has {ledger.admissible_mb} MB admissible and warming {svc.id} needs about {need} MB more "
            f"({want} MB warm, {held} MB held): free room first, or pass force=true",
            409,
        )


async def warm_service(
    broker: Broker, service_id: str, *, poll_s: float | None = None, force: bool = False
) -> WarmResult:
    poll_s = WARM_POLL_S if poll_s is None else poll_s
    svc = next((s for s in broker.config.services if s.id == service_id), None)
    if svc is None:
        raise ActionError(f"no service {service_id!r}", 404)
    if svc.adapter == "ollama":
        raise ActionError("an Ollama model is warmed by a lease naming it, not per service", 422)
    _require_approval(svc)
    if not force:
        _warm_room(broker, svc)
    adapter = broker.adapter(svc.id)
    result = WarmResult(service=svc.id, node=svc.node, up=False)

    reading = await adapter.read(broker.client)
    if not reading.up:
        if not svc.container:
            raise ActionError(f"{svc.id} is down ({reading.error}) and has no container to start", 503)
        await _start_container(broker, svc)
        result.started_container = True
        log.info("warm_started_container", service=svc.id, node=svc.node, container=svc.container)
        started = time.monotonic()
        deadline = started + broker.config.warm_timeout_s
        while not reading.up and time.monotonic() < deadline:
            await asyncio.sleep(poll_s)
            reading = await adapter.read(broker.client)
        result.waited_s = round(time.monotonic() - started, 1)
        if not reading.up:
            result.detail = f"started, but not answering after {broker.config.warm_timeout_s:g}s: {reading.error}"
            return result
    result.up = True

    if svc.adapter == "argus-http" and svc.warm_path:
        try:
            resp = await broker.client.post(
                f"{svc.base_url}{svc.warm_path}", headers=svc.headers(), timeout=httpx.Timeout(300.0)
            )
        except httpx.HTTPError as exc:
            raise ActionError(f"{svc.id} {svc.warm_path} failed: {exc}") from exc
        if resp.status_code == 409:
            busy = _reply(resp, ResidentBusyReply)
            running = f"{busy.active} running" if busy else resp.text[:200]
            raise ActionError(f"{svc.id} is busy ({running}): nothing was done; retry after the work finishes", 409)
        if resp.status_code >= 400:
            raise ActionError(f"{svc.id} {svc.warm_path}: HTTP {resp.status_code} {resp.text[:200]}")
        result.warmed = True
        reply = _reply(resp, ResidentActionReply)
        if reply is not None:
            result.model_state = reply.model_state
        else:
            log.warning("resident_off_contract", service=svc.id, route=svc.warm_path, body=resp.text[:200])
    if svc.evict_by == "sleep":
        await wake_service(broker, svc)
        result.warmed = True
    broker.stopped.pop(svc.id, None)  # up again: nothing left for residency to bring back
    if not result.started_container and not result.warmed:
        result.detail = "already up"
    log.info("warm_done", **result.model_dump())
    return result


async def wake_service(broker: Broker, svc: ServiceConfig) -> None:
    """Wake a vLLM or SGLang with ``evict_by: sleep``, then re-poll its node so the ledger counts its weights again.
    Does nothing to one that is awake."""
    _require_approval(svc)
    try:
        await broker.adapter(svc.id).wake(broker.client)
    except SleepRefused as exc:
        raise ActionError(str(exc)) from exc
    log.info("service_woken", service=svc.id, node=svc.node)
    if svc.node in broker.config.nodes:
        await _refresh(broker, svc.node)


# --- evict ---------------------------------------------------------------------------------------------------------

EvictMode = Literal["auto", "unload", "evict"]
EVICT_POLL_S = 1.0


class EvictResult(BaseModel):
    resident: str
    node: str
    service: str
    model: str | None = None
    # evict: GPU to CPU, kept warm in host RAM; unload: gone from both; stop: the agent stopped the container
    action: Literal["unload", "evict", "stop"]
    route: str  # what was called on the service (for a stop, the agent's container route)
    before_mb: int
    after_mb: int = 0  # what the resident holds now; 0 when it is gone
    residual_mb: int = 0  # still held although the model left the GPU: a CUDA context or allocator cache
    confirmed: bool = False  # the agent saw the memory come back (or the service reported the model off the GPU)
    model_state: str | None = None
    waited_s: float = 0.0
    reason: str | None = None  # who asked and why (manual, admission, idle-kill)
    detail: str | None = None


def find_resident(broker: Broker, resident_id: str) -> Resident | None:
    return next((r for r in broker.residents() if r.id == resident_id), None)


def _plan(
    svc: ServiceConfig, resident: Resident, mode: EvictMode
) -> tuple[Literal["unload", "evict", "stop"], str, dict | None]:
    """(action, route, JSON body) for evicting *resident* of *svc*."""
    if no_unload(resident):
        if svc.evict_by != "stop":
            what = {"external": "an external service", "llama-cpp": "not a llama.cpp router"}.get(
                svc.adapter, f"a {svc.adapter} server"
            )
            raise ActionError(f"{svc.id} is {what}: vramstoker cannot free it through an adapter", 422)
        if mode == "evict":
            raise ActionError(f"{svc.id} has no CPU stage: evicting it stops its container", 422)
        return "stop", f"/containers/{svc.container}/stop", None
    if sleepable(resident):
        if mode == "unload":
            raise ActionError(f"{svc.id} has no unload: evicting it puts it to sleep, its weights in host RAM", 422)
        return "evict", "", None  # the adapter names its route
    if resident.source == ResidentSource.LLAMA_CPP:
        if mode == "evict":
            raise ActionError("llama.cpp has no CPU stage: use unload", 422)
        if not _llama_models(resident):
            raise ActionError(f"{resident.id}: the router has no model loaded to unload", 422)
        return "unload", "/models/unload", None
    if resident.source == ResidentSource.OLLAMA:
        if mode == "evict":
            raise ActionError("Ollama has no CPU stage: use unload", 422)
        if not resident.model:
            raise ActionError(f"{resident.id}: no model name to unload", 422)
        return "unload", "/api/generate", {"model": resident.model, "keep_alive": 0}
    if resident.source == ResidentSource.COMFYUI:
        if mode == "evict":
            raise ActionError("ComfyUI has no CPU stage: use unload", 422)
        return "unload", "/free", {"unload_models": True, "free_memory": True}
    # argus-http
    if mode in ("auto", "evict") and svc.evict_path:
        return "evict", svc.evict_path, None
    if mode == "evict":
        raise ActionError(f"{svc.id} has no evict_path (GPU to CPU); use unload", 422)
    if not svc.unload_path:
        raise ActionError(f"{svc.id} has no unload_path", 422)
    return "unload", svc.unload_path, None


async def _refresh(broker: Broker, node: str) -> NodeState:
    try:
        return await broker.refresh(node)
    except LookupError as exc:  # state.UnknownNode: forgotten while this action ran
        raise ActionError(str(exc), 404) from None


def _freed(before: NodeState, now: NodeState, resident: Resident) -> bool:
    """NVML confirms it: the GPU's free memory rose by at least half of what the resident held. A service's own word
    (Ollama dropping the model from /api/ps, a model_state of unloaded) is not enough: its runner may still hold it.
    No footprint to measure against (0 MB) confirms nothing: half of nothing is met by free memory merely holding."""
    if not (now.reachable and before.gpu and now.gpu) or resident.vram_mb <= 0:
        return False
    return now.gpu.free_mb - before.gpu.free_mb >= resident.vram_mb / 2


async def evict_resident(
    broker: Broker,
    resident_id: str,
    *,
    mode: EvictMode = "auto",
    reason: str | None = None,
    confirm_s: float | None = None,
    poll_s: float | None = None,
) -> EvictResult:
    """Free *resident_id*'s VRAM through its adapter and wait (up to *confirm_s*) to see it come back."""
    known = find_resident(broker, resident_id)
    if known is None:
        raise ActionError(f"no resident {resident_id!r}", 404)
    baseline = await _refresh(broker, known.node)  # a fresh NVML figure to confirm against, and a fresh busy flag
    resident = next((r for r in baseline.residents if r.id == resident_id), None)
    if resident is None:
        raise ActionError(f"{resident_id} is no longer resident", 404)
    if resident.source == ResidentSource.PROCESS:
        raise ActionError(f"{resident_id} is an observed process: vramstoker has no adapter to evict it", 422)
    svc = next((s for s in broker.config.services if s.id == resident.service), None)
    if svc is None:  # pragma: no cover - a non-process resident always comes from a configured service
        raise ActionError(f"no service {resident.service!r}", 404)
    _require_approval(svc)
    if resident.busy:
        raise ActionError(f"{resident_id} is busy: nothing was done; retry after the work finishes", 409)
    action, route, body = _plan(svc, resident, mode)

    resp: httpx.Response | None = None
    if action == "stop":
        # Its clients fall back elsewhere (evict_by's premise); vramstoker cannot see its work in flight, so a stop only
        # follows the agent's idle reading: admission and idle-kill both wait for idle_s first.
        await container_action(broker, svc, "stop")
    elif sleepable(resident):
        adapter = broker.adapter(svc.id)
        route = adapter.sleep_route
        try:
            await adapter.sleep(broker.client)
        except SleepRefused as exc:
            if exc.busy:
                raise ActionError(f"{svc.id} is busy: nothing was done; retry after the work finishes", 409) from exc
            raise ActionError(str(exc)) from exc
    elif resident.source == ResidentSource.LLAMA_CPP:
        await _llama_unload(broker.client, svc, _llama_models(resident))
    else:
        try:
            if resident.source == ResidentSource.OLLAMA:  # keep_alive 0, through /api/embed for an embedding model
                route, resp = await _ollama_keep_alive(broker.client, svc, body or {}, 120.0)
            else:
                resp = await broker.client.post(
                    f"{svc.base_url}{route}", json=body, headers=svc.headers(), timeout=httpx.Timeout(120.0)
                )
        except httpx.HTTPError as exc:
            raise ActionError(f"{svc.id} {route} failed: {exc}") from exc
        if resp.status_code == 409:
            busy = _reply(resp, ResidentBusyReply)
            running = f"{busy.active} running" if busy else resp.text[:200]
            raise ActionError(f"{svc.id} is busy ({running}): nothing was done; retry after the work finishes", 409)
        if resp.status_code >= 400:
            raise ActionError(f"{svc.id} {route}: HTTP {resp.status_code} {resp.text[:200]}")

    result = EvictResult(
        resident=resident.id,
        node=resident.node,
        service=svc.id,
        model=resident.model,
        action=action,
        route=route,
        before_mb=resident.vram_mb,
        reason=reason,
    )
    if resp is not None and svc.adapter == "argus-http":
        reply = _reply(resp, ResidentActionReply)
        if reply is not None:
            result.model_state = reply.model_state
        else:
            log.warning("resident_off_contract", service=svc.id, route=route, body=resp.text[:200])

    confirm_s = broker.config.evict_confirm_s if confirm_s is None else confirm_s
    poll_s = EVICT_POLL_S if poll_s is None else poll_s
    started = time.monotonic()
    while True:
        state = await _refresh(broker, resident.node)
        now = next((r for r in state.residents if r.id == resident.id), None)
        if _freed(baseline, state, resident) or time.monotonic() - started >= confirm_s:
            break
        await asyncio.sleep(poll_s)
    result.waited_s = round(time.monotonic() - started, 1)
    result.after_mb = now.vram_mb if now else 0
    result.confirmed = _freed(baseline, state, resident)
    if now is not None and result.model_state is None:
        result.model_state = now.detail.get("model_state")
    # The service took the call: what it holds now is its floor until it loads something again, confirmed or not.
    # Without this, ComfyUI at a few hundred MB after /free (which frees nothing more) would be evicted every minute.
    # Not for an Ollama model still listed unconfirmed, though: it is still loaded (a slow or refused unload), and
    # recording its full size would make it count as evicted, so idle-kill would never try it again.
    # Nor for anything that grew during the wait or says it is on the GPU: a request loaded the model meanwhile
    # (rtx4060/xtts, 2026-11-21: 146 MB on the CPU, unload sent, 1970 MB back on the GPU, written off as its floor).
    loaded = now is not None and (now.vram_mb > result.before_mb + RESIDUAL_SLACK_MB or on_gpu(now))
    if not loaded and (result.confirmed or now is None or resident.source != ResidentSource.OLLAMA):
        broker.residuals[resident.id] = result.after_mb
    if (node_state := broker.nodes.get(resident.node)) is not None:
        broker.residency.annotate(node_state)  # the policy view now knows it is evicted
    if result.confirmed:
        result.residual_mb = result.after_mb
        if result.residual_mb:
            result.detail = f"{result.residual_mb} MB still held (CUDA context or allocator cache): a restart frees it"
    else:
        result.detail = f"memory not seen back after {confirm_s:g}s ({result.after_mb} of {result.before_mb} MB held)"
    log.info("resident_evicted", **result.model_dump())
    return result


def _llama_models(resident: Resident) -> list[str]:
    """Every model the router has a process for, a sleeping one's included (it still holds a CUDA context)."""
    return [*resident.detail.get("models", []), *resident.detail.get("sleeping", [])]


async def _llama_unload(client: httpx.AsyncClient, svc: ServiceConfig, models: list[str]) -> None:
    """Unload each of *models* from a llama.cpp router, waiting for its process to exit."""
    for model in models:
        try:
            resp = await client.post(
                f"{svc.base_url}/models/unload",
                params={"wait": "1"},
                json={"model": model},
                headers=svc.headers(),
                timeout=httpx.Timeout(120.0),
            )
        except httpx.HTTPError as exc:
            raise ActionError(f"{svc.id} /models/unload of {model} failed: {exc}") from exc
        # Gone by itself since the poll (the router's own LRU, another client): that is what was wanted.
        if resp.status_code >= 400 and "model is not running" not in resp.text:
            raise ActionError(f"{svc.id} /models/unload of {model}: HTTP {resp.status_code} {resp.text[:200]}")


async def _ollama_keep_alive(
    client: httpx.AsyncClient, svc: ServiceConfig, body: dict, timeout_s: float
) -> tuple[str, httpx.Response]:
    """POST a promptless *body* (model, keep_alive) to *svc*'s Ollama: (route, response).

    ``/api/generate`` serves completion models. Ollama checks a model's capabilities before it schedules the runner, so
    an embedding-only model (nomic-embed-text) answers 400 "does not support generate" there and its keep_alive never
    changes; that model gets the same call through ``/api/embed`` with an empty input, which loads or keeps it and
    embeds nothing."""
    timeout = httpx.Timeout(timeout_s)
    resp = await client.post(f"{svc.base_url}/api/generate", json=body, headers=svc.headers(), timeout=timeout)
    if resp.status_code == 400 and "does not support generate" in resp.text:
        embed = {**body, "input": ""}
        return "/api/embed", await client.post(
            f"{svc.base_url}/api/embed", json=embed, headers=svc.headers(), timeout=timeout
        )
    return "/api/generate", resp


async def set_keep_alive(broker: Broker, resident: Resident, keep_alive: str | int, *, timeout_s: float = 60.0) -> None:
    """Set a loaded Ollama model's keep_alive (``-1`` pins it). Ollama resets the model's timer to this.

    The request carries the context the model is loaded with: Ollama reloads a model for a request whose ``num_ctx``
    differs, so a bare call reloaded a model its caller had loaded with a larger context (SingGuard at 16384 on
    rtx4060), and the caller's next request reloaded it back, about once a minute while it was pinned. For a model that
    is not loaded (residency restoring a pin, #35) the same call loads it, at the context it had.
    """
    svc = next((s for s in broker.config.services if s.id == resident.service), None)
    if svc is None:  # a pin restored for a service the config no longer has
        raise ActionError(f"unknown service {resident.service!r} for {resident.model}", 404)
    _require_approval(svc)
    body: dict = {"model": resident.model, "keep_alive": keep_alive}
    if ctx := resident.detail.get("context_length"):
        body["options"] = {"num_ctx": ctx}
    try:
        _, resp = await _ollama_keep_alive(broker.client, svc, body, timeout_s)
    except httpx.HTTPError as exc:
        raise ActionError(f"{svc.id} keep_alive for {resident.model} failed: {exc}") from exc
    if resp.status_code >= 400:
        raise ActionError(f"{svc.id} keep_alive for {resident.model}: HTTP {resp.status_code} {resp.text[:200]}")
