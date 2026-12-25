---
status: superseded
date: 2026-12-20
deciders: [smk762]
supersedes: []
superseded-by: [26]
tags: [security, registry, auth]
---

# 0025. A tenant's service gets no request until an operator approves where it is and which paths it uses

## Context and problem

Every caller shares one token, and a registered manifest names its own port and paths. A caller could make the broker
POST to any path on a port of a GPU node, including a service that listens only on that machine's loopback.

## Considered options

1. **An operator approves each service's address and paths.** Chosen.
2. **Approve only residents without a container.** Containers could still be sent any path on their published ports.
3. **Drop container-less residents.** No approval step, and paths stay free.

## Decision

A registered service starts unapproved: it is listed, and vramstoker sends it nothing (no read, warm, evict,
keep-alive, or container start or stop). No lease is placed on it (a lease for its target is granted as for a service
vramstoker does not manage, with no address), admission does not plan to evict it, and what it holds counts as unfreeable. `POST /operator/tenants/{tenant}/approve`, with the operator token, names the
approval ids the operator saw. An id covers the node, adapter, address, container, every path and `admin_auth`, so any
change needs a new approval, and going back to an approved shape does not. Approvals end when the tenant is purged.
Registrations saved before this are approved as their services are first placed, within `registration_ttl_s` of the
first start: the same resident and manifest node, once per node, and for a resident with no container only a container
its processes had registered from. Config-file and operator services need none.

## Consequences

- Good: the caller token no longer reaches anything an operator has not seen.
- Bad: a new tenant's service shows as down, and vramstoker gives leases for it no address, until someone approves it.
- Bad: a container recreated with another published port needs approving again.
