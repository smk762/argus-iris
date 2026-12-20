---
status: proposed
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
- A URL must come from what iris observes, and must work for whoever is given it
  ([ADR-0008](0008-place-a-registered-service-from-the-agents-inventory.md)).

## Considered options

1. **Accept the port when the node's `agent_url` is one of the loopback addresses it is bound to.** No new setting.
2. **A per-node "same machine" setting.** Explicit, and safe with tunnels, but one more thing to set (#249).
3. **Keep refusing.** A one-machine install must publish to the LAN (#245).

## Decision

This amends ADR-0009. `container_port` (`broker/registry.py`) accepts a port published only on loopback when the host
in the node's `agent_url` is loopback and is one of the bound addresses; `localhost` matches `127.0.0.1` and `::1`.
`/directory/{peer}` and `/directory/sd` leave such an entry out unless the connection's source address is loopback.
`/directory` still lists it.

## Consequences

- Good: a one-machine install can keep its services off the LAN (#245).
- Bad: an agent reached through a tunnel on loopback is taken for local (#249).
- Bad: a lease's `base_url` is the same for every caller, so one elsewhere gets a URL pointing at itself (#249).
- Bad: a caller on the same machine that connects by its LAN address, or from a bridge-networked container, is not
  given the entry.

## When to revisit

If someone runs an agent behind a tunnel, or callers off the machine lease a loopback-only service (#249).

## Sources

- smk762/argus-iris#245 (the report), #246 (the change), #249 (the gaps).
