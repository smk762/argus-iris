---
status: accepted
date: 2026-12-20
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [security, auth]
---

# 0027. An agent with no token shows its container inventory to callers on its own machine only

## Context and problem

`/snapshot`'s `inventory` (compose labels and published ports) was withheld from everyone when the agent has no token.
The one-machine install sets no agent token, because a token also lets the agent start and stop containers. Its broker
got no inventory: the directory was empty and no tenant's manifest became a service.

## Considered options

1. **Show it to loopback callers only.** Chosen.
2. **Show it to anyone while there is no token.** Rejected: it maps the host to the network.
3. **Give the one-machine install a token.** Rejected for now: a new read-only secret for the two containers to share.

## Decision

With no `VRAMSTOKER_AGENT_TOKEN`, `/snapshot` carries the inventory when the caller connects from a loopback address, names
a loopback host (`localhost`, `127.x`, `::1`) and sends no forwarding header (`Forwarded`, `X-Forwarded-For`,
`X-Real-IP`). With a token, nothing changes (ADR-0024).

A port Docker publishes to a bridge-networked agent (`deploy/agent.compose.yaml`) arrives from a bridge address, not a
loopback one, so it gets none. The host name turns away a browser on the machine whose page's name was rebound to
loopback; it is no defence against a client that writes its own `Host`.

## Consequences

- Good: the one-machine install lists and registers services again, with no token and no container actions.
- Bad: any process or user on that machine can read the list, Docker access or not.
- Bad: a proxy or tunnel on the machine that adds no forwarding header (a TCP forwarder, a userspace VPN, a Windows
  `portproxy` into WSL) passes the list on to a caller that names a loopback host.
- A token-less agent read from another host, or by a broker in a bridge-networked container, still shares none: set
  `VRAMSTOKER_AGENT_TOKEN` there.

## Sources

- `agent/app.py`; [ADR-0024](0024-admin-reads-and-agent-snapshots-need-a-token.md).
