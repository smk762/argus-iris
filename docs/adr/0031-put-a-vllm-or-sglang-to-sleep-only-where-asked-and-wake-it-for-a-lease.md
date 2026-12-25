---
status: accepted
date: 2026-12-22
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [adapters, eviction, vllm, sglang]
---

# 0031. Put a vLLM or SGLang to sleep only where the operator asks, and wake it for a lease

## Context and problem

vLLM and SGLang serve one model for as long as they run, and have no unload route. 0.6.0 read them and freed their
memory only by stopping the container (`evict_by: stop`): a restart loads the model from disk again, which takes
minutes for a large one (#207, #209).

Both can release VRAM while running: vLLM's sleep mode (`POST /sleep`, `/wake_up`) and SGLang's
`/release_memory_occupation` and `/resume_memory_occupation`. 0.6.0 called neither, because a sleeping server answers
nothing until woken, its clients call it directly, and nothing would wake it for them.

## Decision drivers

- A wake from host RAM takes seconds; a container start takes a model load.
- A server vramstoker silences for clients that never asked vramstoker is an outage vramstoker caused (the 0.6.0 reasoning).
- vramstoker confirms an eviction by NVML, not the service's word (ADR-0005), and never interrupts work.
- SGLang's release was built for training loops that overwrite the weights afterwards: by default it does not keep
  them.

## Considered options

1. **Opt in per service with `evict_by: sleep`, and wake on a lease.** Chosen (2026-12-22).
2. **Keep `evict_by: stop` as the only way.** The 0.6.0 behaviour; still the default.
3. **Sleep any idle vLLM or SGLang.** Rejected: it silences servers whose clients take no lease.
4. **Wake through a proxy in front of the server.** Rejected: vramstoker decides where work runs and never carries it
   (ADR-0001); #210 is where a gate for clients without leases is decided.

## Decision

A `vllm` or `sglang` service with `evict_by: sleep` is evicted by its own route, through `sleep` and `wake` on its
adapter (`broker/adapters/openai_server.py`). Without that setting vramstoker calls neither route, as before.

- **Sleep.** vLLM: `POST /sleep?level=1&mode=wait`. Level 1 keeps the weights in host RAM, and `mode=wait` lets
  requests in flight finish, where vLLM's default aborts them. SGLang: `POST /release_memory_occupation`, only after
  `/server_info` reports `enable_memory_saver` and `enable_weights_cpu_backup`; otherwise the evict is refused,
  because the server would come back with weights nobody restored. A busy server is refused (409), and the eviction
  is confirmed by NVML like any other.
- **Wake.** A lease granted on the service wakes it before `POST /leases` or `GET /leases/{id}` reports the grant
  (`Broker.wake_for`). The wake runs as the broker's task; the reply waits up to 60 s for it, and a wake that fails
  or takes longer is logged and the lease stands (fail open). `GET /leases/{id}` stays open to read, but only a poll
  with the caller token wakes, and a report-only broker (`VRAMSTOKER_REPORT_ONLY`) never does. A manual warm wakes it too. A server admission put to
  sleep for room is woken again like one it stopped.
- **What vramstoker knows.** vLLM reports its sleep state in `/metrics`. SGLang reports nothing, so the adapter remembers
  what vramstoker did, and a broker that has not yet woken or released an SGLang resumes it before the first lease it
  grants there: a resume does nothing to a server that is not released.
- Admission never puts to sleep the server its lease is for.
- **vLLM dev-mode precondition.** Enabling `evict_by: sleep` for vLLM requires `VLLM_SERVER_DEV_MODE=1`, which also
  exposes vLLM's other development routes without checking `--api-key`. As a precondition for turning it on, the
  operator must keep those routes off any public or untrusted network: bind the server to a loopback or private
  interface, restrict access to trusted hosts with a firewall, or front it with an authenticating reverse proxy (and
  block the dev-mode routes there for non-broker callers). vramstoker cannot verify a server's bind address or proxy from
  `base_url` (a loopback or private URL may still reach a server bound to `0.0.0.0`), so it does not refuse
  `evict_by: sleep` on its own.

## Consequences

- Good: an idle vLLM or SGLang gives its VRAM back in seconds and returns in seconds, without Docker or the agent.
- Bad: with `evict_by: sleep`, a client that takes no lease gets no answer from a sleeping server: its request is
  held until something else wakes it. The docs say so;
  #210 is the place to close that.
- Bad: vLLM's routes need `VLLM_SERVER_DEV_MODE=1`, which exposes its other development routes without a key; vramstoker
  cannot enforce the required bind or proxy mitigation above.
- Bad: the weights sit in host RAM while asleep, and vramstoker does not check there is room for them.
- Bad: a wake needs the VRAM back. In `enforce`, admission makes that room first, since a sleeping server's model
  does not count as loaded; in `observe` nothing does, and the wake can fail.
- Bad: vramstoker cannot see whether an SGLang it did not release itself is released.
- Tried on 2026-12-22 against vLLM 0.35.0 and SGLang 1.0.1 with one small model on one GPU (docs/compatibility.md
  has what was seen). Both hold a request that arrives while asleep and answer it after the wake.

## Sources

- smk762/vramstoker#207, #209; docs/compatibility.md, "Sleep and wake".
- vLLM `vllm/entrypoints/serve/dev/sleep/api_router.py`; SGLang `srt/entrypoints/http_server.py`,
  `srt/managers/scheduler_components/weight_updater.py`, `srt/utils/auth_levels.json`.
