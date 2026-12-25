---
status: accepted
date: 2026-11-16
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [eviction, nvml, residency, admission]
---

# 0005. Confirm an eviction by the GPU's free memory, not by the service's word

## Context and problem

Admission evicts residents to make room for a lease (#13), and idle-kill evicts them on a timer (#14). Both act through
each service's own route: Ollama's `keep_alive: 0`, ComfyUI's `/free`, an argus-http `evict_path` or `unload_path`
(#12). A service's answer is not proof the memory came back. Ollama drops a model from `/api/ps` at once, and a service
can report `unloaded` while its runner still holds the memory (#12). A lease granted on that word would OOM.

## Decision drivers

- A service's reply and the GPU disagree in practice (#12).
- An unload often leaves memory behind (a CUDA context, an allocator cache) that only a restart frees (#6).
- A resident can be loaded again while vramstoker waits for the unload to show (#33).

## Considered options

1. **Confirm on NVML.** Re-poll the node until the GPU's free memory has risen by at least half of what the resident
   held.
2. **Trust the service's reply.** Rejected for the reasons above (#12).

## Decision

`evict_resident` polls the node just before evicting, for a fresh baseline and busy flag, then re-polls every second for
up to `evict_confirm_s` (30 s) until the GPU's free memory has risen by at least half of what the resident held (#12).
A busy resident is refused with 409 and never called (#12). A confirmed eviction reports `residual_mb`, what it left
behind (#12), and the broker remembers it, so a resident at its residual counts as evicted for idle-kill and admission
instead of being evicted again every minute (#14). A resident that grew during the wait, or reports `model_state: gpu`,
has no residual recorded, and a service that says `gpu` clears an old one (#33). Residual memory is freed by restarting
the container only when the resident is `unloaded`, never when it is on the CPU, where the warm copy is the point of the
evict (#16).

## Consequences

- Good: admission grants against memory that is really free.
- Good: a resident's leftover memory is visible (`residual_mb`) and becomes a restart candidate instead of a repeated
  unload (#14).
- Bad: an eviction takes up to 30 s to confirm, and the lease waits `queued` meanwhile (#13).
- Bad: another process freeing memory at the same moment can confirm an eviction that did not happen.

## When to revisit

If the services' own replies become reliable enough to trust, for example a resident contract that reports memory
measured after the unload.

## Sources

- smk762/vramstoker#6 (residual memory found live), #12 (evict through adapters, confirmed by NVML), #13 (admission's
  evictions), #14 (remembered residuals, restarts), #16 (never restart from the CPU), #33 (a reload during the wait).
