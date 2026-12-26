"""Self-registration: services from tenant manifests, and nodes from agents that announce themselves.

Adding a GPU service should need nothing from the operator. A service's ``gpu-tenant.yaml`` already says what it keeps
resident (adapter, container, lifecycle routes); the node agents already see every container on their hosts. So a
manifest resident becomes a :class:`~vramstoker.broker.config.RegisteredService` as soon as some agent reports its
container: the node is that agent's, and ``base_url`` is that agent's host and the container's published port. The
caller never supplies a host the broker will send a token to.

- **Config wins.** A resident whose container a ``services:`` entry already names on that node is left to the entry,
  and a registered id never takes a configured one.
- **Lapse, not expiry.** A registration not renewed within ``registration_ttl_s`` is lapsed. Its services stay while
  their containers still exist (stopped included: vramstoker may have stopped it, and a warm starts it again) and go once
  an agent reports the container removed. ``DELETE /tenants/{tenant}`` forgets one at once.
- **Admin token.** Sent with the registration (``X-Argus-Admin-Token``), kept with it (file mode 0600), and used only
  for that tenant's services with ``admin_auth``. The caller token is shared, so anyone holding it can register under
  a tenant's name: a manifest that changes where the tenant's residents are does not inherit the tokens sent with the
  one before. Such a token goes only to the container of the process that sent it, until that process sends it again,
  and not even there on the host's network, where the new manifest's port could be any process on the host.
- **Nodes.** An agent with ``VRAMSTOKER_BROKER_URL`` announces itself, authenticated with the agent token, so it proves it
  already holds the secret the broker would send it. Configured nodes win on name. An announced node not renewed
  within ``registration_ttl_s`` is lapsed: its services get no admin token until its agent announces again. A node
  keeps its agent URL, lapsed or not: an announcement naming another is refused (:class:`NodeConflict`), since that
  node's services, and their admin tokens, would follow it, and the shared agent token does not say the new address
  is the same agent. A host that really moved is forgotten first with ``DELETE /nodes/{name}``, which takes the
  operator token (ADR-0012, ADR-0020).

- **Approval.** The agent token is shared and an agent's inventory is its own word, so an announced node gets no admin
  token until an operator approves it (``POST /operator/nodes/{name}/approve``, ADR-0021). Everything else works before
  that: polling, placement, leases. The approval holds for the name at that agent URL, until the node is forgotten.

- **Operator entries.** Services and nodes an operator adds from the dashboard (``/operator`` routes, the operator
  token; ADR-0015) count as configured, after the config file's, which win on id and name. They outrank what tenants
  register and agents announce, as the file does. A service's token is a value kept here, never an env var name.

Registered services are kept in ``config.services`` after the configured ones, changed in place: the lease book and
residency share that list, and ``Broker.reconcile`` rebuilds the adapters. Everything is in memory, and written to
``<state_dir>/registrations.json`` (mode 0600) when a state directory is set.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import ipaddress
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import structlog
from argus_cortex import utc_now
from argus_cortex.gpu_wire import IN_PROCESS, TenantManifest, TenantResident, target_service
from pydantic import ValidationError

from vramstoker.broker.advertise import is_loopback
from vramstoker.broker.config import BrokerConfig, NodeConfig, OperatorService, RegisteredService, ServiceConfig
from vramstoker.models import ContainerEntry, PortMap

log = structlog.get_logger("vramstoker.registry")

STATE_FILE = "registrations.json"
STATE_VERSION = 1
NODE_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
# What a saved row of the wrong shape raises: it is left out and logged, and never stops the broker from starting.
_BAD_ROW = (AttributeError, KeyError, TypeError, ValueError, OverflowError)
CONTAINER_ID = re.compile(r"^[0-9a-f]{12,64}$")
# cortex's adapter kinds -> vramstoker's adapters. immich and container have no resident contract: up/down only.
ADAPTERS = {
    "comfyui": "comfyui",
    "ollama": "ollama",
    "argus-http": "argus-http",
    "immich": "external",
    "container": "external",
}


class RegistrationError(ValueError):
    """A registration vramstoker refuses: a bad node name or agent URL."""


class OperatorConflict(RegistrationError):
    """An operator change the config file or another entry rules out (a 409)."""


class NodeConflict(RegistrationError):
    """An announcement of a known node at another agent URL, lapsed or not (ADR-0012): only a forget frees the name."""


@dataclass
class Instance:
    """One process registering a tenant: several can (argus-echo's engines, each in its own container, one tenant)."""

    token: str | None
    seen_at: datetime
    # The token came with the targets the manifest has now, so any of its residents may get it. False once another
    # manifest moved them: then only the container this process runs in does, unless it is on the host's network.
    shared: bool = True


@dataclass
class Registration:
    manifest: TenantManifest
    registered_at: datetime
    # Container id of each registering process ("" when it could not tell) -> its token and last renewal.
    instances: dict[str, Instance] = field(default_factory=dict)

    @property
    def seen_at(self) -> datetime:
        return max(i.seen_at for i in self.instances.values())

    @property
    def container_ids(self) -> list[str]:
        return [cid for cid in self.instances if cid]

    def token_for(self, container_id: str | None = None, *, host_network: bool = False) -> str | None:
        """The admin token for the service in *container_id*. When a process registered from inside it: that one's
        token, or None if it sent none, never another's. When none did (a resident in a container of its own, or a
        client that could not tell its container): the token renewed last, of those sent with these targets. With
        *host_network* the manifest's port is any port of the host, so only a token sent with these targets will do."""
        if container_id:
            own = [i for cid, i in self.instances.items() if _same_id(container_id, cid)]
            if own:
                return next((i.token for i in own if i.token and (i.shared or not host_network)), None)
        ranked = sorted(self.instances.values(), key=lambda i: i.seen_at, reverse=True)
        return next((i.token for i in ranked if i.token and i.shared), None)


@dataclass
class AnnouncedNode:
    agent_url: str
    gpu: int
    announced_at: datetime
    seen_at: datetime
    approved: bool = False  # an operator let this node's services have their tenants' admin tokens (ADR-0021)


@dataclass
class RefusedAnnouncement:
    """The last announcement of a held node at another URL: what an operator needs to see why it stays lapsed."""

    agent_url: str
    at: datetime
    count: int = 1


@dataclass
class Placement:
    """Where one manifest resident landed on one node, or why it did not."""

    tenant: str
    resident: str
    node: str | None = None
    service: str | None = None  # the registered service id, when one was made
    covered_by: str | None = None  # a configured service that already reads this container
    reason: str | None = None  # why it is not a service (yet)
    approval: str | None = None  # what an operator approves for this service: see approval_id
    approved: bool | None = None
    target: dict[str, Any] | None = None  # everything that id covers but the names: what the operator is shown


@dataclass
class Grandfathered:
    """A registration saved before tenants needed approval (ADR-0025): the residents it had then are approved as they
    are placed, until *until*, so an upgrade keeps it working."""

    until: datetime
    residents: list[str]  # each resident as saved, so a manifest that changes since gets nothing
    node: str | None = None  # the manifest's node as saved: where a host process is
    containers: list[str] = field(default_factory=list)  # the containers its processes had registered from
    done: list[str] = field(default_factory=list)  # "resident@node" already approved: once each, so none can move

    def covers(self, reg: Registration, resident: TenantResident, node: str, container_id: str | None) -> bool:
        """This placement is one the saved registration had. A resident that names no container was found by the
        registering process's container id, so only a saved id will do. With no container known it is a host process
        on the saved node: only a registrant that had no container was one."""
        if resident.model_dump_json() not in self.residents or reg.manifest.node != self.node:
            return False
        if any(d.rsplit("@", 1)[0] == resident.name for d in self.done):
            return False
        if resident.container:
            return True
        if container_id is None:
            return not self.containers
        return any(_same_id(container_id, saved) for saved in self.containers)


@dataclass
class Registry:
    config: BrokerConfig
    state_dir: Path | None = None
    clock: Callable[[], datetime] = utc_now
    tenants: dict[str, Registration] = field(default_factory=dict)
    announced: dict[str, AnnouncedNode] = field(default_factory=dict)
    # node -> its last refused announcement, until the node is forgotten. Only held names get one, so it stays small.
    refused: dict[str, RefusedAnnouncement] = field(default_factory=dict)
    inventory: dict[str, list[ContainerEntry]] = field(default_factory=dict)  # node -> last inventory it reported
    services: list[RegisteredService] = field(default_factory=list)
    placements: list[Placement] = field(default_factory=list)
    approvals: dict[str, set[str]] = field(default_factory=dict)  # tenant -> approval ids an operator allowed
    grandfathered: dict[str, Grandfathered] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.file_services = list(self.config.services)  # the config file's, as loaded: GET /config shows these
        self.file_nodes = dict(self.config.nodes)
        self.operator_services: dict[str, OperatorService] = {}
        self.operator_nodes: dict[str, NodeConfig] = {}
        # Operator nodes whose agent proved it holds the agent token by announcing from the node's own URL. Only
        # these, the config file's and announced nodes are sent the agent token (ADR-0015: an entry must not send an
        # existing secret to a new host). Not saved: agents announce again within their renewal interval.
        self.verified_operator_nodes: set[str] = set()
        # Nodes forgotten since the broker last reconciled: node -> the service ids it had. Not saved; the broker drops
        # their ledger on its next reconcile, even when the name is announced again before that.
        self.forgotten: dict[str, set[str]] = {}
        self._configured_fp: list[str] = []
        self._unreadable_on_load: bool = False
        self._combine()

    def _combine(self) -> None:
        """``configured``: the file's services, then the operator's (never one with a file id). ``configured_nodes``
        likewise, the file winning on name. Both rank above registrations and announcements."""
        ids = {s.id for s in self.file_services}
        self.configured = [*self.file_services, *(s for i, s in self.operator_services.items() if i not in ids)]
        self.configured_nodes = {**self.operator_nodes, **self.file_nodes}
        for name, node in self.operator_nodes.items():
            if name not in self.file_nodes:
                self.config.nodes[name] = node

    # ── operator entries (ADR-0015) ──────────────────────────────────────────────────────────────────────────────

    def put_operator_node(self, name: str, node: NodeConfig) -> str:
        """Add or change an operator node. ``"added"`` or ``"changed"``; :class:`OperatorConflict` for a name the
        config file holds. An announced node of that name gives way: the operator said where it is."""
        if not NODE_NAME.fullmatch(name):
            raise RegistrationError(f"node name {name!r} must match {NODE_NAME.pattern}")
        if name in self.file_nodes:
            raise OperatorConflict(f"node {name!r} is in the config file")
        if name in self.announced:
            # As an announcement may not move a held node (ADR-0012), an operator may not take one over: its tenants'
            # services, admin tokens included, would follow the name to the new address.
            raise OperatorConflict(
                f"node {name!r} was announced by its agent at {self.announced[name].agent_url}: "
                f"forget it first (DELETE /nodes/{name}) or pick another name"
            )
        node = node.model_copy(update={"agent_url": _agent_url(node.agent_url)})
        old = self.operator_nodes.get(name)
        status = "changed" if old else "added"
        if old is None or old.agent_url != node.agent_url:
            self.verified_operator_nodes.discard(name)
            # The old host's containers say nothing about the new one: placing tenants' services from them would send
            # their admin tokens to an address that has reported nothing.
            self.inventory.pop(name, None)
        self.operator_nodes[name] = node
        self._combine()
        self.save()
        log.info("operator_node", node=name, status=status)
        return status

    def delete_operator_node(self, name: str) -> bool:
        if name not in self.operator_nodes:
            return False
        using = sorted(s.id for s in self.operator_services.values() if s.node == name)
        if using:
            raise OperatorConflict(f"node {name!r} still has operator services: {', '.join(using)}")
        del self.operator_nodes[name]
        self.verified_operator_nodes.discard(name)
        self.config.nodes.pop(name, None)
        self.inventory.pop(name, None)
        self._combine()
        self.save()
        log.info("operator_node_removed", node=name)
        return True

    def put_operator_service(self, svc: OperatorService, *, token: str | None = None, keep_token: bool = True) -> str:
        """Add or change an operator service. *token* replaces its token; with ``keep_token`` and no *token*, a
        changed service keeps the one it had only while its ``node`` and ``base_url`` are unchanged (an existing
        secret is never forwarded to a different host, ADR-0015). :class:`OperatorConflict` for an id the config file
        holds or a node vramstoker does not know."""
        if any(s.id == svc.id for s in self.file_services):
            raise OperatorConflict(f"service {svc.id!r} is in the config file")
        if svc.node not in self.config.nodes:
            raise OperatorConflict(f"no node {svc.node!r}: add the node first")
        old = self.operator_services.get(svc.id)
        if token is None and keep_token and old is not None and old.node == svc.node and old.base_url == svc.base_url:
            token = old._token  # noqa: SLF001 - the same class
        self.operator_services[svc.id] = svc.with_token(token or None)
        self._combine()
        self.save()
        status = "changed" if old else "added"
        log.info("operator_service", service=svc.id, node=svc.node, status=status)
        return status

    def delete_operator_service(self, service_id: str) -> bool:
        if self.operator_services.pop(service_id, None) is None:
            return False
        self._combine()
        self.save()
        log.info("operator_service_removed", service=service_id)
        return True

    # ── tenants ──────────────────────────────────────────────────────────────────────────────────────────────────

    def register(self, manifest: TenantManifest, *, token: str | None = None, container_id: str | None = None) -> bool:
        """Store or renew *manifest*'s registration. True when anything vramstoker acts on changed (not just the time)."""
        now = self.clock()
        container_id = container_id.strip().lower() if container_id else None
        if container_id and not CONTAINER_ID.fullmatch(container_id):
            container_id = None  # not a Docker id: ignore it rather than refuse the registration
        key = container_id or ""
        reg = self.tenants.get(manifest.tenant)
        prev = reg.instances.get(key) if reg else None
        if reg is None or reg.manifest != manifest:
            instances = dict(reg.instances) if reg else {}
            if reg and _targets(reg.manifest) != _targets(manifest):
                instances = {cid: replace(i, shared=False) for cid, i in instances.items()}
                prev = instances.get(key)
            reg = self.tenants[manifest.tenant] = Registration(manifest, now, instances)
            changed = True
        else:
            changed = prev is None or (bool(token) and not (prev.shared and _same_secret(prev.token, token)))
        # A renewal without a token keeps the one stored, and where it may go (a client restarted without its env var):
        # only a purge clears it.
        reg.instances[key] = Instance(token or None, now) if token or prev is None else replace(prev, seen_at=now)
        # Instances gone well past the lapse (containers recreated under new ids) are dropped, so the map stays small.
        stale = now - timedelta(seconds=4 * self.config.registration_ttl_s)
        for cid in [c for c, i in reg.instances.items() if i.seen_at < stale]:
            del reg.instances[cid]
        if changed:
            log.info(
                "tenant_registration",
                tenant=manifest.tenant,
                residents=[r.name for r in manifest.residents],
                admin_token=bool(reg.instances[key].token),
                container_id=container_id[:12] if container_id else None,
            )
        self.save() if changed else self._touch()
        return changed

    def forget(self, tenant: str, *, purge: bool = False, container_id: str | None = None) -> bool:
        """A tenant signed off. cortex's client does this on every shutdown, including when vramstoker itself stopped its
        container, so by default it only lapses the registration now: its services stay while their containers exist,
        and a warm can still start them. With *container_id*, only that instance lapses (one of argus-echo's engines
        stopping says nothing about the others). *purge* drops it and its services at once (the dashboard's Forget)."""
        reg = self.tenants.get(tenant)
        if reg is None:
            return False
        if purge:
            del self.tenants[tenant]
            self.approvals.pop(tenant, None)
            self.grandfathered.pop(tenant, None)
        else:
            gone = self.clock() - timedelta(seconds=self.config.registration_ttl_s + 1)
            if container_id:
                # Same id register() stored: a non-Docker id was dropped to "", and a short id matches the full one.
                raw = container_id.strip().lower()
                cid = raw if CONTAINER_ID.fullmatch(raw) else ""
                if cid == "":
                    match: str | None = "" if "" in reg.instances else None
                else:
                    match = next((key for key in reg.instances if _same_id(key, cid)), None)
                if match is None:
                    return False  # no such instance: nothing signed off
                reg.instances[match].seen_at = min(reg.instances[match].seen_at, gone)
            else:
                for inst in reg.instances.values():
                    inst.seen_at = min(inst.seen_at, gone)
        log.info("tenant_forgotten" if purge else "tenant_signed_off", tenant=tenant, container_id=container_id)
        self.save()
        return True

    def lapsed(self, reg: Registration) -> bool:
        """Every instance has gone without renewing for registration_ttl_s (or signed off)."""
        return self.clock() - reg.seen_at > timedelta(seconds=self.config.registration_ttl_s)

    def node_lapsed(self, name: str) -> bool:
        """An announced node whose agent has not renewed within registration_ttl_s. Configured nodes never lapse."""
        a = self.announced.get(name) if name not in self.configured_nodes else None
        return a is not None and self.clock() - a.seen_at > timedelta(seconds=self.config.registration_ttl_s)

    def approve_tenant(self, tenant: str, approvals: list[str]) -> bool:
        """An operator lets vramstoker send requests to these of *tenant*'s services (ADR-0025). *approvals* are the ids they
        saw: :class:`OperatorConflict` when one is no longer what the tenant has. KeyError for an unknown tenant.
        True when something was newly approved."""
        if tenant not in self.tenants:
            raise KeyError(tenant)
        current = {p.approval for p in self.placements if p.tenant == tenant and p.approval}
        if gone := sorted(set(approvals) - current):
            raise OperatorConflict(
                f"tenant {tenant!r} no longer has {', '.join(gone)}: its registration changed, so look again"
            )
        held = self.approvals.setdefault(tenant, set())
        new = set(approvals) - held
        if not new:
            return False
        held |= new
        log.info("tenant_approved", tenant=tenant, approvals=sorted(new))
        self.save()
        return True

    def _approve_placed(self, services: list[RegisteredService], placements: list[Placement]) -> None:
        """Set each service's ``approved``, and approve a grandfathered resident the first time it is placed."""
        now, added = self.clock(), False
        by_id = {p.service: p for p in placements if p.service}
        for svc in services:
            reg = self.tenants[svc.tenant]
            resident = next(r for r in reg.manifest.residents if r.name == svc.resident)
            p = by_id[svc.id]
            p.target = approval_target(svc, resident)
            p.approval = approval_id(svc.tenant, svc.resident, svc.node, p.target)
            old = self.grandfathered.get(svc.tenant)
            entry = next((e for e in self.inventory.get(svc.node, []) if e.name == svc.container), None)
            if old and now < old.until and old.covers(reg, resident, svc.node, entry.id if entry else None):
                self.approvals.setdefault(svc.tenant, set()).add(p.approval)
                old.done.append(f"{resident.name}@{svc.node}")
                added = True
            svc.approved = p.approved = p.approval in self.approvals.get(svc.tenant, set())
        if added:
            self.save()

    # ── nodes ────────────────────────────────────────────────────────────────────────────────────────────────────

    def announce(self, name: str, agent_url: str, gpu: int = 0) -> str:
        """An agent says it runs node *name* at *agent_url*. Returns ``configured``, ``added``, ``changed`` or
        ``renewed``; raises :class:`RegistrationError` for a bad name or URL, and :class:`NodeConflict` when *name* is
        held at another URL, lapsed or not."""
        if not NODE_NAME.fullmatch(name):
            raise RegistrationError(f"node name {name!r} is not a slug")
        agent_url = _agent_url(agent_url)
        if name in self.configured_nodes:
            op = self.operator_nodes.get(name)
            if name not in self.file_nodes and op is not None and op.agent_url == agent_url:
                self.verified_operator_nodes.add(name)
            return "configured"
        if not self.config.register_nodes:
            raise RegistrationError("this broker does not take announced nodes (register_nodes: false)")
        now = self.clock()
        was = self.announced.get(name)
        if was and (was.agent_url, was.gpu) == (agent_url, gpu):
            was.seen_at = now
            self._touch()
            return "renewed"
        if was and was.agent_url != agent_url:
            # The agent token is shared by every agent, so it does not say this is the same one. Moving the node
            # would send its services' lifecycle calls and admin tokens to the new address at the next reconcile.
            # A lapse does not free the name either: an agent that restarts or is cut off for a while lapses too,
            # and any host with the agent token could take its node. Only an operator's forget does (ADR-0012).
            log.warning("node_announce_refused", node=name, agent_url=agent_url, held_by=was.agent_url)
            last = self.refused.get(name)
            self.refused[name] = RefusedAnnouncement(agent_url, now, last.count + 1 if last else 1)
            raise NodeConflict(
                f"node {name!r} is announced at {was.agent_url}: "
                f"DELETE /nodes/{name} (operator token) before announcing it elsewhere"
            )
        # Only the GPU index can have changed here, so an approval, which is for the URL, stands.
        approved = was.approved if was else False
        self.announced[name] = AnnouncedNode(agent_url, gpu, was.announced_at if was else now, now, approved)
        self._apply_nodes()
        log.info("node_announced", node=name, agent_url=agent_url, gpu=gpu, approved=approved)
        self.save()
        return "changed" if was else "added"

    def approve_node(self, name: str, agent_url: str) -> bool:
        """An operator lets announced node *name* have its tenants' admin tokens (ADR-0021). False when it already
        could. *agent_url* is the address the operator saw: :class:`OperatorConflict` when the node is at another by
        now (forgotten and announced again meanwhile), or is not an announced one. KeyError for an unknown node."""
        if name in self.configured_nodes:
            raise OperatorConflict(f"node {name!r} was not announced: it needs no approval")
        node = self.announced[name]
        if node.agent_url != _agent_url(agent_url):
            raise OperatorConflict(
                f"node {name!r} is at {node.agent_url}, not {agent_url}: check it, then approve that"
            )
        if node.approved:
            return False
        node.approved = True
        log.info("node_approved", node=name, agent_url=node.agent_url)
        self.save()
        return True

    def node_approved(self, name: str) -> bool:
        """Whether node *name*'s services may have their tenants' admin tokens: one the config file or an operator
        named, or an announced one an operator approved."""
        if name in self.configured_nodes:
            return True
        node = self.announced.get(name)
        return node is not None and node.approved

    def forget_node(self, name: str) -> bool:
        """Forget an announced node. :class:`OperatorConflict` while operator services sit on it, as for an operator
        node: they would point at a node that no longer exists."""
        if name in self.configured_nodes:
            return False  # the config file's, whatever an agent announced
        if name not in self.announced:
            return False
        using = sorted(s.id for s in self.operator_services.values() if s.node == name)
        if using:
            raise OperatorConflict(f"node {name!r} still has operator services: {', '.join(using)}")
        self.forgotten[name] = {s.id for s in self.config.services if s.node == name}
        del self.announced[name]
        self.config.nodes.pop(name, None)
        self.inventory.pop(name, None)
        self.refused.pop(name, None)
        log.info("node_forgotten", node=name)
        self.save()
        return True

    def agent_token_allowed(self, name: str, agent_url: str | None = None) -> bool:
        """Whether the broker may send the agent token to node *name*'s agent at *agent_url*: a config-file or
        announced node, or an operator node whose agent announced from that exact URL (ADR-0015)."""
        want = agent_url.rstrip("/") if agent_url is not None else None
        if name in self.file_nodes:
            return want is None or self.file_nodes[name].agent_url.rstrip("/") == want
        if name in self.announced and name not in self.operator_nodes:
            return want is None or self.announced[name].agent_url.rstrip("/") == want
        if name in self.verified_operator_nodes:
            op = self.operator_nodes.get(name)
            return op is not None and (want is None or op.agent_url.rstrip("/") == want)
        return False

    def _apply_nodes(self) -> None:
        for name, node in self.announced.items():
            if name not in self.configured_nodes:
                self.config.nodes[name] = NodeConfig(agent_url=node.agent_url, gpu=node.gpu)

    # ── resolution ───────────────────────────────────────────────────────────────────────────────────────────────

    def observe(self, node: str, inventory: list[ContainerEntry] | None) -> None:
        """A node's agent reported its containers. None (old agent, Docker down) keeps the last view: nothing is
        removed on the strength of an agent that could not say."""
        if inventory is not None:
            self.inventory[node] = inventory

    def reconcile(self) -> bool:
        """Recompute the registered services and put them, after the configured ones, into ``config.services`` (in
        place: the lease book and residency hold the same list). True when a service peers can see changed: the set,
        or a field such as whether its port is published only on this machine's loopback."""
        services: list[RegisteredService] = []
        placements: list[Placement] = []
        if self.config.register_services:
            taken = {s.id for s in self.configured}
            for tenant in sorted(self.tenants):
                reg = self.tenants[tenant]
                for r in reg.manifest.residents:
                    for p, svc in self._place(reg, r, taken):
                        placements.append(p)
                        if svc is not None:
                            services.append(svc)
                            taken.add(svc.id)
        self._approve_placed(services, placements)
        changed = _fingerprint(services) != _fingerprint(self.services)
        if not changed:
            # Keep the objects the adapters already hold. A port can move between loopback and the LAN without the
            # URL changing, so that one fact is carried over onto them. The move is still a change peers can see:
            # callers elsewhere can or cannot be placed on the service (ADR-0028).
            local_only = {s.id for s in services if s.this_machine_only}
            services = self.services
            changed = any(s.this_machine_only != (s.id in local_only) for s in services)
            for s in services:
                s._this_machine_only = s.id in local_only  # noqa: SLF001
        configured_fp = [
            *_fingerprint(self.configured),
            # The token itself, not only whether there is one: the adapter sends the one its service was built with.
            *(f"token:{s.id}:{hashlib.sha256(repr(s.headers()).encode()).hexdigest()}" for s in self.configured),
        ]
        if configured_fp != self._configured_fp:  # an operator service came, went or changed: rebuild its adapter
            self._configured_fp = configured_fp
            changed = True
        for svc in services:  # tokens can change without the service doing so
            reg = self.tenants[svc.tenant]
            res = next(r for r in reg.manifest.residents if r.name == svc.resident)
            entry = next((e for e in self.inventory.get(svc.node, []) if e.name == svc.container), None)
            # An announced node gets no admin token before an operator approves it (ADR-0021), nor while its agent has
            # stopped renewing.
            send = res.admin_auth and self.node_approved(svc.node) and not self.node_lapsed(svc.node)
            token = reg.token_for(entry.id, host_network=entry.host_network) if entry else reg.token_for()
            svc.with_token(token if send else None)
        self.services, self.placements = services, placements
        self.config.services[:] = [*self.configured, *services]
        if changed:
            log.info("registered_services", services=[f"{s.node}/{s.id}" for s in services])
        return changed

    def _place(
        self, reg: Registration, r: TenantResident, taken: set[str]
    ) -> list[tuple[Placement, RegisteredService | None]]:
        tenant = reg.manifest.tenant
        adapter = ADAPTERS.get(r.adapter)
        if adapter is None:
            return [(Placement(tenant, r.name, reason=f"adapter {r.adapter!r} is not one vramstoker reads"), None)]
        found = self._containers(reg, r)
        if not found:
            node = reg.manifest.node
            port = getattr(r, "port", None) or _url_port(r.base_url)
            if self.lapsed(reg):
                return [
                    (Placement(tenant, r.name, reason="registration lapsed and no agent reports its container"), None)
                ]
            if node in self.config.nodes and port and not r.container:
                if node in self.operator_nodes and node not in self.verified_operator_nodes:
                    return [
                        (
                            Placement(
                                tenant,
                                r.name,
                                node=node,
                                reason=(
                                    f"operator node {node!r} has not yet announced from "
                                    f"{self.operator_nodes[node].agent_url}"
                                ),
                            ),
                            None,
                        )
                    ]
                # No container to look for (a host process): trust the manifest's node and port, never its host.
                found = {node: None}
            else:
                claimed = {
                    t
                    for inv in self.inventory.values()
                    for e in inv
                    if r.container and r.container in (e.name, e.service) and (t := self._claimant(e, reg))
                }
                why = (
                    f"container {r.container!r} belongs to tenant {', '.join(sorted(claimed))}"
                    if claimed
                    else f"no agent reports container {r.container!r}"
                    if r.container
                    else "the manifest names no container, and the client did not say which container it runs in"
                )
                return [(Placement(tenant, r.name, node=node, reason=why), None)]
        out: list[tuple[Placement, RegisteredService | None]] = []
        covers = {
            node: next((s.id for s in self.configured if s.node == node and s.container == entry.name), None)
            for node, entry in found.items()
            if entry is not None
        }
        several = sum(1 for node in found if not covers.get(node)) > 1
        for node, entry in found.items():
            p = Placement(tenant, r.name, node=node)
            if covers.get(node):
                p.covered_by = covers[node]
                out.append((p, None))
                continue
            port, why = _port(r, entry, node=self.config.nodes[node])
            paths = (r.health_path, r.unload_path, r.evict_path, r.warm_path, _scheme_path(r.base_url)[1])
            if not all(x.isascii() and x.isprintable() and " " not in x for x in paths if x):
                # An operator approves by reading these: invisible or right-to-left characters would disguise them, and
                # spaces would let a path pass for the rest of the row.
                port, why = None, "a path holds spaces or characters other than printable ASCII"
            if port is None:
                p.reason = why
                out.append((p, None))
                continue
            sid = _service_id(r.name, node, tenant, taken, several)
            p.service = sid
            scheme, path = _scheme_path(r.base_url)
            serves = [r.name] if sid != r.name else []
            if r.target != IN_PROCESS and (t := target_service(r.target)) not in (sid, adapter, *serves):
                serves.append(t)
            svc = RegisteredService(
                id=sid,
                node=node,
                adapter=adapter,  # type: ignore[arg-type]
                base_url=f"{scheme}://{host_of(self.config.nodes[node].agent_url)}:{port}{path}",
                serves=serves,
                container=entry.name if entry else r.container,
                health_path=r.health_path,
                unload_path=r.unload_path,
                evict_path=r.evict_path,
                warm_path=r.warm_path,
                warm_mb=r.vram_mb,
                tenant=tenant,
                resident=r.name,
                managed=entry.managed if entry else None,
            )
            svc._this_machine_only = bool(entry and loopback_publish(entry, port))  # noqa: SLF001 - set at placement
            out.append((p, svc))
        return out

    def _containers(self, reg: Registration, r: TenantResident) -> dict[str, ContainerEntry | None]:
        """The node -> container each node's agent reports for resident *r*: by name, else compose service label; for a
        resident that names none, the container the registering process runs in."""
        found: dict[str, ContainerEntry | None] = {}
        for node in self.config.nodes:
            # Another tenant's own container (its client registered from inside it) is never this tenant's, whatever
            # the manifest names: else B could have vramstoker send B's token and lifecycle calls to A's container.
            inv = [e for e in self.inventory.get(node) or [] if self._claimant(e, reg) is None]
            if r.container:
                hits = [e for e in inv if e.name == r.container] or [e for e in inv if e.service == r.container]
            else:
                hits = [e for e in inv if any(_same_id(e.id, cid) for cid in reg.container_ids)]
            if not hits:
                continue
            # Two compose projects with the same service on one host: a registrant's own, else a running one.
            mine = [e for e in hits if any(_same_id(e.id, cid) for cid in reg.container_ids)]
            running = [e for e in hits if e.running]
            found[node] = (mine or running or sorted(hits, key=lambda e: e.name))[0]
        return found

    def _claimant(self, entry: ContainerEntry, reg: Registration) -> str | None:
        """The other tenant whose client registered from inside *entry*, if any."""
        for tenant, other in self.tenants.items():
            if other is not reg and any(_same_id(entry.id, cid) for cid in other.container_ids):
                return tenant
        return None

    # ── reads ────────────────────────────────────────────────────────────────────────────────────────────────────

    def describe_tenants(self) -> list[dict[str, Any]]:
        out = []
        for tenant in sorted(self.tenants):
            reg = self.tenants[tenant]
            out.append(
                {
                    "tenant": tenant,
                    "repo": reg.manifest.repo,
                    "description": reg.manifest.description,
                    "kinds": [k.kind for k in reg.manifest.kinds],
                    "residents": [r.name for r in reg.manifest.residents],
                    "registered_at": reg.registered_at,
                    "seen_at": reg.seen_at,
                    "lapsed": self.lapsed(reg),
                    "admin_token": any(i.token for i in reg.instances.values()),
                    "instances": len(reg.instances),
                    "needs_admin_token": any(r.admin_auth for r in reg.manifest.residents),
                    "placements": [
                        {k: v for k, v in vars(p).items() if k != "tenant" and v is not None}
                        for p in self.placements
                        if p.tenant == tenant
                    ],
                }
            )
        return out

    def describe_services(self) -> list[dict[str, Any]]:
        """Every service vramstoker reads now, configured and registered, for ``GET /services``."""
        out: list[dict[str, Any]] = []
        for s in self.config.services:
            row = s.model_dump(mode="json", exclude={"token_env"})
            row["origin"] = (
                "tenant"
                if isinstance(s, RegisteredService)
                else "operator"
                if isinstance(s, OperatorService)
                else "config"
            )
            if isinstance(s, OperatorService):
                row["admin_token"] = bool(s.headers())
                entry = next((e for e in self.inventory.get(s.node, []) if e.name == s.container), None)
                row["managed"] = entry.managed if entry else None
            elif isinstance(s, RegisteredService):
                reg = self.tenants.get(s.tenant)
                row["lapsed"] = bool(reg and self.lapsed(reg))
                row["admin_token"] = bool(s.headers())
            else:
                row["admin_token"] = bool(s.headers()) if s.token_env else None
                entry = next((e for e in self.inventory.get(s.node, []) if e.name == s.container), None)
                row["managed"] = entry.managed if entry else None
            out.append(row)
        return out

    def _describe_refused(self, name: str) -> dict[str, Any] | None:
        r = self.refused.get(name)
        return {"agent_url": r.agent_url, "at": r.at, "count": r.count} if r else None

    def describe_nodes(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for name, cfg in self.config.nodes.items():
            a = self.announced.get(name) if name not in self.configured_nodes else None
            out.append(
                {
                    "name": name,
                    "agent_url": cfg.agent_url,
                    "gpu": cfg.gpu,
                    "reserve_mb": cfg.reserve_mb,
                    "headroom_mb": cfg.headroom_mb,
                    "same_machine": cfg.same_machine,
                    "origin": "agent"
                    if a
                    else "operator"
                    if name in self.operator_nodes and name not in self.file_nodes
                    else "config",
                    "announced_at": a.announced_at if a else None,
                    "seen_at": a.seen_at if a else None,
                    "lapsed": self.node_lapsed(name),
                    "approved": self.node_approved(name),
                    "containers": len(self.inventory[name]) if name in self.inventory else None,
                    "refused": self._describe_refused(name),
                }
            )
        return out

    # ── persistence ──────────────────────────────────────────────────────────────────────────────────────────────

    @property
    def path(self) -> Path | None:
        return self.state_dir / STATE_FILE if self.state_dir else None

    def _touch(self) -> None:
        # A renewal only moves seen_at: write it now and then, not on every heartbeat-sized renewal.
        now = self.clock()
        last = getattr(self, "_saved_at", None)
        if last is None or now - last > timedelta(seconds=self.config.registration_ttl_s / 3):
            self.save()

    def save(self) -> None:
        path = self.path
        if path is None:
            return
        self._saved_at = self.clock()
        data = {
            "version": STATE_VERSION,
            "tenants": {
                t: {
                    "manifest": reg.manifest.model_dump(mode="json"),
                    "registered_at": reg.registered_at.isoformat(),
                    "approvals": sorted(self.approvals.get(t, ())),
                    "grandfathered": {**vars(g), "until": g.until.isoformat()}
                    if (g := self.grandfathered.get(t))
                    else None,
                    "instances": {
                        cid: {"token": i.token, "seen_at": i.seen_at.isoformat(), "shared": i.shared}
                        for cid, i in reg.instances.items()
                    },
                }
                for t, reg in self.tenants.items()
            },
            "nodes": {
                n: {
                    "agent_url": a.agent_url,
                    "gpu": a.gpu,
                    "announced_at": a.announced_at.isoformat(),
                    "seen_at": a.seen_at.isoformat(),
                    "approved": a.approved,
                }
                for n, a in self.announced.items()
            },
            "operator": {
                "nodes": {n: node.model_dump(mode="json") for n, node in self.operator_nodes.items()},
                "services": {
                    i: {"service": s.model_dump(mode="json", exclude={"origin"}), "token": s._token}  # noqa: SLF001
                    for i, s in self.operator_services.items()
                },
            },
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # it holds admin tokens
            with os.fdopen(fd, "w") as fh:
                json.dump(data, fh, indent=1)
                fh.flush()
                os.fsync(fh.fileno())  # else a power cut after the replace can leave an empty file under the real name
            if self._unreadable_on_load and path.exists():
                stamp = self.clock().strftime("%Y%m%dT%H%M%SZ")
                backup = path.with_name(f"{path.name}.unreadable-{stamp}")
                i = 1
                while backup.exists():
                    backup = path.with_name(f"{path.name}.unreadable-{stamp}-{i}")
                    i += 1
                try:
                    path.rename(backup)
                except OSError as exc:
                    log.warning("registrations_backup_failed", path=str(path), backup=str(backup), error=str(exc))
                else:
                    log.warning("registrations_backed_up", path=str(path), backup=str(backup))
                self._unreadable_on_load = False
            os.replace(tmp, path)
        except OSError as exc:
            log.warning("registrations_not_saved", path=str(path), error=str(exc))

    def _load_approvals(self, tenant: str, row: dict[str, Any]) -> None:
        if "approvals" not in row:  # saved before approvals existed
            until = self.clock() + timedelta(seconds=self.config.registration_ttl_s)
            reg = self.tenants[tenant]
            residents = [r.model_dump_json() for r in reg.manifest.residents]
            self.grandfathered[tenant] = Grandfathered(until, residents, reg.manifest.node, reg.container_ids)
            return
        self.approvals[tenant] = {str(a) for a in row["approvals"] or []}
        if old := row.get("grandfathered"):
            self.grandfathered[tenant] = Grandfathered(**{**old, "until": datetime.fromisoformat(old["until"])})

    def _section(self, data: dict[str, Any], key: str) -> dict[str, Any]:
        """The object under *key*, empty when there is none. Anything else is left out, and the next save keeps the
        file as it was beside the new one, as for a file that cannot be read at all."""
        section = data.get(key) or {}
        if isinstance(section, dict):
            return section
        self._unreadable_on_load = True
        log.warning("registrations_unreadable", path=str(self.path), error=f"{key} is not an object")
        return {}

    def load(self) -> None:
        path = self.path
        if path is None or not path.exists():
            return
        try:
            data = json.loads(path.read_text())
            if not isinstance(data, dict):
                raise ValueError(f"expected an object, found {type(data).__name__}")
        except (OSError, ValueError, RecursionError) as exc:
            self._unreadable_on_load = True
            log.warning("registrations_unreadable", path=str(path), error=str(exc))
            return
        self._unreadable_on_load = False
        for t, row in self._section(data, "tenants").items():
            try:
                instances = {
                    cid: Instance(i.get("token"), datetime.fromisoformat(i["seen_at"]), i.get("shared", True) is True)
                    for cid, i in (row.get("instances") or {}).items()
                    if not cid or CONTAINER_ID.fullmatch(cid)
                }
                if not instances:
                    raise ValueError("no instances")
                self.tenants[t] = Registration(
                    TenantManifest.model_validate(row["manifest"]),
                    datetime.fromisoformat(row["registered_at"]),
                    instances,
                )
                self._load_approvals(t, row)
            except _BAD_ROW as exc:
                log.warning("registration_skipped", tenant=t, error=str(exc)[:300])
        for n, row in self._section(data, "nodes").items():
            try:
                if NODE_NAME.fullmatch(n) and n not in self.configured_nodes:  # config wins; the entry is stale
                    self.announced[n] = AnnouncedNode(
                        _agent_url(row["agent_url"]),
                        int(row.get("gpu", 0)),
                        datetime.fromisoformat(row["announced_at"]),
                        datetime.fromisoformat(row["seen_at"]),
                        # Saved before approvals existed: it already had the tokens, so an upgrade keeps it working.
                        row.get("approved", True) is True,
                    )
            except (*_BAD_ROW, RegistrationError) as exc:
                log.warning("announced_node_skipped", node=n, error=str(exc)[:300])
        operator = self._section(data, "operator")
        for n, row in self._section(operator, "nodes").items():
            try:
                if not NODE_NAME.fullmatch(n) or n in self.file_nodes:
                    raise ValueError("name taken by the config file" if n in self.file_nodes else "bad name")
                self.operator_nodes[n] = NodeConfig.model_validate(row)
                self.announced.pop(n, None)
            except (TypeError, ValueError, ValidationError) as exc:
                log.warning("operator_node_skipped", node=n, error=str(exc)[:300])
        self._combine()
        self._apply_nodes()  # announced nodes too: an operator service may sit on one
        for i, row in self._section(operator, "services").items():
            try:
                svc = OperatorService.model_validate(row["service"])
                if svc.id != i or any(s.id == i for s in self.file_services) or svc.node not in self.config.nodes:
                    raise ValueError("id taken by the config file, or an unknown node")
                self.operator_services[i] = svc.with_token(row.get("token") or None)
            except _BAD_ROW as exc:
                log.warning("operator_service_skipped", service=i, error=str(exc)[:300])
        self._combine()
        log.info(
            "registrations_loaded",
            tenants=sorted(self.tenants),
            nodes=sorted(self.announced),
            operator=sorted([*self.operator_nodes, *self.operator_services]),
        )


# ── helpers ──────────────────────────────────────────────────────────────────────────────────────────────────────


def approval_target(svc: RegisteredService, resident: TenantResident) -> dict[str, Any]:
    """Where vramstoker would send requests for this service, which ones, and whose leases it would take: what the operator
    is shown and approves."""
    # The names it answers, from the manifest (ADR-0026). Its id is left out: that is one of these, or is built from
    # the approved names, and changes when another registration takes or frees a name.
    claims = {svc.adapter, resident.name}
    if resident.target != IN_PROCESS:
        claims.add(target_service(resident.target))
    return {
        "lease_targets": sorted(claims),
        "adapter": svc.adapter,
        "base_url": svc.base_url,
        "container": svc.container,
        "health_path": svc.health_path,
        "unload_path": svc.unload_path,
        "evict_path": svc.evict_path,
        "warm_path": svc.warm_path,
        "admin_auth": resident.admin_auth,
    }


def approval_id(tenant: str, resident: str, node: str, target: dict[str, Any]) -> str:
    """Any change to the target (another port, container, path or lease target) or to whose it is gives another id,
    so it needs approving again. The digest is whole: whoever writes manifests picks every path, and could search for
    a harmless one and a hostile one with the same shortened id."""
    what = json.dumps([tenant, resident, node, target], sort_keys=True)
    return hashlib.sha256(what.encode()).hexdigest()


def _same_id(a: str, b: str) -> bool:
    """Docker ids, one maybe the 12-character short form. Anything shorter, or not hex, matches only itself."""
    if not (CONTAINER_ID.fullmatch(a) and CONTAINER_ID.fullmatch(b)):
        return bool(a) and a == b
    return a.startswith(b) or b.startswith(a)


def _same_secret(a: str | None, b: str | None) -> bool:
    if a is None or b is None:
        return a is b
    return hmac.compare_digest(a.encode(errors="surrogatepass"), b.encode(errors="surrogatepass"))


def _targets(manifest: TenantManifest) -> frozenset[tuple[object, ...]]:
    """What decides where a tenant's admin token is sent: each resident's address and auth, and the node of one that
    runs as a host process (no container). Hints such as ``vram_mb`` are left out, so two instances of a tenant whose
    manifests differ only there (version skew, per-host copies) do not count as a takeover of each other."""
    return frozenset(
        (
            r.name,
            r.adapter,
            r.target,
            r.container,
            r.port,
            r.base_url,
            r.admin_auth,
            None if r.container else manifest.node,
        )
        for r in manifest.residents
    )


def _fingerprint(services: list[ServiceConfig]) -> list[str]:
    return [s.model_dump_json() for s in services]


def _agent_url(url: str) -> str:
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError on a malformed port
    except ValueError as exc:
        raise RegistrationError(f"agent_url is not a URL: {exc}") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise RegistrationError("agent_url must be an http:// or https:// URL with a host")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise RegistrationError("agent_url must not carry credentials, a query or a fragment")
    if any(not c.isprintable() or c.isspace() for c in url):
        # An operator approves a node by reading this address (ADR-0021): it must look like the host it reaches.
        raise RegistrationError("agent_url must not contain spaces or control characters")
    return url.rstrip("/")


def host_of(url: str) -> str:
    host = urlsplit(url).hostname or ""
    return f"[{host}]" if ":" in host else host


def _url_port(url: str | None) -> int | None:
    if not url:
        return None
    with contextlib.suppress(ValueError):
        return urlsplit(url).port
    return None


def _hostname(url: str) -> str:
    return urlsplit(url).hostname or ""


def _scheme_path(url: str | None) -> tuple[str, str]:
    """The scheme and path prefix of a manifest's base_url (``http``, ``""`` without one). Its host is never used."""
    if not url:
        return "http", ""
    parts = urlsplit(url)
    return parts.scheme or "http", parts.path.rstrip("/")


def _loopback_only(p: PortMap) -> bool:
    return bool(p.ips) and all(ip.startswith("127.") or ip == "::1" for ip in p.ips)


def _port(r: TenantResident, entry: ContainerEntry | None, *, node: NodeConfig) -> tuple[int | None, str | None]:
    """The host port that reaches resident *r* in *entry*, or None and why not."""
    want = getattr(r, "port", None) or _url_port(r.base_url)
    return container_port(entry, want, "set port in the manifest", node=node)


def container_port(
    entry: ContainerEntry | None, want: int | None, hint: str, *, node: NodeConfig
) -> tuple[int | None, str | None]:
    """The host port that reaches *entry* (its container port *want*, else the one it publishes for the LAN), or
    None and why not; *hint* says how to name one. Shared by registered residents and the service directory.
    A port published only on loopback is accepted when *node* is marked ``same_machine`` and the host vramstoker dials for
    it is one of the loopback addresses the port is published on (ADR-0028). A loopback ``agent_url`` alone is not
    enough: it may be the near end of a tunnel (#249)."""
    port, why = _pick_port(entry, want, hint)
    if port is not None and entry is not None and (hit := loopback_publish(entry, port)):
        agent_host = _hostname(node.agent_url)
        host = agent_host.rstrip(".").lower()
        only = f"{entry.name} publishes {port} on {', '.join(hit.ips)} only"
        if not is_loopback(host):
            return None, f"{only}: bind it to the LAN or 0.0.0.0"
        if not node.same_machine:
            return None, (
                f"{only}: if this node's agent runs on the broker's own machine, set same_machine: true on the "
                "node, else bind the port to the LAN or 0.0.0.0"
            )
        dialled = ("127.0.0.1", "::1") if host == "localhost" else (str(ipaddress.ip_address(host)),)
        if not set(dialled) & set(hit.ips):
            return None, f"{only}, and vramstoker reaches this node at {agent_host}: publish it on that address"
    return port, why


def loopback_publish(entry: ContainerEntry, port: int) -> PortMap | None:
    """*entry*'s published host *port* when every TCP binding for it is loopback-only, else None."""
    if entry.host_network:
        return None
    hits = [p for p in entry.ports if p.public == port and p.proto == "tcp"]
    return hits[0] if hits and all(_loopback_only(p) for p in hits) else None


def _pick_port(entry: ContainerEntry | None, want: int | None, hint: str) -> tuple[int | None, str | None]:
    if entry is None or entry.host_network:
        return (want, None) if want else (None, f"no port: {hint}")
    tcp = [p for p in entry.ports if p.proto == "tcp"]
    if want:
        hit = next((p for p in tcp if p.private == want), None) or next((p for p in tcp if p.public == want), None)
        if hit is None:
            return None, f"{entry.name} has no port {want}"
        if hit.public is None:
            return None, f"{entry.name} does not publish port {want}"
        return hit.public, None
    published = [p for p in tcp if p.public is not None]
    if len(published) > 1 and len(reachable := [p for p in published if not _loopback_only(p)]) == 1:
        return reachable[0].public, None  # one port for the LAN, the rest loopback-only (a debug or metrics port)
    if len(published) == 1:
        return published[0].public, None
    if not published:
        return None, f"{entry.name} publishes no port"
    ports = ", ".join(str(p.private) for p in published)
    return None, f"{entry.name} publishes several ports ({ports}): {hint}"


def _service_id(name: str, node: str, tenant: str, taken: set[str], several: bool) -> str:
    for sid in ([f"{name}-{node}"] if several else [name, f"{name}-{node}"]) + [f"{tenant}-{name}-{node}"]:
        if sid not in taken:
            return sid
    n = 2
    while f"{tenant}-{name}-{node}-{n}" in taken:
        n += 1
    return f"{tenant}-{name}-{node}-{n}"
