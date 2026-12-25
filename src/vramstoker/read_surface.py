"""The read surface: the routes and fields a client outside this repo may rely on (ADR-0016, #155).

The dashboard ships with the broker, so it can read anything. A client with its own release cadence (the Home
Assistant integration) cannot: it needs to know which routes are a promise and when one changed. This module is that
promise. :class:`ReadSurface` lists each promised route with the model of what it returns, ``READ_SURFACE_VERSION`` is its
version in ``/health``'s ``wire`` block (``read_surface_version``), and ``read-surface-schema.json`` is its committed schema:
``tests/test_read_surface.py`` fails when the file is stale (``make schema`` regenerates it) or when a route's reply
no longer validates, and ``tests/test_schema_compat.py`` fails when the schema breaks without a new major.

What bumps ``READ_SURFACE_VERSION``, and what a client does with it, is in ``docs/read-surface.md``. In short: a new optional
field, enum value, event kind or route is a minor; a field removed, renamed, retyped or newly required is a major.

Everything else the broker serves (``/config``, ``/policy``, ``/registry``, ``/operator``, the dashboard's files) is
not promised. ``/tenants`` and the lease write routes are argus-cortex's ``tenant_version`` and ``lease_version``,
``/directory`` its ``directory_version``, and ``/metrics`` is named in ``docs/operating.md``.
"""

from __future__ import annotations

from typing import Literal

from argus_cortex.service import ServiceHealth
from argus_cortex.wire import render_schema
from pydantic import BaseModel, ConfigDict, Field

from vramstoker.broker import leases
from vramstoker.models import NodeState, Resident

READ_SURFACE_VERSION = "1.2"
READ_SCHEMA_TITLE = "vramstoker read surface"
READ_SCHEMA_FILE = "read-surface-schema.json"


class HealthLeases(BaseModel):
    active: int = Field(description="Leases queued or granted now.")
    tenants: int = Field(description="Tenants that registered a manifest.")


class BrokerHealth(ServiceHealth):
    """``GET /health``: argus-cortex's ``ServiceHealth`` and the broker's own fields. ``wire.read_surface_version`` is this
    surface's version. Other fields the body carries (``polls``, ``pins_missing``, ...) are not promised."""

    mode: Literal["observe-only", "admission"] = Field(
        description="observe-only: every lease is granted and only recorded. admission: leases queue, spill and evict."
    )
    report_only: bool = Field(description="The broker never acts: a warm or an evict is refused with a 403.")
    caller_token: bool = Field(description="A caller token is set, so the write routes are open to its holder.")
    operator_token: bool = Field(description="An operator token is set, so the /operator routes are open.")
    leases: HealthLeases
    agents: dict[str, bool] = Field(description="Node name to whether its agent answered the last poll.")


class ServiceEntry(BaseModel):
    """One row of ``GET /services``: a service vramstoker reads, as configured. Whether it is up now, and what it holds, is
    on its node (``NodeState.services``, ``NodeState.residents``). A row carries more of the service's configuration
    than this; only these fields are promised."""

    model_config = ConfigDict(extra="allow")

    id: str = Field(description="What POST /services/{id}/warm takes.")
    node: str
    adapter: str = Field(
        description="comfyui, ollama, llama-cpp, vllm, sglang, argus-http or external; a later minor may add one."
    )
    base_url: str
    container: str | None = None
    origin: Literal["config", "tenant", "operator"] = Field(
        description="The config file, a registered tenant's manifest, or an operator through the dashboard."
    )


class LeaseRecord(leases.LeaseRecord):
    """A lease as ``GET /leases``, ``GET /queue`` and ``GET /events`` send it: the lease book's record and its place
    in the queue."""

    position: int | None = Field(
        default=None,
        description="A queued lease's place in the whole queue, 0 served next; null otherwise. The queue is served by "
        "aged class, then fewest grants, then arrival, so it is not arrival order. Added in 1.1.",
    )


class StreamReady(BaseModel):
    """The ``ready`` event: the replay on connect is complete, with what cannot change while the broker runs."""

    read_surface_version: str = READ_SURFACE_VERSION
    mode: Literal["observe-only", "admission"]
    report_only: bool


class ReadEvents(BaseModel):
    """``GET /events`` (Server-Sent Events): each field is an event name, and its type the event's JSON ``data``.

    On connect the stream sends a ``node`` for every node and a ``lease`` for every active lease, then one ``ready``:
    a node or lease the client held that was not sent before it is gone. After that, one event per change. A
    ``lease`` whose ``state`` is refused, expired or released is that lease's last. A queued lease is sent again when
    its ``position`` changes. Nothing says a node was removed
    while connected: read ``GET /nodes`` for that. A comment line every 15 s keeps the connection open.
    """

    node: NodeState
    lease: LeaseRecord
    ready: StreamReady


class ReadSurface(BaseModel):
    """The surface itself, not a payload: each field but ``read_surface_version`` is a ``GET`` route of that name, and its
    type what the route returns. ``events`` is ``GET /events``, a Server-Sent Events stream, so its type maps each event
    name to that event's JSON data. ``/nodes/{name}`` returns one ``NodeState``."""

    read_surface_version: str = READ_SURFACE_VERSION
    health: BrokerHealth
    nodes: list[NodeState]
    residents: list[Resident]
    services: list[ServiceEntry]
    leases: list[LeaseRecord] = Field(description="Queued or granted now; ?all=true adds the recently ended.")
    queue: list[LeaseRecord] = Field(description="The queued leases, oldest first.")
    events: ReadEvents


def read_surface_schema() -> str:
    """The canonical JSON Schema of the read surface, as committed in ``read-surface-schema.json``."""
    return render_schema([ReadSurface], title=READ_SCHEMA_TITLE)
