---
status: accepted
date: 2026-11-15
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [scope, broker, leases]
---

# 0001. Decide whether, where and after what GPU work runs; never run it

## Context and problem

Several GPUs are shared by the Argus services and by software outside the suite, and nothing coordinated them: the
only lease was a host-local `flock` plus a free-VRAM snapshot, most GPU services took none, a busy service answered 409
and its callers polled it by hand, and each repo kept its own idle and keep-alive timer pulling a different way
(`DESIGN.md` "Problem").

The suite needed one place that answers "may this job start now, on which node, and what must be unloaded first".
The question was whether that place should also run the work, as a task queue does.

## Decision drivers

- The work already runs in ComfyUI, Ollama and in-process models, none of which is a queue worker (`DESIGN.md` "Why
  not Taskiq").
- The admission logic has to be written by hand whichever framework carries it (`DESIGN.md` "Why not Taskiq").
- A coordinator that fails must not take the services down with it (`DESIGN.md` "Broker", "Decisions").

## Considered options

1. **A purpose-built broker that decides and does not run work.** Callers ask, run the work where it already runs,
   and release.
2. **Taskiq or another task queue.** Rejected: it answers "which worker runs this task", ComfyUI and Ollama are not its
   workers, its Redis brokers have no real priority, and its scheduler only submits on a cron (`DESIGN.md` "Why not
   Taskiq").

## Decision

vramstoker decides **whether** a GPU job may start now, **on which node**, and **what has to be unloaded first**, and
does not run the work (`DESIGN.md` "Problem"). Callers take a lease through argus-cortex's client, which is the suite's
one lease contract ([cortex ADR-0004](https://github.com/smk762/argus-cortex/blob/dev/docs/adr/0004-share-the-gpu-through-one-lease-contract.md)),
and release it when done. There is one broker, holding its state in memory; after a restart, clients re-attach on their
next heartbeat (`DESIGN.md` "Broker"). When it is down, callers run uncoordinated: fail-open is accepted (`DESIGN.md`
"Decisions"). No Redis; vramstoker reads the policy's cron fields itself (#14, `broker/policy.py`).

## Consequences

- Good: no service changes how it runs its work; adopting vramstoker is taking a lease around it (#8, #10).
- Good: no external queue store to operate (`DESIGN.md` "Broker").
- Bad: work submitted without a lease is not gated; vramstoker sees it only as unannounced load (`DESIGN.md` "Decisions").
- Bad: while vramstoker is down, the NVML free-memory check in the client is the only guard (`DESIGN.md` "Broker").
- Bad: queued requests are lost on a broker restart; the client re-posts them with the same idempotency key (`DESIGN.md`
  "Broker", #10).

## When to revisit

If several brokers are needed (more hosts than one broker can poll), or if lease history must survive a restart before
the planned SQLite event log exists (`DESIGN.md` status table).

## Sources

- `DESIGN.md` "Problem", "Why not Taskiq", "Broker", "Rollout", "Decisions" (written 2026-11-15, `62756f5`).
- smk762/vramstoker#2 (observe-only broker and agents), #8 and #10 (the lease API), #14 (policy windows).
- smk762/argus-cortex ADR-0004.
