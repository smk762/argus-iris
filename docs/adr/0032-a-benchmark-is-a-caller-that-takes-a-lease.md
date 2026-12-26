---
status: accepted
date: 2026-12-25
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [scope, broker, leases, benchmark]
---

# 0032. A benchmark is a caller that takes a lease, and the broker hosts one only when asked

## Context and problem

The measured VRAM catalogue (#318) needs figures that compare across fleets: the same workload on a known model and
card, with time and power beside the VRAM. Watching what users happen to run gives none of that, so the dashboard gets
a "Test my system" button and the CLI a `bench` command.

A benchmark sends work to a GPU service. ADR-0001 says iris decides whether, where and after what GPU work runs, and
never runs it.

## Decision drivers

- ADR-0001's reason: the work already runs in services that are not queue workers, and iris must not become a task
  queue for callers.
- A benchmark must not disturb real work, or it will not be run on a fleet that is in use.
- The button has to work for someone who only has the dashboard.

## Considered options

1. **The benchmark is a lease client; the broker starts one in its own process when an operator asks.** Chosen.
2. **The broker measures directly, with no lease**, as it calls `warm_path`. Rejected: a load and half a minute of
   generation are work, and work that skips admission is what the lease exists to prevent.
3. **CLI only.** Rejected: the people the button is for do not have a shell on the broker.
4. **The browser runs it.** Rejected: the browser often cannot reach the service, and Ollama refuses other origins.

## Decision

`argus_iris.bench` is a caller. It reads the broker's open routes, takes a `batch`, preemptible lease on
`<service>:<model>` as tenant `iris-bench`, heartbeats it, calls the service the grant names, and releases with the
peak it saw. It sends the service work only under a granted lease, and stops between runs when a heartbeat reply asks
it to yield. `argus-iris bench` runs it from a shell.

`POST /bench` runs the same code inside the broker, as a client of the broker's own routes over an in-process
transport: the same lease, heartbeat and release, with the caller token checked like anyone's. It needs the caller
token, is refused on a report-only broker, and one runs at a time. The broker adds no way to submit other work: the
workload is fixed in the code, and the request names only a service and a model.

It benchmarks only a model the broker already lists as pulled on an Ollama it reads, downloads nothing and sends no
`keep_alive`. A loaded model runs with the context it has, so the benchmark causes no reload.

Reports stay in the broker's memory. Sending one anywhere is a separate decision (#318).

## Consequences

- Good: ADR-0001 holds. The broker still decides and never queues callers' work; the benchmark is one more tenant in
  the lease list, visible on the dashboard like any other.
- Good: on an enforcing broker a benchmark waits, spills nothing and makes way for higher classes.
- Bad: the broker process now sends generation requests to a service when asked, which it did not before. It is
  bounded by the fixed workload and the caller token.
- Bad: with `admission: observe` every lease is granted, so a benchmark can run beside real work and both slow down.
  The report cannot tell; power is the whole card's.
- Bad: a model that is not loaded is loaded, and on an enforcing broker that can evict an idle resident, as any lease
  can.
