---
status: accepted
date: 2026-11-16
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [admission, warm, memory]
---

# 0007. Judge a service's room by the most it was seen to hold, and refuse a warm without it

## Context and problem

A manual warm bypassed admission. On an 8 GB node with 20 MiB free, warming a TTS service OOMed part way and left it
holding 1094 MB in `error` (#18). vramstoker also reports a service as `crowded_out` when what admission can never free leaves
less than it needs (#40). Both need a size for the service, and a configured `warm_mb` can be out of date: one TTS
service's figure covered one of its two models, and loading both was unmeasured (#45).

## Decision drivers

- A warm that cannot fit fails part way and leaves memory behind (#18).
- A configured size, or the manifest it came from, goes stale as services change (#45).
- An unknown size should not block a warm (#18).

## Considered options

1. **The larger of `warm_mb` and the observed peak.** vramstoker keeps the most it has seen each service hold.
2. **`warm_mb` alone when it is set.** Used first (#18) and replaced for room checks, because a service that outgrew its
   figure never showed as `crowded_out` (#45).

## Decision

`POST /services/{id}/warm` answers 409 when the node's `admissible_mb` is below what the service needs, less what it
already holds; `?force=true` overrides, and an unknown size is not refused (#18). The size is `warm_mb`, else
`Broker.peaks`, the most vramstoker has seen the service hold (#18). For `crowded_out`, a service's need is
`max(warm_mb, peak)`, and vramstoker logs `resident_over_warm_mb` once per resident when a new peak passes its `warm_mb`, since
the figure and likely its manifest are out of date (#45). Ollama services keep `warm_mb` alone (#45).

## Consequences

- Good: a warm that would OOM is refused before it starts (#18).
- Good: a stale size shows up in the log instead of hiding a crowded node (#45).
- Bad: peaks are kept in memory, so after a broker restart a service with no `warm_mb` has no size until it is seen
  loaded again (#18).
- Bad: manual warm still uses `warm_mb` when it is set, so it can under-ask where `crowded_out` would not (#45).

## When to revisit

When learned p95 footprints exist (`DESIGN.md` status table, planned), which would replace the in-memory peak.

## Sources

- smk762/vramstoker#18 (warm refuses without room), #40 (`crowded_out`), #45 (`max(warm_mb, peak)`).
