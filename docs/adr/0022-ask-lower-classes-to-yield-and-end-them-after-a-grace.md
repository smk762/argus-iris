---
status: accepted
date: 2026-12-20
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [leases, scheduling, preemption]
---

# 0022. A waiting higher class asks preemptible leases to yield, and ends them after a grace, only when switched on

## Context and problem

vramstoker asked a granted lease to yield only when it was stalled ([ADR-0006](0006-a-heartbeat-proves-liveness-not-work.md)).
A busy `batch` or `background` lease was never asked, however long it ran and whatever queued behind it, so a multi-day
background bake could hold a node against an interactive request (#195). `DESIGN.md` "Scheduling" planned cooperative
preemption with a `yield_grace`.

## Decision drivers

- A CUDA kernel cannot be stopped safely; the client releases at its next safe point (`DESIGN.md` "Scheduling").
- Actions ship report-only first ([ADR-0002](0002-every-action-ships-report-only-first.md), #195).
- "Busy" stays `queued`, never a 4xx ([ADR-0003](0003-busy-is-queued-never-a-4xx.md)).
- Ending a lease is the most disruptive thing vramstoker does to a caller (ADR-0006).
- Releasing a lease does not free the model its service keeps loaded (#195).

## Considered options

1. **Ask by priority, end after a grace, behind a switch.**
2. **Let waiting keep raising a lease's class without limit.** Rejected: after 600 s a queued `background` lease sorts
   ahead of a fresh `interactive` one, and would take the memory just yielded to it (#195).

## Decision

`LeaseBook` acts only with `admission: enforce` and `preempt_by_priority: true` (default `false`). Otherwise it logs
`lease_would_yield` and counts `vramstoker_lease_preemptions{outcome="would_ask"}`; in `observe`, where nothing queues, that
is for a grant that fit nowhere and had nothing to evict.

- Asked only for a queued lease that neither fits nor has an eviction plan: preemptible leases of a lower class than
  its own (not its aged one) on one node, never `realtime`; lowest class first, then the youngest grant, as few as free
  enough by declared footprint, counting what could be evicted once they are gone. If that is not enough, nobody is
  asked. A lease already asked stays the choice, since cortex's client does not forget the request.
- The grace (`yield_grace_s`, 120 s) starts at the first heartbeat reply carrying the request, so a client is never
  ended before it could have known. The lease is not extended past it, ends `refused` ("preempted"), and a `resume` of
  it stays refused. It is ended only while ending the asked leases would still make room: where it would not (the
  card filled from elsewhere), or a yield on that node is still settling, it stays asked and lives on its heartbeats.
- The request is withdrawn when the waiting lease is released, dropped, granted or moved to another node, or when an
  eviction alone will make room for it. Where another waiting lease takes over the ask at once, the grace runs on.
- After an asked lease ends, no further lease on that node is asked for `admission_min_idle_s + evict_confirm_s`, so
  NVML can show the memory ([ADR-0005](0005-confirm-an-eviction-by-nvml-not-the-services-word.md)) and admission can
  evict the model it left loaded.
- While this is on, waiting raises no lease past `batch`, and a `background` lease aged to `batch` still goes after a
  `batch` one: ahead of it, its reservation would keep that request from asking anybody.

## Consequences

- Good: background work can run on idle capacity and give it back.
- Bad: under steady `interactive` demand a `batch` or `background` lease can now wait indefinitely, and so can a
  `background` one under steady `batch` demand.
- Bad: footprints are declared, not learned, so vramstoker can ask one lease too few (it asks again) or one too many.
- Bad: a client that ignores the request keeps using memory after its lease ends; the waiter stays `queued` until NVML
  shows it free.
- Bad: a model the yielded lease leaves loaded is evicted only after `admission_min_idle_s`.

## When to revisit

When the `would_ask` logs from production show whom it would disrupt, to decide whether to switch it on; or when learned
footprints exist.

## Sources

- smk762/vramstoker#195; `DESIGN.md` "Scheduling"; argus-atlas#54 (the client side).
