---
status: accepted
date: 2026-12-20
deciders: [smk762]
supersedes: [25]
superseded-by: []
tags: [security, registry, auth]
---

# 0026. An approval covers where a tenant's service is, which paths it uses and which lease targets it claims

## Context and problem

[ADR-0025](0025-an-operator-approves-a-tenants-services.md) made an operator approve a registered service's address and
paths. Its approval id left out the names the service answers leases for, taken from the manifest's resident name,
adapter and `target`. Any holder of the shared caller token could register an approved service again with another
`target` (`comfyui:x`), keep the address and paths, stay approved, and be given `comfyui` leases, and so their callers'
requests (`smk762/argus-iris#238`).

## Considered options

1. **The approval also covers the lease targets the manifest claims.** Chosen.
2. **Cover the service id too.** The id gains or loses a suffix when another tenant's registration, or an operator,
   takes or frees a name, so an unapproved caller could undo another tenant's approval.
3. **Keep approvals given without the targets.** An old id does not say which targets the operator would have seen.

## Decision

A registered service starts unapproved: it is listed, and iris sends it nothing (no read, warm, evict, keep-alive, or
container start or stop). No lease is placed on it (a lease for its target is granted as for a service iris does not
manage, with no address), admission does not plan to evict it, and what it holds counts as unfreeable.
`POST /operator/tenants/{tenant}/approve`, with the operator token, names the approval ids the operator saw. An id
covers the node, adapter, address, container, every path, `admin_auth` and the lease targets (the resident's name, its
adapter and the service half of its `target`), so any change needs a new approval, and going back to an approved shape
does not. The service id is not covered apart from these: it is the resident's name, or is built from the tenant, name
and node. The dashboard shows all of it beside **Approve** (`approval_target` in `broker/registry.py`). Approvals end
when the tenant is purged. Config-file and operator services need none. An id is a whole SHA-256: the registrant picks
the paths, so a shortened one could be searched for two manifests that share it.

A registration saved before approvals existed (0.5.0 and earlier) is approved as its services are first placed, as in
ADR-0025: the same resident and manifest node, once per node, within `registration_ttl_s` of the first start, with the
targets it was saved with, since it already receives those leases. A target it claims after that needs an operator.
An approval given by a development build that did not cover targets no longer matches: the operator approves again.

## Consequences

- Good: a caller cannot turn an approved service into the destination for another service's leases.
- Bad: a changed `target`, like a changed port or path, takes the service out until an operator approves it.
- Bad: services approved on a development build of 0.6.0 need approving once more.
- Bad: a registration saved before approvals keeps any target it claimed then without an operator seeing it; it is
  listed under **Services**. Forgetting the tenant there ends that approval: when it registers again, an operator has
  to approve it.
- Bad: an approval covers what a service is and which leases it takes, not the manifest's other fields.

## Sources

- `smk762/argus-iris#238`; [ADR-0025](0025-an-operator-approves-a-tenants-services.md);
  `broker/leases.py` `candidates`, `broker/registry.py` `_place`, `broker/residency.py` `host_ram_limit`.
