---
status: accepted
date: 2026-12-16
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [registry, nodes, security, auth]
---

# 0021. An operator approves an announced node before it gets any tenant's admin token

## Context and problem

An agent joins by announcing itself with the agent token (ADR-0008), which every agent shares. Vramstoker then places a
tenant's residents wherever an agent reports their containers, and sends that tenant's admin token to the ones with
`admin_auth`. The inventory is the agent's own word. ADR-0012 and ADR-0020 guard names that are already held, and
neither says what a new name may receive. A diff audit raised this (pack `pack-argus-iris-d1aeaf43a6`).

## Decision drivers

- The agent token shows that a host may join, not that it may hold a service's secret.
- Adding a GPU machine should stay one command (ADR-0019), and most homelab services have no admin token.
- An upgrade must not break a running fleet.

## Considered options

1. **An operator approves the node.** Chosen. One click, and only where admin tokens are used.
2. **Per-agent credentials** (ADR-0012, option 3). Says which agent is calling, but needs agent and deploy changes on
   every host, and something still has to decide which credentials to trust. Still open.
3. **Hold the node back entirely until it is approved.** Rejected: a paired machine would show nothing until a second
   step that most people do not need.
4. **Approve the name when the pairing command is made.** Rejected: any holder of the agent token could announce that
   name first, and the approval would be for an address nobody had seen.

## Decision

An announced node starts unapproved. It is polled, its services are placed and it takes leases, but
`Registry.reconcile` gives its services no admin token. `POST /operator/nodes/{name}/approve`, with the operator token,
approves it. The body names the `agent_url` the operator saw, and another one is a 409, since the name may have been
forgotten and announced elsewhere in the meantime. The approval is saved with the node in the state directory and ends when it is forgotten. An
`agent_url` with spaces or control characters is refused, since an operator approves by reading it.

Nodes from the config file or added by an operator (ADR-0015) need none. Announced nodes saved by a broker from before
this decision count as approved. `tests/test_registry.py` carries it
(`test_an_announced_node_gets_no_admin_token_until_an_operator_approves_it`).

## Consequences

- Good: the caller and agent tokens together no longer bring an admin token to a host no operator has seen.
- Bad: warm and evict fail on a new node's `admin_auth` services until someone approves it. `/registry` and the dashboard
  say so on the node.
- Bad: a broker with no operator token cannot approve. Such a node has to go in `vramstoker.yaml`.
- Bad: nodes known before the upgrade are trusted as they were. An operator should look through them once, and again
  after a rollback to 0.4.0, which drops the mark from the nodes it saves.
- Bad: approvals are kept in the state directory. A broker without one forgets them at every restart; its nodes
  belong in `vramstoker.yaml`.
- It covers admin tokens only. An unapproved node can still take leases and change a service's id by reporting the same
  container, as before.

## When to revisit

When agents hold per-agent credentials, or if unapproved nodes should not take leases either.

## Sources

- Pack `pack-argus-iris-d1aeaf43a6`; ADR-0008, ADR-0012, ADR-0015, ADR-0019, ADR-0020.
- `src/vramstoker/broker/registry.py` (`approve_node`, `node_approved`, `reconcile`).
