---
status: accepted
date: 2026-12-13
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [security, auth, leases, registration]
---

# 0013. Close every route that changes something while the caller token is unset

## Context and problem

The lease routes (`POST /leases`, heartbeat, release) and tenant registration (`POST`/`DELETE /tenants`) took
`ARGUS_GPU_BROKER_TOKEN` only when the broker had it set, and were open when it did not (`DESIGN.md` "API (v1)"). With
no token, anyone who reached :8120 could register a manifest. Its residents then become services that vramstoker warms and
evicts, and vramstoker sends their admin token (ADR-0008). They could also take leases that make admission evict another
tenant's resident. Warm, evict, peer lookup and forgetting a node were already closed while the token was unset, so
whether a route was protected depended on which route it was.

The suite rule `admin-fail-open` (argus-ci suite-rules, class `fail_open`) flags an access check that lets a request
through when its token is unset (ai-code-auditor pack `pack-argus-iris-b306dbd513`).

## Decision drivers

- Reaching a port that does something is host access (`CLAUDE.md` "Conventions & gotchas"). A deployment that forgets
  the token must fail visibly instead of running open.
- cortex's client reads a 5xx as "broker unreachable" and runs the work through its fallback coordinator. It raises
  `BrokerError` on any other 4xx except 404 (argus-cortex `gpu_broker.py`). A refusal must reach the caller, not
  silently bypass the broker.
- Busy is never a 4xx (ADR-0003). A missing token is not busy: it is a deployment error.

## Considered options

1. **Closed while unset, with a 403.** Every route that changes something needs the token. With none set, the broker
   answers 403, the status warm and evict already used.
2. **Keep open-when-unset, but make it explicit** with cortex's `bearer(open_when_unset=True)`. Rejected: the route
   still runs open in a deployment that forgot the token.
3. **cortex's `bearer()` / `admin_bearer()`.** Rejected for now: they refuse with 503, which cortex's client treats
   as "broker down" and answers by falling back. `admin_bearer` is also unreleased (cortex `dev` only), and its
   loopback-only opt-out does not apply to a broker that serves the LAN.

## Decision

`check_caller` in `src/vramstoker/server/app.py` has no optional mode. It refuses with 403 while
`caller_token_env` (default `ARGUS_GPU_BROKER_TOKEN`) is unset, and with 401 when the bearer token is wrong or missing.
It compares tokens with cortex's `check_bearer`. Reads stay open, except the peer lookup. Tests:
`tests/test_leases.py::test_a_broker_without_a_caller_token_refuses_instead_of_sending_callers_to_the_fallback`.

## Consequences

- Good: a broker without the token cannot be driven by anyone on the network, and a caller learns that at once.
- Bad: a dev or demo broker needs a token set even for leases. Callers need it too (`ARGUS_GPU_BROKER_TOKEN`, which
  `docs/operating.md` already asks every service to set).
- Bad: the report-only staging broker (ADR-0010) holds no tokens, so it now refuses leases and registrations as well.
  It never acts, and the dashboard and reads still work.

## When to revisit

When cortex releases a bearer helper that can refuse with a 4xx, or when callers get per-caller identity (ADR-0004
"When to revisit").

## Sources

- `DESIGN.md` "API (v1)" (the optional token this replaces), `docs/operating.md` "Leases", `SECURITY.md`.
- ADR-0003, ADR-0004, ADR-0008, ADR-0010.
- argus-cortex `src/argus_cortex/gpu_broker.py` (status handling), `src/argus_cortex/auth.py` (`bearer`,
  `admin_bearer`).
- ai-code-auditor pack `pack-argus-iris-b306dbd513` (suite rule `admin-fail-open`).
