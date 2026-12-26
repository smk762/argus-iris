"""The names this project had as argus-iris, still accepted (ADR-0033).

An install made for argus-iris keeps working on a vramstoker image without being edited: its ``IRIS_*`` variables,
its ``argus-iris`` command, its ``argus.iris.manage`` label, and whatever reads the ``iris_*`` metrics or browses for
``_argus-iris._tcp``. Every old name is here, so removing them later is deleting this module and its callers.

The agent read token's derivation (:mod:`vramstoker.agent_read`) keeps its ``argus-iris`` label for good and is not
part of this: a broker and an agent on different releases must derive the same token.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable, Iterator, MutableMapping
from pathlib import Path

ENV_PREFIX = "VRAMSTOKER_"
OLD_ENV_PREFIX = "IRIS_"
OLD_COMMAND = "argus-iris"
OLD_MANAGE_LABEL = "argus.iris.manage"
OLD_SERVICE_TYPE = "_argus-iris._tcp.local."
# What /health reports as ``service``. Clients check it before they trust the rest of the reply (the Home Assistant
# integration refuses any other value), so it is part of read surface 1 and changes only with a new major.
HEALTH_SERVICE = "argus-iris"
METRIC_PREFIX = "vramstoker_"
OLD_METRIC_PREFIX = "iris_"
# Set to 0 to stop serving each metric a second time under its iris_* name.
OLD_METRICS_ENV = "VRAMSTOKER_LEGACY_METRICS"
UPGRADING = "docs/upgrading-from-argus-iris.md"

# The old variables adopt_env copied, for the one notice at start.
adopted: list[str] = []


def old_env_name(name: str) -> str | None:
    """``IRIS_X`` for ``VRAMSTOKER_X``; ``None`` for a name that never had the old prefix."""
    return OLD_ENV_PREFIX + name.removeprefix(ENV_PREFIX) if name.startswith(ENV_PREFIX) else None


def adopt_env(environ: MutableMapping[str, str] | None = None) -> list[str]:
    """Copy each ``IRIS_X`` to ``VRAMSTOKER_X`` where that one is unset or blank; return the old names copied.

    The new name wins when both are set. The old variable stays, so a config that names it outright
    (``agent_token_env: IRIS_AGENT_TOKEN``) still finds it.
    """
    env = os.environ if environ is None else environ
    copied = []
    for old in sorted(n for n in env if n.startswith(OLD_ENV_PREFIX)):
        new = ENV_PREFIX + old.removeprefix(OLD_ENV_PREFIX)
        if env[old].strip() and not env.get(new, "").strip():
            env[new] = env[old]
            copied.append(old)
    if environ is None:
        adopted.extend(n for n in copied if n not in adopted)
    return copied


def notices(argv0: str | None = None) -> list[str]:
    """What to tell the operator at start about the old names this process was given. Names only, never a value."""
    out = []
    if Path(sys.argv[0] if argv0 is None else argv0).name == OLD_COMMAND:
        out.append(f"the {OLD_COMMAND} command is now vramstoker; the old name will be removed ({UPGRADING})")
    if adopted:
        out.append(
            f"read as {ENV_PREFIX}*: {', '.join(adopted)}. Rename them; the {OLD_ENV_PREFIX}* names will be removed "
            f"({UPGRADING})"
        )
    return out


def old_metrics_enabled() -> bool:
    from vramstoker import declared  # noqa: PLC0415 - it needs argus-cortex, which `vramstoker version` runs without

    return declared.LEGACY_METRICS.get().lower() not in {"0", "false", "no", "off"}


def with_old_metric_names(families: Iterable) -> Iterator:
    """Each ``vramstoker_*`` metric family, followed by the same samples under its ``iris_*`` name."""
    from prometheus_client.core import Metric  # noqa: PLC0415
    from prometheus_client.samples import Sample  # noqa: PLC0415

    both = old_metrics_enabled()
    for family in families:
        yield family
        if not both or not family.name.startswith(METRIC_PREFIX):
            continue
        old = Metric(
            OLD_METRIC_PREFIX + family.name.removeprefix(METRIC_PREFIX),
            f"{family.documentation} (old name of {family.name})",
            family.type,
        )
        old.samples = [
            Sample(OLD_METRIC_PREFIX + s.name.removeprefix(METRIC_PREFIX), s.labels, s.value, s.timestamp, s.exemplar)
            for s in family.samples
        ]
        yield old
