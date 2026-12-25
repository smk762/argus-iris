---
status: accepted
date: 2026-12-16
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [registry, nodes, security, auth]
---

# 0020. Forgetting an announced node takes the operator token

## Context and problem

ADR-0012 keeps an announced node bound to its agent URL until an operator forgets it, because the node's services and
their tenants' admin tokens follow the name. It left `DELETE /nodes/{name}` to the caller token, the only one besides
the agents' that the broker had when it was written. Every service that takes leases holds the caller token, so it does
not mark an operator. Someone holding the caller token and the shared agent token could forget a node, announce its
name from another host and receive those admin tokens. A diff audit raised this (pack `pack-argus-iris-f7c6b35d62`).

ADR-0015 has since added an operator token that callers never hold, for changes to vramstoker's own nodes and services.

## Decision drivers

- A forget decides where a node's admin tokens may go next (ADR-0012), so it should take an operator.
- The caller token is held by every service (ADR-0013, ADR-0015).
- `DELETE /operator/nodes/{name}` already takes the operator token for nodes added from the dashboard.

## Considered options

1. **The operator token on `DELETE /nodes/{name}`.** Chosen. The route and its replies stay, only the token changes.
2. **Keep the caller token.** Rejected: the guard ADR-0012 describes would rest on a token every service has.
3. **Per-agent credentials** (ADR-0012, option 3). Still open. It needs agent and deploy changes across hosts.

## Decision

`DELETE /nodes/{name}` calls `check_operator`: 403 while `VRAMSTOKER_OPERATOR_TOKEN` is unset on the broker, 401 for any other
token, the caller's included. This replaces the sentence in ADR-0012 that gives the forget to the caller token; the
rest of ADR-0012 stands. The dashboard asks for the operator token on a node's Forget, and hides the button where the
broker has none. `DELETE /tenants/{tenant}` keeps the caller token, since cortex's client signs off with it.
`tests/test_registry.py::test_only_the_operator_token_forgets_a_node` carries it.

## Consequences

- Good: the caller and agent tokens together can no longer move a held node.
- Bad: a script that forgets nodes with the caller token gets a 401 until it sends the operator token.
- Bad: a broker without an operator token cannot forget a node over the API. Set one, or stop the broker and remove the
  node from `registrations.json`.
- Bad: a proxy that adds the tokens (ADR-0017) has to pick the operator token for this route. The Home Assistant
  add-on's adds it only under `/operator`, so Forget on a node answers 401 there, and a token typed in the dashboard
  does not help, because that proxy drops it. The add-on needs that change before it ships a broker with this one.
- It guards names that are already held. What a new name may receive is not decided here.

## When to revisit

When agents hold per-agent credentials (ADR-0012), or the dashboard gets logins (ADR-0015).

## Sources

- Pack `pack-argus-iris-f7c6b35d62` (diff audit, `CHANGELOG.md`).
- ADR-0012, ADR-0013, ADR-0015; `src/vramstoker/server/app.py` (`forget_node`, `check_operator`).
