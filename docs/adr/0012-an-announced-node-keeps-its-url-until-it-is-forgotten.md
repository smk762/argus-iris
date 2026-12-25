---
status: accepted
date: 2026-12-13
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [registry, nodes, security]
---

# 0012. An announced node keeps its agent URL until an operator forgets it; a lapse does not free the name

## Context and problem

Agents announce their node with `POST /nodes`, authenticated by the agent token (#47, ADR-0008). That token is shared
by every agent, so it proves that the caller is an agent, not which one. Moving a node to another `agent_url` moves its
registered services with it, and the next reconcile sends their tenants' admin tokens to the new host. The registry
already refused a move while the node was still renewing (`NodeConflict`, 409). Once the node lapsed, though, any host
holding the agent token could announce the name at its own address and take its services and admin tokens. A node can
lapse for ordinary reasons: an agent restart, a network partition. A diff audit raised this (pack
`pack-argus-iris-d6b1359fff`).

## Decision drivers

- The agent token is shared, so it cannot tell whether two announcements come from the same agent
  (`registry.py`, `announce`).
- Admin tokens follow the node's `agent_url` (`Registry.reconcile`; `DESIGN.md` "Self-registration").
- Forgetting a node (`DELETE /nodes/{name}`) needs the caller token, which agents do not hold (`server/app.py`).

## Considered options

1. **The name stays bound to its URL until an operator forgets it.** An announcement at another URL is a 409, lapsed
   or not.
2. **Free the name once it lapses.** This was the earlier rule. It was rejected because any host with the agent token
   could take over a node that had gone quiet (pack `pack-argus-iris-d6b1359fff`).
3. **A per-agent credential bound to the node.** Recorded as an option in the pack. It needs agent and deploy changes
   across hosts, so it is left for later.

## Decision

`Registry.announce` raises `NodeConflict` (409 on `POST /nodes`) for any announcement of a known node at a different
`agent_url`, whether or not the node has lapsed. The same agent at the same URL still renews, and may change its GPU
index. Only `DELETE /nodes/{name}`, with the caller token, frees the name.
`tests/test_registry.py::test_an_announced_node_cannot_be_moved_to_another_agent_url` carries it.

## Consequences

- Good: an agent token alone can no longer redirect a node's services or its tenants' admin tokens.
- Bad: a host whose address really changed (a DHCP lease, a re-IP) stays lapsed until an operator runs
  `DELETE /nodes/{name}`. Its services get no admin token meanwhile, so it fails closed. An agent that relies on its
  caller address (no `VRAMSTOKER_AGENT_URL`) is the likeliest case. `/registry` shows the node as `lapsed` with its last
  refused announcement (`refused`: the URL, when, how many), so the cause is visible without the logs (#131).
- Bad: that `DELETE` needs the caller token (`ARGUS_GPU_BROKER_TOKEN` by default). A broker without one answers 403,
  so the node can only be freed by stopping the broker and removing it from `registrations.json` in the state directory.

## When to revisit

When agents hold per-agent credentials, the broker can tell the same agent at a new address from another agent.

## Sources

- Pack `pack-argus-iris-d6b1359fff` (diff audit, `src/vramstoker/broker/registry.py`).
- `DESIGN.md` "Self-registration"; ADR-0008.
