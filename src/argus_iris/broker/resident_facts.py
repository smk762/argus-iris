"""Facts about a resident that both residency and the actions read, kept apart so neither imports the other for them."""

from __future__ import annotations

from argus_iris.models import Resident

RESIDUAL_SLACK_MB = 64  # a resident within this of what its last eviction left is still evicted


def on_gpu(r: Resident) -> bool:
    """The service says its model holds VRAM now (cortex's ``ResidentHealth.on_gpu``). False when it says nothing."""
    return r.detail.get("model_state") == "gpu"
