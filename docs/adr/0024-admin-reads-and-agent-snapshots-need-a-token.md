---
status: accepted
date: 2026-12-20
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [security, auth]
---

# 0024. The routes that describe the install, and the agent's snapshot, need a token

## Context and problem

`/config`, `/policy`, `/registry` and `/tenants` on the broker, and `/snapshot` on the agent, answered anyone who
reached the port. Together they list hosts, containers, models and how the install is put together. No client outside
this repo reads the broker ones (ADR-0016).

## Considered options

1. **Close those, keep status reads open.** Chosen.
2. **Close every read but `/health`.** A major read-surface change: Home Assistant and Prometheus would need tokens.
3. **Document them as open.** Rejected for a public release.

## Decision

The four broker routes take the caller or the operator token, and are closed while neither is set (as ADR-0013 does for
writes). The agent's `/snapshot` is open while the agent has no token; with one, it takes a read token derived from it
by HMAC (`agent_read.read_token`), or the agent token. The broker sends the read token, only to nodes it may send the
agent token to (ADR-0015). The agent token no longer crosses the network on each poll, and a report-only broker can be
given the read token alone (`VRAMSTOKER_AGENT_READ_TOKEN`), which starts and stops nothing.

## Consequences

- Good: the inventory and config are not public to the network.
- Bad: upgrade the broker before agents that have a token, or the old broker cannot read them.
- Bad: a node added from Manage whose agent has a token is unreadable until the agent announces itself.
- Still open: `/nodes`, `/services`, `/leases`, `/directory`, `/metrics` and the agent's `/metrics`, which names
  containers and processes. Prometheus scrapes those series, not `/snapshot`.
- Inventory and published ports are omitted from `/snapshot` when the agent has no token, so an open poll is not a
  map of the host's ports. The broker needs `VRAMSTOKER_AGENT_TOKEN` (it sends the derived read token) to place services.
  Publish the agent on the monitoring network or behind a loopback proxy.
