"""Every variable the broker, the agent and the ``vramstoker`` command read, declared once (cortex ADR-0010).
``.env.example`` is generated from :data:`SETTINGS`, and CI fails when the two differ (``make env-example``).

**Names.** ``VRAMSTOKER_<NAME>``, as ADR-0033 decided, not cortex ADR-0010's ``ARGUS_<SERVICE>_<NAME>``. A setting that
existed as ``IRIS_<NAME>`` has that as its alias; one added since the rename has none. ``ARGUS_GPU_BROKER_*`` belongs to
argus-cortex and keeps its name.

**Only the process environment is read**, never the suite file, unlike a plain ``Setting``: the agent reads no env file
(ADR-0029), and the broker takes from its own only the tokens its config names, which ``vramstoker serve`` copies into
the environment (ADR-0011). So a variable in a file shared by a host's services cannot change what either one does.

**Not here:** what only compose or ``scripts/deploy/`` reads (``deploy/.env.example``, the scripts' headers), and what
argus-cortex reads itself (``ARGUS_ENV_FILE``, ``ARGUS_PEER``, ``ARGUS_BUILD``). ``cli.py`` spells its options'
variables out, because ``vramstoker version`` runs on an install without argus-cortex; ``tests/test_declared.py`` keeps
them the same as these.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from argus_cortex.server import TRUTHY
from argus_cortex.settings import Setting

from vramstoker import legacy

_BROKER = "Broker (vramstoker serve)"
_TOKENS = "Tokens (under Docker use the token files, never a container's environment: docs/operating.md)"
_AGENT = "Agent (vramstoker agent, on each GPU host)"
_BOTH = "Broker and agent"
_BENCH = "Benchmark command (vramstoker bench)"


@dataclass(frozen=True)
class EnvSetting(Setting):
    """A :class:`Setting` read from the process environment only. Blank is unset, as it is for ``Setting``.

    Reading an old name logs nothing here: :func:`vramstoker.legacy.notices` says it once at start.
    """

    def _in_environment(self) -> tuple[str, str] | None:
        for name in (self.name, *self.aliases):
            if value := named(name):
                return name, value
        return None

    def get(self) -> str | None:
        found = self._in_environment()
        return found[1] if found else self.default

    def source(self) -> str | None:
        if found := self._in_environment():
            return f"env:{found[0]}"
        return "default" if self.default is not None else None


def named(name: str) -> str:
    """The value of a variable whose name comes from the broker's config (``caller_token_env``, ``agent_token_env``,
    ``operator_token_env``, a service's ``token_env``), so it cannot be declared; ``""`` when unset or blank."""
    return os.environ.get(name, "").strip()


def is_on(setting: Setting) -> bool:
    """Whether an opt-in switch is on. Anything unrecognised is off, the safe side of a switch that opens something;
    for one that holds vramstoker back use ``argus_cortex.server.env_flag``, which refuses it."""
    return (setting.get() or "").lower() in TRUTHY


def _own(name: str, help: str, **kw) -> EnvSetting:  # noqa: A002, ANN003 - Setting's own field names
    """One of vramstoker's variables that was ``IRIS_<NAME>`` before the rename. A new setting gets no old name."""
    new = legacy.ENV_PREFIX + name
    return EnvSetting(new, help, aliases=(legacy.OLD_ENV_PREFIX + name,), **kw)


# ── Broker ───────────────────────────────────────────────────────────
CONFIG = _own(
    "CONFIG",
    "Path of the broker's YAML config, as `serve --config`. Required. Start from deploy/vramstoker.example.yaml.",
    example="./vramstoker.yaml",
    section=_BROKER,
)
POLICY = _own(
    "POLICY",
    "Path of the residency policy (idle-kill, keepalive), as `serve --policy`. Unset: no policy.",
    example="./policy.yaml",
    section=_BROKER,
)
HOST = _own(
    "HOST",
    "The address the broker listens on. Reaching the port is host access: read SECURITY.md before opening it.\n"
    "The image sets 0.0.0.0, inside the container only.",
    default="127.0.0.1",
    section=_BROKER,
)
PORT = _own("PORT", "The broker's port.", default="8120", section=_BROKER)
STATE_DIR = _own(
    "STATE_DIR",
    "Where registrations and generated tokens are kept. Overrides the config's state_dir. Neither set: in memory.",
    example="/var/lib/vramstoker",
    section=_BROKER,
)
REPORT_ONLY = _own(
    "REPORT_ONLY",
    "1 makes a broker that reports and never acts, whatever its files say: no rule enforced, admission observe, and\n"
    "manual warm and evict refused. A value that is not a yes or a no stops the broker from starting.",
    default="0",
    section=_BROKER,
)
INGRESS = _own(
    "INGRESS",
    "1 only behind a proxy that authenticates the user and adds the bearer tokens itself (the Home Assistant add-on,\n"
    "ADR-0017), and only while that proxy is the one way to reach the port.",
    default="0",
    section=_BROKER,
)
PAIRING_URL = _own(
    "PAIRING_URL",
    "The address other machines use for this broker, for the dashboard's pairing command. `none`: it has none yet.\n"
    "Unset: the dashboard works it out from the page's own address.",
    example="http://192.0.2.10:8120",
    section=_BROKER,
)
ZEROCONF = _own(
    "ZEROCONF",
    "1 advertises the broker on the LAN (ADR-0018). Nothing is sent while it listens on a loopback address.",
    default="0",
    section=_BROKER,
)
ZEROCONF_NAME = _own(
    "ZEROCONF_NAME", "The name it is advertised under. Unset: the host name.", example="gpu-broker", section=_BROKER
)
GENERATE_CALLER_TOKEN = _own(
    "GENERATE_CALLER_TOKEN",
    "1, and only 1, makes the caller and operator tokens in the state directory at first start when none is set\n"
    "(ADR-0014). `vramstoker token` prints them.",
    default="0",
    section=_BROKER,
)

# ── Tokens ───────────────────────────────────────────────────────────
CALLER_TOKEN = EnvSetting(
    "ARGUS_GPU_BROKER_TOKEN",
    "The caller token: leases, tenants, warm and evict need it, and are closed while it is unset. The config's\n"
    "caller_token_env can name another variable.",
    secret=True,
    section=_TOKENS,
)
OPERATOR_TOKEN = _own(
    "OPERATOR_TOKEN",
    "The operator token: the dashboard's Manage tab and the /operator routes, closed while it is unset. The config's\n"
    "operator_token_env can name another variable.",
    secret=True,
    section=_TOKENS,
)
AGENT_TOKEN = _own(
    "AGENT_TOKEN",
    "The agent token, the same value on the broker and on every agent. Without it an agent samples, and takes no\n"
    "container action and announces nothing. On the broker, the config's agent_token_env can name another variable.",
    secret=True,
    section=_TOKENS,
)
AGENT_TOKEN_FILE = _own(
    "AGENT_TOKEN_FILE",
    "Agent: a file holding only the agent token, mode 600 (ADR-0029), read when VRAMSTOKER_AGENT_TOKEN is unset.\n"
    "`vramstoker agent-token` writes it, to the path below when this is unset.",
    example="/etc/vramstoker-agent/token",
    section=_TOKENS,
)
AGENT_READ_TOKEN = _own(
    "AGENT_READ_TOKEN",
    "Broker: a token that reads agents' /snapshot and can do nothing else (ADR-0024), for a staging broker. Unset, it\n"
    "is derived from the agent token.",
    secret=True,
    section=_TOKENS,
)

# ── Agent ────────────────────────────────────────────────────────────
AGENT_NODE = _own(
    "AGENT_NODE", "A short name for this host's GPU. Unset: the host name.", example="rtx3090", section=_AGENT
)
AGENT_HOST = _own(
    "AGENT_HOST",
    "The address the agent listens on. It holds the Docker socket, so reaching the port is host access. The image\n"
    "sets 0.0.0.0, inside the container only.",
    default="127.0.0.1",
    section=_AGENT,
)
AGENT_PORT = _own("AGENT_PORT", "The agent's port.", default="9110", section=_AGENT)
AGENT_CONTAINERS = _own(
    "AGENT_CONTAINERS",
    "Comma-separated containers the broker may start, stop and restart on this host. It also needs the agent token.\n"
    "Unset: none. The broker's config cannot widen this.",
    example="comfyui",
    section=_AGENT,
)
AGENT_MANAGE_LABEL = _own(
    "AGENT_MANAGE_LABEL",
    "1 also allows containers labelled vramstoker.manage=true; any other value is the label key to look for.",
    default="0",
    section=_AGENT,
)
BROKER_URL = _own(
    "BROKER_URL",
    "The broker to announce this node to, so that it needs no broker config. Needs the agent token.",
    example="http://192.0.2.10:8120",
    section=_AGENT,
)
AGENT_URL = _own(
    "AGENT_URL",
    "This agent's address, when the broker cannot reach it at the one the announcement comes from.",
    example="http://192.0.2.11:9110",
    section=_AGENT,
)
AGENT_GPU = _own("AGENT_GPU", "The NVML index of the GPU this node announces.", default="0", section=_AGENT)
AGENT_POLL_S = _own("AGENT_POLL_S", "Seconds between GPU samples.", default="5", section=_AGENT)
AGENT_IDLE_UTIL_PCT = _own(
    "AGENT_IDLE_UTIL_PCT",
    "GPU utilisation, in percent, at or below which a process counts as idle.",
    default="5",
    section=_AGENT,
)
AGENT_DOCKER_SOCKET = _own("AGENT_DOCKER_SOCKET", "The Docker socket.", default="/var/run/docker.sock", section=_AGENT)
AGENT_PROC = _own("AGENT_PROC", "Where the host's procfs is.", default="/proc", section=_AGENT)
AGENT_CGROUP_ROOT = _own(
    "AGENT_CGROUP_ROOT", "Where the host's cgroup filesystem is.", default="/sys/fs/cgroup", section=_AGENT
)

# ── Both ─────────────────────────────────────────────────────────────
ALLOWED_HOSTS = _own(
    "ALLOWED_HOSTS",
    "More DNS names to answer to, comma-separated; *.example.ts.net for a suffix, * for any. IP addresses, localhost,\n"
    "single-label names and .local, .lan, .internal and .home.arpa are always answered (ADR-0023).",
    example="gpu.example.ts.net",
    section=_BOTH,
)
LEGACY_METRICS = EnvSetting(
    legacy.OLD_METRICS_ENV,
    "0 stops serving each metric a second time under its iris_* name (ADR-0033).",
    default="1",
    section=_BOTH,
)

# ── Benchmark ────────────────────────────────────────────────────────
GPU_BROKER_URL = EnvSetting(
    "ARGUS_GPU_BROKER_URL",
    "The broker to ask, as `bench --broker`.",
    default="http://127.0.0.1:8120",
    section=_BENCH,
)

SETTINGS: tuple[EnvSetting, ...] = tuple(v for v in list(globals().values()) if isinstance(v, EnvSetting))
