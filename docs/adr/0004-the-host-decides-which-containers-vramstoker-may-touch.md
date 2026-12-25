---
status: accepted
date: 2026-11-15
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [security, agent, containers]
---

# 0004. The host decides which containers vramstoker may touch; nothing sent to the broker widens it

## Context and problem

The node agent runs with the Docker socket and `pid: host` (#2), so it is root-equivalent on its host (`CLAUDE.md`
"Conventions & gotchas"). The broker needs it to start a stopped service (#3), restart a resident whose unload left
memory behind (#14), and stop an external service for a lease (#30). Self-registration later let any service send the
broker a manifest naming containers (#47). If the broker's config or a manifest could choose which containers the agent
acts on, anyone who could edit one or reach `POST /tenants` could stop or restart anything on a GPU host.

## Decision drivers

- Reaching the agent's port is host access; a container action must need a secret (#2).
- Broker config lives on another host than the agent, and manifests come from services over the network (#47).
- With `ARGUS_GPU_BROKER_TOKEN` unset, `POST /tenants` is as open as the lease routes (#47).

## Considered options

1. **Token and the agent's own allowlist.** Every container action needs `VRAMSTOKER_AGENT_TOKEN` and a container on the
   agent's `VRAMSTOKER_AGENT_CONTAINERS`, set on that host.
2. **Let the broker's config name the containers it manages.** Rejected: broker config would widen what a
   root-equivalent agent does (#3).
3. **Let a registered manifest name them.** Rejected: a registration could then direct actions at any container (#47).

## Decision

`POST /containers/{name}/{start|stop|restart}` on the agent needs `VRAMSTOKER_AGENT_TOKEN` **and** a container on the agent's
own `VRAMSTOKER_AGENT_CONTAINERS` allowlist; with no token, actions are disabled (#2). Broker config and POSTed manifests never
widen the allowlist (#3, #47, `CLAUDE.md`). The one other route onto it is a host's own choice: an agent with
`VRAMSTOKER_AGENT_MANAGE_LABEL=1` also allows containers labelled `vramstoker.manage=true` in that host's compose files (#47).
Every caller of container actions goes through this check: warm (#3), restart (#14), stop-to-evict (#30). The service
directory, which lists every labelled container, is read-only (#48, #49).

## Consequences

- Good: a leaked broker token, a bad config or a hostile registration cannot act on a container the host did not list.
- Bad: adding a stoppable or restartable service needs a change on its host as well as in the broker (#30).
- Bad: the agent token is one shared secret for every agent (`DESIGN.md` "Decisions").

## When to revisit

If the agent or broker needs per-caller identity, for example to attribute actions (`DESIGN.md` "Decisions").

## Sources

- smk762/vramstoker#2 (agent actions behind token and allowlist), #3 (warm), #14 (restart), #30 (stop-to-evict),
  #47 (registration, the label opt-in), #48 and #49 (the read-only directory).
- `CLAUDE.md` "Conventions & gotchas" ("The agent is root-equivalent").
- `DESIGN.md` "Decisions" (separate caller and agent tokens).
