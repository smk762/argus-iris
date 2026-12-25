---
status: accepted
date: 2026-11-18
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [leases, liveness, scheduling]
---

# 0006. A heartbeat proves the client is alive, not that it is working: flag stalls, ask to yield, reclaim only by opt-in

## Context and problem

A granted lease lives as long as its client heartbeats (#10). On 2026-11-18 a 17 GB, non-preemptible lease kept beating
for 1 h 38 min from a keepalive loop that had outlived its job: the service under it sat idle at 0% GPU utilisation,
the reservation held, and another job queued behind it with nothing idle to evict (#24). Nothing in vramstoker could notice.

## Decision drivers

- A heartbeat is sent by a loop, not by the work (#24).
- Some work is CPU-bound for a while under a GPU lease and must not be judged idle (#24).
- Ending someone's lease is the most disruptive thing vramstoker can do to a caller; it should not happen by default (#24).

## Considered options

1. **Watch for GPU activity under the lease.** Flag it, ask it to yield while it blocks the queue, and reclaim only when
   the operator opts in.
2. **Rely on the TTL.** Rejected: the lease never expired, because it kept beating (#24).

## Decision

A granted lease records `active_at`, the last sign of work under it: its target resident on its node busy or used in
the last 60 s, a heartbeat that changes `progress`, `stage` or `peak_vram_mb`, or, for a target with no resident, the
node's GPU utilisation above 0. An unreachable node is never judged (#24). After `lease_stall_s` (default 1800 s;
`null` turns it off) with no activity, the lease gets `stalled_at` and a `lease_stalled` log line, and while a queued
lease waits on its node its heartbeat replies set `yield_requested` (#24). With `lease_stall_reclaim: true`, off by
default, a lease that ignores the yield for `lease_stall_s / 2` more is ended `refused`, and resumes of that id stay
refused for 24 h ([ADR-0003](0003-busy-is-queued-never-a-4xx.md), #24). Activity coming back clears the flag (#24).

## Consequences

- Good: a stuck lease is visible on the dashboard and in `vramstoker_leases_stalled` instead of silently blocking a node.
- Good: a client that honours `should_yield()` gives the GPU back without being cut off.
- Bad: with reclaim off, a client that ignores the yield still holds the node until its TTL (#24).

## When to revisit

When stalls have been seen live often enough to judge whether reclaim should be on by default; none had been when this
shipped (#24).

## Sources

- smk762/vramstoker#10 (heartbeat liveness), #24 (the stall watchdog and the incident behind it).
