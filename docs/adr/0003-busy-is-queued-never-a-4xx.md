---
status: accepted
date: 2026-11-16
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [api, leases, compatibility]
---

# 0003. A busy GPU is a `queued` lease, never a 4xx

## Context and problem

Callers reach vramstoker through argus-cortex's `BrokerCoordinator`, and that client reads status codes: a 404 or a 5xx sends
it to its fallback coordinator, and any other 4xx raises in the caller as the caller's own mistake (#8). The lease routes
had to say "not now" without the client treating it as either an outage or a bug.

## Decision drivers

- cortex's client treats any 4xx other than 404 as a caller error (`CLAUDE.md` "Conventions & gotchas", #8).
- A live caller already in production fell back on 404 as designed and logged an error on other 4xx, so a bad token
  shows up in its logs and not as an outage (#8).
- The cortex client is the suite's one lease contract
  ([cortex ADR-0004](https://github.com/smk762/argus-cortex/blob/dev/docs/adr/0004-share-the-gpu-through-one-lease-contract.md)).

## Considered options

1. **Busy is a lease in state `queued`.** The caller long-polls `GET /leases/{id}?wait_s=` until it is granted.
2. **409 or 429 when busy.** Rejected: the client would raise in every caller (#8).

## Decision

On the lease routes, busy is `queued`, never a 4xx. The only 4xx answers are 404 (an unknown or expired lease, so the
client re-attaches with `resume`), 401 for a bad token, and 422 for a malformed body (#10), plus 409 when a request
resumes another tenant's lease, which is a caller error and not "busy" (#22, `LeaseConflict`). A target no service serves
is still answered: in `observe` it is granted with `node: null` and a reason, so the caller uses its own URL (#10). A
lease no candidate node could ever hold is ended `refused` with a reason in the body, not refused with a status code
(#13). A stalled lease reclaimed under `lease_stall_reclaim` also ends `refused`, so its keepalive gets the refusal
rather than a 404 that would make the client resume it (#24).

## Consequences

- Good: callers need no special handling for a full GPU; they wait as for any queued lease (#10).
- Good: a caller with a bad token fails loudly in its own logs (#8).
- Bad: the outcome is in the body, so a client that only reads status codes cannot tell a grant from a refusal.

## When to revisit

If cortex's client changes how it reads 4xx answers.

## Sources

- smk762/vramstoker#8 (the client's status-code rules, from a live caller).
- smk762/vramstoker#10 (the lease routes and their status codes), #13 (refusal), #22 (409 for another tenant's
  lease), #24 (reclaim ends `refused`).
- `CLAUDE.md` "Conventions & gotchas".
- smk762/argus-cortex ADR-0004.
