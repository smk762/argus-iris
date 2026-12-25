---
status: accepted
date: 2026-12-20
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [directory, discovery, registration, services]
---

# 0028. Use a loopback-only port on the broker's own machine

## Context and problem

[ADR-0009](0009-build-the-suites-service-directory-from-container-labels.md) says a loopback-only bind is reported,
not served, and registered services follow the same rule. That holds between hosts. On a one-machine install the
broker shares the host's network and reaches the agent over loopback, so it can reach a port published only there.
Refusing it made the operator publish to the LAN a service that nothing outside the machine needed (#245).

## Decision drivers

- A loopback publish is the safer bind for a service used on one machine (#245).
- A URL must come from what vramstoker observes, and must work for whoever is given it
  ([ADR-0008](0008-place-a-registered-service-from-the-agents-inventory.md)).

## Considered options

1. **A per-node `same_machine` setting.** Chosen on 2026-12-22 (#249). Explicit, and safe with tunnels.
2. **Accept the port when the node's `agent_url` is one of the loopback addresses it is bound to.** No new setting.
   Shipped in 0.6.0 and withdrawn: `ssh -L 19110:127.0.0.1:9110 gpubox` gives a remote agent a loopback URL, and a
   port `gpubox` publishes on its own `127.0.0.1` was then placed on the broker's, where another service may listen.
   Lifecycle calls, and the admin token where `admin_auth` is set, would go there.
3. **Keep refusing.** A one-machine install must publish to the LAN (#245).
4. **Have the agent prove it shares the broker's host.** Not built: more moving parts than one setting.

## Decision

This amends ADR-0009. `container_port` (`broker/registry.py`) accepts a port published only on loopback when the
node has `same_machine: true` (`NodeConfig`, `broker/config.py`), the host in its `agent_url` is loopback and that
host is one of the bound addresses; `localhost` matches `127.0.0.1` and `::1`. Only the config file or an operator
sets `same_machine`: an announced node never has it. `deploy/standalone/vramstoker.yaml` sets it.

A service placed this way is for callers on the broker's machine:

- `/directory/{peer}` and `/directory/sd` leave such an entry out unless the connection's source address is loopback.
  `/directory` still lists it.
- A lease asked for from a source address that is not loopback is not placed on a registered service published only
  on loopback (`candidates` in `broker/leases.py`). With no other service for the target it is granted without a node
  or a `base_url`, as for a target vramstoker does not manage, and its `reason` says why. It is never a 4xx (ADR-0003).

## Consequences

- Good: a one-machine install can keep its services off the LAN (#245).
- Good: a tunnelled agent is not taken for local, and no lease points a caller at its own loopback (#249).
- Bad: an install from 0.6.0 that keeps its `vramstoker.yaml` must add `same_machine: true`.
- Bad: a caller on the same machine that connects by its LAN address, or from a bridge-networked container, is not
  given the entry or placed on the service.
- Bad: a LAN-published port on a `same_machine` node still gets a `127.0.0.1` URL, for every caller. vramstoker does not
  know the machine's LAN address; give the node a LAN `agent_url` when callers elsewhere use its services.
- Bad: behind a reverse proxy on the broker's machine every caller's source address is loopback.

## Sources

- smk762/vramstoker#245 (the report), #246 (the change), #249 (the gaps, and the decision that closed them).
