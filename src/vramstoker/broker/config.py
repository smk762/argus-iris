"""Broker configuration: the nodes, their agents, and the services vramstoker reads through adapters.

Loaded from the YAML file named by ``VRAMSTOKER_CONFIG`` (see ``deploy/vramstoker.example.yaml``). Policy (windows, keepalive,
idle-kill) and tenant manifests are later rollout steps and get their own files.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit, urlunsplit

import yaml
from argus_cortex.peers import PEER_NAME_PATTERN
from argus_cortex.server import env_flag
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from vramstoker import declared

DEFAULT_HEADROOM_MB = 512

# Same rule as argus-cortex's TenantResident.RoutePath: an absolute path joined to base_url, never a URL.
RoutePath = Annotated[str, Field(pattern=r"^/\S*$", max_length=200)]


# Not a peer's name: GET /directory/sd is the Prometheus service discovery, so a lookup of a peer called "sd" would
# get that document.
RESERVED_PEER_NAMES = frozenset({"sd"})


class NodeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_url: str
    reserve_mb: int = 0  # memory vramstoker never hands out (rtx3090's desktop display)
    headroom_mb: int = DEFAULT_HEADROOM_MB  # CUDA contexts and estimates that run small
    gpu: int = 0  # NVML index on the host; one node is one GPU
    # The agent runs on the broker's own machine, so a port its containers publish only on loopback is the broker's
    # loopback too (ADR-0028). Never guessed from agent_url: a tunnel to another host also ends on 127.0.0.1 (#249).
    same_machine: bool = False

    @field_validator("agent_url")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.rstrip("/")


class ServiceConfig(BaseModel):
    """A service on a node that holds residents, read through an adapter."""

    model_config = ConfigDict(extra="forbid")

    id: str
    node: str
    # external: a service outside the suite (Immich's ML server) read for up/down only, through health_path; its VRAM
    # is attributed through `container` like any other.
    adapter: Literal["comfyui", "ollama", "llama-cpp", "vllm", "sglang", "argus-http", "external"]
    base_url: str
    # More lease target names this service answers (#40), beside its id and adapter: ``serves: [xtts]`` lets a lease
    # for target ``xtts`` be placed on it too, so one target can have a service on each of several nodes.
    serves: list[str] = Field(default_factory=list)
    # Container name on the node, to match the agent's GPU processes to this service (and, later, to warm it).
    container: str | None = None
    # argus-http lifecycle routes, named as in argus-cortex's TenantResident (the resident
    # contract). unload frees VRAM and RAM; evict moves GPU -> CPU where the service has a CPU stage.
    health_path: RoutePath = "/health"
    unload_path: RoutePath | None = "/admin/unload"
    evict_path: RoutePath | None = None
    warm_path: RoutePath | None = None
    # VRAM the service takes once warm. A manual warm is refused while the node cannot admit it; unset, vramstoker uses the
    # most it has seen the service hold since the broker started. The crowded-out check (#40) takes the larger of the
    # two, and the broker logs resident_over_warm_mb once when the service holds more than this.
    warm_mb: int | None = Field(default=None, ge=0)
    # Name of an environment variable holding a bearer token sent on every request to this service (rag-chat's
    # resident gateway needs one even for reads; ARGUS_ADMIN_TOKEN guards /admin/*). Never the token itself.
    token_env: str | None = None
    # external, or a single-model llama-cpp server (a router is freed through its unload route instead): how vramstoker may
    # free it. None: it cannot (observe only; an evict is refused). "stop": the node's
    # agent stops the container (its own VRAMSTOKER_AGENT_CONTAINERS allowlist still applies) and a warm starts it again.
    # For a service whose clients fall back elsewhere when it is down (Immich to its CPU ML), so a stop costs speed,
    # not an outage. Admission stops it only while a policy rule matching it says `enforce: true`.
    # "sleep" (vllm and sglang only, ADR-0031): vramstoker moves the weights to host RAM with the server's own route (vLLM
    # sleep mode, SGLang release_memory_occupation) and wakes it when it grants a lease there, or on a warm. The
    # server keeps running but serves nothing while asleep, so this is for a server whose clients take leases.
    evict_by: Literal["stop", "sleep"] | None = None

    @model_validator(mode="after")
    def _check_evict_by(self) -> ServiceConfig:
        if self.evict_by == "sleep":
            if self.adapter not in ("vllm", "sglang"):
                raise ValueError(f"{self.id}: evict_by: sleep needs adapter: vllm or sglang")
        elif self.evict_by and (self.adapter not in ("external", "llama-cpp", "vllm", "sglang") or not self.container):
            raise ValueError(
                f"{self.id}: evict_by: stop needs adapter: external, llama-cpp, vllm or sglang, and a container"
            )
        return self

    @property
    def pending(self) -> bool:
        """Waiting for an operator's approval (ADR-0025): not placed on, evicted or acted on."""
        return False

    @property
    def this_machine_only(self) -> bool:
        """Published only on the broker machine's loopback (ADR-0028): hidden from remote callers."""
        return False

    def answers(self, target: str | None) -> bool:
        """A lease for service target *target* may be placed on this service."""
        return target is not None and target in (self.id, self.adapter, *self.serves)

    def headers(self) -> dict[str, str]:
        # Stripped: a trailing newline makes an illegal header, and the client's error for that quotes the token into
        # the service's ``error`` on the read routes.
        token = declared.named(self.token_env) if self.token_env else ""
        return {"Authorization": f"Bearer {token}"} if token else {}

    @field_validator("base_url")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.rstrip("/")


class RegisteredService(ServiceConfig):
    """A service vramstoker learned from a registered tenant manifest's resident, not from this file.

    Its node and ``base_url`` are resolved from the node agents' container inventories, never taken from the caller:
    the host is always the node's own agent host. It authenticates with the admin token its tenant sent when it
    registered (``X-Argus-Admin-Token``), and only that: an operator's ``token_env`` is never sent to a host that
    registered itself.
    """

    origin: Literal["tenant"] = "tenant"
    tenant: str
    resident: str  # the manifest resident's name
    managed: bool | None = None  # the node's agent would start or restart its container; None: agent does not say
    approved: bool = False  # an operator let vramstoker send it requests, at this address and on these paths (ADR-0025)
    _token: str | None = PrivateAttr(default=None)
    # Its port is published only on the broker machine's loopback: callers elsewhere cannot use it (ADR-0028). Set at
    # each placement from the agent's inventory, never stored.
    _this_machine_only: bool = PrivateAttr(default=False)

    @property
    def this_machine_only(self) -> bool:
        return self._this_machine_only

    @property
    def pending(self) -> bool:
        return not self.approved

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    def with_token(self, token: str | None) -> RegisteredService:
        self._token = token
        return self


class OperatorService(ServiceConfig):
    """A service an operator added from the dashboard (``PUT /operator/services/{id}``), kept in the broker's state
    directory, not this file (ADR-0015). The config file wins: an operator service never takes a configured id.

    Its token is the value the operator gave, kept with it (mode 0600) and never shown back; ``token_env`` is refused,
    so a form cannot point an existing secret (the agent token, another service's) at a host it names.
    """

    origin: Literal["operator"] = "operator"
    _token: str | None = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _no_token_env(self) -> OperatorService:
        if self.token_env:
            raise ValueError("token_env is for the config file; an operator service takes its token as a value")
        return self

    @field_validator("base_url")
    @classmethod
    def _http_url(cls, v: str) -> str:
        parts = urlsplit(v)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            raise ValueError("base_url must be an http(s) URL with a host and no credentials")
        if parts.query or parts.fragment:
            raise ValueError("base_url takes no query or fragment")
        try:
            _ = parts.port
        except ValueError:
            raise ValueError("base_url's port must be a number from 0 to 65535") from None
        return v.rstrip("/")

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    def with_token(self, token: str | None) -> OperatorService:
        self._token = token
        return self


class TenantConfig(BaseModel):
    """A tenant's own processes on the GPU nodes (#36): what links a ``process`` resident to the tenant leasing for it."""

    model_config = ConfigDict(extra="forbid")

    # Container names (fnmatch) that run this tenant's work, e.g. ["argus-cull-argus-curator-1", "studio-rec-*"].
    # Deployment-specific, so here rather than in the tenant manifest. A process resident whose compose service is
    # the tenant's name is linked without an entry.
    containers: list[str] = Field(default_factory=list)


class BrokerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    poll_s: float = Field(5.0, gt=0, allow_inf_nan=False)
    agent_timeout_s: float = Field(3.0, gt=0, allow_inf_nan=False)
    nodes: dict[str, NodeConfig]
    services: list[ServiceConfig] = Field(default_factory=list)
    # Browser origins allowed to make state-changing requests (the Studio page). Non-browser clients are unaffected.
    trusted_origins: list[str] = Field(default_factory=list)
    # Env vars holding the tokens (never the tokens themselves). The caller token is what argus-cortex's client sends
    # (ARGUS_GPU_BROKER_TOKEN); manual actions are disabled until it is set. The agent token is sent to the agents.
    caller_token_env: str = declared.CALLER_TOKEN.name
    agent_token_env: str = declared.AGENT_TOKEN.name
    # The operator token guards the /operator routes, which change vramstoker's own services and nodes and probe addresses
    # from the broker. Callers never need it: a service holding the caller token cannot redirect vramstoker (ADR-0015).
    operator_token_env: str = declared.OPERATOR_TOKEN.name
    # How long a warm waits for a started service to answer its health check.
    warm_timeout_s: float = Field(180.0, gt=0, le=900)
    # How long an evict waits to see the memory come back on the agent's NVML view.
    evict_confirm_s: float = Field(30.0, gt=0, le=300)
    # Admission: "observe" grants every lease at once and records whether it would have fit; "enforce" queues leases
    # that do not fit, spills to the next candidate node, and evicts idle residents to make room (DESIGN.md).
    admission: Literal["observe", "enforce"] = "observe"
    # A resident must have been idle this long before admission evicts it (so a model is not evicted between two
    # requests of one conversation).
    admission_min_idle_s: float = Field(60.0, ge=0)
    # A resident of the request's own class is evicted only once it has been idle, and loaded, this long: so two
    # tenants of one class cannot ping-pong a card between their models.
    admission_same_class_idle_s: float = Field(300.0, ge=0)
    # Resident ids (fnmatch patterns) admission never evicts, e.g. "rtx4060/ollama-rtx4060/hf.co/inclusionAI/SingGuard-*".
    # The policy file of rollout step 4 adds windows; this is the always-pinned part.
    pinned: list[str] = Field(default_factory=list)
    # A granted lease that keeps heartbeating but shows no GPU activity this long (its resident never busy or used,
    # no progress, stage or peak VRAM change) is marked stalled; while a queued lease waits on its node, its heartbeats
    # ask it to yield. None: never. A keepalive loop that outlives its work otherwise holds the reservation forever.
    lease_stall_s: float | None = Field(1800.0, gt=0)
    # Also take the reservation back from a stalled lease that blocks a queued one (it ends refused, "reclaimed"),
    # once it has ignored the yield for lease_stall_s / 2 more.
    lease_stall_reclaim: bool = False
    # Preemption by priority (ADR-0022), with admission "enforce" only: a queued lease that neither fits nor has an
    # eviction plan asks preemptible leases of a lower class on a node to yield. False: vramstoker only logs whom it would ask.
    preempt_by_priority: bool = False
    # A lease asked to yield for a higher class ends this long after the first heartbeat reply that asked it.
    yield_grace_s: float = Field(120.0, gt=0, le=3600)
    # The highest class a tenant with no manifest may ask for: a higher one is clamped down to it, as a manifest's
    # kind clamps its own tenant's. "realtime" is meant for a tenant whose manifest declares it (a2f), so the default
    # keeps a caller holding only the shared token from claiming it.
    unregistered_priority_ceiling: Literal["realtime", "interactive", "batch", "background"] = "interactive"
    # Tenant name -> its own containers. Admission counts the VRAM a tenant's own process already holds toward that
    # tenant's in-process leases, and never evicts a tenant's residents for its own lease (#36).
    tenants: dict[str, TenantConfig] = Field(default_factory=dict)
    # How often the residency policy (VRAMSTOKER_POLICY: idle-kill, keepalive, restart) is acted on.
    residency_s: float = Field(15.0, gt=0)
    # Self-registration. A tenant's manifest residents become services once a node agent reports their container
    # (node and published port found from its inventory), and agents that announce themselves (POST /nodes, with the
    # agent token) become nodes. Entries in this file win over both.
    register_services: bool = True
    register_nodes: bool = True
    # A registration not renewed this long is "lapsed": its services stay while their containers exist (a stopped
    # container can still be warmed) and go once the container is removed. cortex's client renews every 300 s.
    # At most ten years: a date that far back is still a date, and `.inf` is not one.
    registration_ttl_s: float = Field(900.0, gt=0, le=315_360_000)
    # Where registrations (manifests, the admin tokens they came with, announced nodes) are kept across restarts.
    # VRAMSTOKER_STATE_DIR overrides it; unset, they live in memory and clients re-register within registration_ttl_s.
    state_dir: str | None = None
    # Service directory (#48): containers labelled argus.peer on any node, read from the agents' inventories. Peers
    # named here (e.g. a host with no vramstoker agent) come first: config wins. Each name maps to one URL or several.
    peers: dict[str, list[str]] = Field(default_factory=dict)
    directory_health_s: float = Field(30.0, gt=0)  # how often each entry's /health is read
    directory_probe_timeout_s: float = Field(3.0, gt=0, le=30)

    @field_validator("peers", mode="before")
    @classmethod
    def _peer_lists(cls, v: object) -> object:
        if isinstance(v, dict):
            return {k: [u] if isinstance(u, str) else u for k, u in v.items()}
        return v

    @field_validator("peers")
    @classmethod
    def _peer_urls(cls, v: dict[str, list[str]]) -> dict[str, list[str]]:
        for name, urls in v.items():
            # The name callers ask for, as argus-cortex spells it: the directory's wire model refuses any other.
            if len(name) > 100 or not re.fullmatch(PEER_NAME_PATTERN, name):
                raise ValueError(f"peers.{name}: not a peer name (lowercase letters, digits and single hyphens)")
            if name in RESERVED_PEER_NAMES:
                raise ValueError(f"peers.{name}: no peer can be called {name!r}, which is the directory's own route")
            for url in urls:
                parts = urlsplit(url)
                if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
                    raise ValueError(f"peers.{name}: {url!r} is not an http(s) URL with a host and no credentials")
        return {name: [u.rstrip("/") for u in urls] for name, urls in v.items()}

    @model_validator(mode="after")
    def _check(self) -> BrokerConfig:
        ids = [s.id for s in self.services]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"duplicate service ids: {dupes}")
        unknown = sorted({s.node for s in self.services} - set(self.nodes))
        if unknown:
            raise ValueError(f"services name unknown nodes: {unknown}")
        return self

    def services_on(self, node: str) -> list[ServiceConfig]:
        return [s for s in self.services if s.node == node]


def report_only() -> bool:
    """``VRAMSTOKER_REPORT_ONLY``: a broker that reports and never acts, whatever its files say (#65). A staging broker runs
    beside production on the same GPUs with production's config and policy; enforced residency rules act through the
    adapters (Ollama keep_alive, argus-http evict/warm), not the agent token, so only this keeps it from moving them.
    The manual warm and evict routes refuse too. A value that is neither a yes nor a no raises: read as off, a typo would
    let a broker act that was meant only to watch."""
    return env_flag(declared.REPORT_ONLY)


def ingress() -> bool:
    """``VRAMSTOKER_INGRESS``: the broker is served through a proxy that authenticates the user and adds the bearer tokens
    itself (the Home Assistant add-on's ingress, ADR-0017). Two things follow, and neither grants anything: a browser
    write whose ``Origin`` is the host it was sent to passes the write guard whatever that host is called, and
    ``/health`` says ``ingress: true`` so the dashboard does not ask for tokens it need not send. Every write route
    still needs its token."""
    return declared.is_on(declared.INGRESS)


def pairing_url() -> str | None:
    """``VRAMSTOKER_PAIRING_URL``: the address other machines use for this broker, for the dashboard's pairing command,
    where the page's own address cannot say (behind ingress it is Home Assistant's, or a remote-access name). ``none``
    says there is no such address yet: the port is not published. None (unset, or not an http URL) leaves the
    dashboard to work it out. Userinfo is stripped: ``/health`` needs no token, so it must not echo a password."""
    value = (declared.PAIRING_URL.get() or "").rstrip("/")
    if value == "none":
        return "none"
    if not value.startswith(("http://", "https://")):
        return None
    parts = urlsplit(value)
    if not parts.netloc:
        return None
    if "@" not in parts.netloc:
        return value
    hostport = parts.netloc.rsplit("@", 1)[1]
    if not hostport:
        return None
    return urlunsplit((parts.scheme, hostport, parts.path, parts.query, parts.fragment)).rstrip("/") or None


def load_config(path: str | os.PathLike[str] | None = None) -> BrokerConfig:
    path = path or declared.CONFIG.get()
    if not path:
        raise RuntimeError("no broker config: pass --config or set VRAMSTOKER_CONFIG")
    data = yaml.safe_load(Path(path).read_text()) or {}
    config = BrokerConfig.model_validate(data)
    if report_only():
        config.admission = "observe"
    return config
