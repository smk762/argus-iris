"""Facts about a resident that both residency and the actions read, kept apart so neither imports the other for them."""

from __future__ import annotations

from vramstoker.models import Resident, ResidentSource

RESIDUAL_SLACK_MB = 64  # a resident within this of what its last eviction left is still evicted
# Adapters whose resident is the whole server, with no model of its own: ``detail.models`` names what it has loaded.
ONE_PER_SERVER = frozenset({ResidentSource.LLAMA_CPP, ResidentSource.VLLM, ResidentSource.SGLANG})


def on_gpu(r: Resident) -> bool:
    """The service says its model holds VRAM now (cortex's ``ResidentHealth.on_gpu``). False when it says nothing."""
    return r.detail.get("model_state") == "gpu"


SLEEPERS = frozenset({ResidentSource.VLLM, ResidentSource.SGLANG})


def sleepable(r: Resident) -> bool:
    """A vLLM or SGLang whose service says ``evict_by: sleep``: vramstoker frees it by putting it to sleep (ADR-0031)."""
    return r.source in SLEEPERS and r.detail.get("sleepable") is True


def no_unload(r: Resident) -> bool:
    """A service resident with no route vramstoker calls to free it: an external service, a vLLM or SGLang vramstoker may not put
    to sleep, or a llama-server that is not (known to be) a router. Only stopping its container does, where the
    service says ``evict_by: stop``."""
    if r.source == ResidentSource.LLAMA_CPP:
        return r.detail.get("server_mode") != "router"
    if r.source in SLEEPERS:
        return not sleepable(r)
    return r.source == ResidentSource.EXTERNAL
