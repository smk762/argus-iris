# vramstoker design

Written before the code (2026-11-15) and kept up to date since. What is built, and what is still a plan:

| Part | State |
|---|---|
| Node agents, adapters, accounting, dashboard, metrics | Built |
| Leases: priority classes with aging, head reservation, spill, heartbeat expiry, eviction plans | Built (`admission: observe` or `enforce`) |
| Residency: idle-kill, pins and restore, restarts, schedule windows | Built, report-only per rule until `enforce: true` |
| Stall watchdog, crowded-out reporting | Built |
| Self-registration and service directory | Built |
| Yield requests | Built: stalled leases, and preemption by priority behind `preempt_by_priority` (report-only by default) |
| SQLite history and `/stats`, learned p95 footprints, affinity by checkpoint and LoRA | Planned |

## Problem

Three GPUs are shared by the Argus services and by software outside the suite. Today nothing coordinates them:

- Only argus-lens and argus-curator take a lease (`argus_cortex.gpu.LeaseCoordinator`), and that lease is a host-local
  `flock` plus a free-VRAM snapshot. It cannot see another host, holds no reservation, and has no priority.
- ComfyUI, Ollama, a2f, MisoTTS, darkroom, atlas, proof and forge never take it.
- darkroom refuses a second generation with 409. mint and mask poll it every 5 s for up to 600 s, which is a hand-made
  queue with no priority.
- Idle and keep-alive policy is spread across repos and pulls in different directions: an idle watcher
  that stops ComfyUI, MisoTTS's `MISO_KEEP_ALIVE_GPU`, agent-composer's per-request `keep_alive=15m`, lens's `ARGUS_IDLE_UNLOAD_S`.
- The only OOM handling is lens's backoff retry.

vramstoker is one broker that decides **whether** a GPU job may start now, **on which node**, and **what has to be
unloaded first**. It does not run the work. The work stays in ComfyUI, Ollama, a2f and in-process models; callers ask
vramstoker first and release when done.

## Nodes

| Node | GPU | VRAM | Role | Tenants |
|---|---|---|---|---|
| rtx3090 | RTX 3090 | 24 GB | Image generation | ComfyUI, lens, curator, a desktop display |
| rtx4060 | RTX 4060 | 8 GB | Ollama primary | Ollama, speech and embedding services |
| gtx1070 | GTX 1070 Ti (sm_61, no bf16) | 8 GB | Ollama overflow | Ollama |

Host clocks can be in different timezones. Vramstoker stores and compares all times in UTC, and every
schedule window names its timezone explicitly.

## Why not Taskiq

A task queue answers "which worker runs this task". Vramstoker answers "may this run now, where, and what must be evicted
first". ComfyUI and Ollama are not Taskiq workers, Taskiq's Redis brokers have no real priority, and its scheduler only
submits on a cron. The admission logic would be written by hand either way, so vramstoker keeps a small purpose-built
scheduler and uses `croniter` for windows. No Redis.

## Concepts

- **Node**: one GPU on one host. Described by VRAM, compute capability, bf16 support, and the services that run on it.
  Each has a reserved amount for things vramstoker does not manage (for example rtx3090's desktop display).
- **Resident**: a model held in VRAM by a service: a ComfyUI checkpoint, an Ollama model, the a2f engine, a lens
  captioner. Read and evicted through an **adapter**.
- **Tenant**: a service that uses a GPU. **Managed** tenants take leases; **observed** tenants do not, but vramstoker sees
  their VRAM through the node agent and evicts them through adapters.
- **Lease**: permission to use VRAM on a node for a while. Fields: tenant, kind, target, VRAM (MB), priority class,
  preemptible, TTL with heartbeat, optional `not_before` and `deadline`. A grant names the node and, for service
  targets, the `base_url` to call.

## Components

```
 callers (cortex BrokerCoordinator)            dashboard          Prometheus
        │  POST /leases, heartbeat, release          │ /events SSE       │ /metrics
        ▼                                            ▼                   ▼
 ┌──────────────────────────── vramstoker broker (:8120) ─────────────────────────┐
 │ registry (tenant manifests)   scheduler (classes, aging, affinity, backfill)    │
 │ ledger per node               policy (windows, keepalive, idle-kill)            │
 │ adapters: comfyui · ollama · llama-cpp · vllm · sglang · argus-http · external                  │
 │ history: SQLite (WAL) on a volume (planned)                                     │
 └──────────────┬──────────────────────────┬──────────────────────────┬────────────┘
                │ GET /snapshot            │                          │
        vramstoker-agent @ rtx3090      vramstoker-agent @ rtx4060        vramstoker-agent @ gtx1070
        NVML + cgroup → service    NVML + cgroup → service    NVML + cgroup → service
        container start/stop       container start/stop       container start/stop
```

### Broker

One instance, on one host. Holds the authoritative state in memory (appending lease and job events to SQLite is
planned). After a restart, a client whose heartbeat gets `404` re-attaches with `POST /leases` and `resume=<id>` (the
heartbeat carries only `peak_vram_mb`, not the lease's fields), so no external queue store is needed.
A resumed lease is granted without admission, because its work already holds the memory, but it counts in the node's
ledger like any other grant. If that puts the node over its total, `admission: enforce` admits nothing new there until
enough is released.

**Restart grace.** For one heartbeat interval after start-up vramstoker does not know which leases are still running, so it
admits only against NVML free memory (no ledger credit) until the interval has passed. Queued requests are lost on a
restart; the client re-POSTs with the same `request_id`.

**Fail-open is accepted.** When vramstoker is down or unreachable, callers run uncoordinated: the cortex client falls back to
its local coordinator, which for a remote target like ComfyUI gates nothing. darkroom then behaves as it did before
vramstoker. A client that cannot reach a live vramstoker runs outside the ledger; the NVML free-memory check is the only guard
against that. The fail-open guarantee does not hold for auth failures: writes are refused with 403 when the broker has
no caller token configured, and a caller with a wrong or missing token gets 401/403. Auth misconfiguration is
explicitly a hard failure and accepted that it stops GPU jobs (raising `BrokerError` in the caller rather than
falling open, ADR-0013).

### Node agent (`vramstoker-agent`)

Runs on every GPU host, in the same package behind an `[agent]` extra. It reads:

- NVML via `nvidia-ml-py`: total, free and per-process VRAM; GPU utilisation. NVML reports host PIDs, so the agent
  runs with `pid: host` (and `cgroup: host`, or cgroup paths read relative to its own namespace).
- PID to compose service through `/proc/<pid>/cgroup` and one Docker lookup per new container ID, cached. Never
  `docker top` on every container.
- Idle time per process: VRAM unchanged **and** utilisation near zero. VRAM alone would call a busy
  process with a steady footprint idle.
- Host RAM, and per-container anonymous memory from the container's cgroup `memory.stat` (host `/sys/fs/cgroup`
  mounted read-only), because ComfyUI's host-RAM growth can hang a host. This replaces a
  `docker exec … cat memory.stat`.
- Container actions the broker may ask for: `start`, `stop`, `restart`. Needed because an idle watcher may stop
  ComfyUI after an idle spell and nothing starts it again. Needs the Docker socket (spoken to directly over the Unix
  socket, no Docker SDK), so the agent is root-equivalent on its host:
  - actions apply only to containers on the agent's own allowlist (`VRAMSTOKER_AGENT_CONTAINERS`); a manifest POSTed to the
    broker can never widen it;
  - broker→agent calls carry a token separate from the callers' token;
  - publish the agent port on the monitoring network, or behind a loopback proxy. Not on the open LAN: reaching
    it is host access, and the agent is root-equivalent through the Docker socket;
  - Prometheus scrapes `/metrics` and `/health` only (the metric series). Those need no token. `/snapshot` is not a
    scrape target. Its container inventory and published ports stay behind the broker→agent token (the read token
    derived from `VRAMSTOKER_AGENT_TOKEN`, or that token). With no token set, they go only to a caller on the agent's own
    machine that asks over loopback (ADR-0027) — that loopback exemption holds only when nothing forwards remote
    requests to the agent port; an agent behind a loopback reverse proxy receives forwarded LAN calls from `127.0.0.1`
    and must always have `VRAMSTOKER_AGENT_TOKEN` set.

Units: every memory figure on the wire is MiB (NVML bytes / 2^20), named `*_mb` for continuity with existing code.

### Adapters

| Adapter | Reads | Evicts | Warms |
|---|---|---|---|
| comfyui | `/system_stats`, `/queue`, `/object_info` for loaded models | `POST /free {unload_models, free_memory}`; container `restart` when host RAM is high and the queue is empty (read again just before the restart; a job sent straight to ComfyUI after that read is still lost) | container `start`, then wait for `/system_stats` |
| ollama | `/api/ps` (`size_vram`, `expires_at`) | `POST /api/generate {model, keep_alive: 0}` | `POST /api/generate {model, keep_alive: <window>}` |
| llama-cpp | `/props`, `/models` (router), busy from `/metrics`, else `/slots` | router: `POST /models/unload`; one model: none, or container `stop` with `evict_by: stop` | first request; container `start` |
| vllm, sglang | `/v1/models`, busy from `/metrics` (vllm) or `/v1/loads` (sglang) | none by default (their release routes leave them unable to serve until woken): container `stop` with `evict_by: stop`, or `POST /sleep` (vllm) or `/release_memory_occupation` (sglang) with `evict_by: sleep` (ADR-0031) | container `start`; after a sleep, `POST /wake_up` or `/resume_memory_occupation`, which a lease granted there calls first |
| argus-http | `/health` (`vram_status`) | `POST /admin/unload` (lens has it; others add it) | first request, or `POST /admin/wake` |
| external | `health_path` up/down; VRAM and idle from the node agent | none, or container `stop` with `evict_by: stop` (opt-in per service, and for admission an enforced policy rule) | container `start`; admission's stops are started again once no lease is active on the node (#29) |

Adapters are configured by tenant manifests, not hard-coded per service. The argus-http adapter's
paths are per manifest, because the services that already have lifecycle endpoints spell them differently.
They converge on one contract: `/health` with `loaded`, `model_state`, `idle_s` (and
`busy`), plus `POST /admin/unload|evict|wake`, guarded by `ARGUS_ADMIN_TOKEN` when it is set. A service's own `idle_s`
takes precedence over the agent's process-level idle time.

**ComfyUI specifics.** `POST /free` unloads every model at once, and stock ComfyUI has no endpoint that lists what is
loaded, so for eviction ComfyUI is a single resident. The affinity bonus comes from the checkpoint and LoRAs of the last
job vramstoker granted on it (callers pass them on the lease), not from ComfyUI itself. Warming means `start` through the agent and waiting for `/system_stats`, which is
what fixes ComfyUI staying down after an idle stop.

**Direct ComfyUI traffic is not gated.** Some clients submit to ComfyUI without a lease, so the comfyui adapter treats a non-empty `/queue` that vramstoker did not grant as unannounced load: it counts ComfyUI's
measured VRAM in full and never evicts while the queue is busy.

## Admission and OOM avoidance

A lease's footprint has two parts, declared per kind in the manifest:

- `model_mb`: the weights the target service loads and **keeps loaded** after the lease ends (a ComfyUI checkpoint, an
  Ollama model). Once loaded it is a resident, measured by the agent.
- `working_mb`: activations, latents and KV cache, held only while the job runs.

Counting `lease VRAM + resident VRAM` would count the weights twice, because a lease's model already shows up as the
service's resident. So per node the ledger must satisfy:

```
Σ_services max(measured resident, Σ model_mb of its active leases)
  + Σ working_mb of active leases
  + unmanaged reserve + headroom                                     <=  total VRAM
```

A lease whose model is already resident needs only `working_mb` of new room, which is what makes the affinity bonus
pay off. `headroom` defaults to 512 MiB per node (CUDA context overhead is not in anyone's declared figures).

NVML free memory is checked as well, to catch tenants vramstoker does not know about. When a lease does not fit:

1. Build an eviction plan from residents that are idle, not pinned, not under an active lease, and lower priority than
   the request, least recently used first.
2. Evict through the adapters and wait for NVML to confirm the memory came back.
3. Admit, or keep the lease queued if the plan cannot free enough.

Unlike the current lease this is a reservation: two admitted leases can never add up to more than the card.

**Learned footprints.** While a lease is active the agent samples the target process's peak VRAM. On a shared server
(ComfyUI, Ollama) the agent sees the server, not the tenant, so a sample counts only when that lease was the sole
active lease on the service and the service had no unannounced queue. Vramstoker keeps a p95 per (tenant, kind) and uses it
whenever it is larger than the declared figure. That replaces hand-kept tables such as lens's
`gpu/capacity.py` and curator's `VRAM_MB`, and catches estimates that are wrong.

## Scheduling

Priority classes, highest first:

| Class | Examples | Preemptible |
|---|---|---|
| `realtime` | mask a2f during a broadcast | never |
| `interactive` | darkroom for a person (safelight, studio), curator `/faces`, SingGuard checks | no |
| `batch` | atlas bakes, proof runs, mint sample runs, lens batches | yes, cooperatively |
| `background` | forge training, bulk re-captioning | yes, cooperatively |

Within a class, the score is a wait bonus so nothing starves, plus an affinity bonus when the job's
checkpoint or LoRA is already loaded on the node. A lower job may **backfill** only if it fits beside the reservation
held for the head of the queue.

Waiting raises a lease one class per 300 s. With preemption by priority on, it raises none past `batch`, so a waiting
`batch` or `background` lease never ties or passes a fresh `interactive` one; a `background` lease aged to `batch`
still goes after a `batch` one.

**Preemption is cooperative.** A CUDA kernel cannot be stopped safely, so the heartbeat response carries
`yield_requested: true` and the client releases at its next safe point: between atlas tiles, proof seeds, lens batches. A client
that ignores it is not killed, but from the first `yield_requested` vramstoker stops extending the lease: it ends at
`yield_grace_s` (default 120 s) even if heartbeats keep arriving, and the memory is treated as free once NVML confirms
it.

Who is asked (ADR-0022): when a queued request neither fits nor has an eviction plan, the preemptible leases of a lower
class on one node, lowest class first, then the youngest grant, and only as many as free enough by their declared
footprints, counting what could be evicted once they are gone (shown as "yield + evict"). Where that would not free
enough, nobody is asked; `realtime` and non-preemptible leases never are. The ask is withdrawn when the waiting request
goes away or an eviction alone will make room for it; a grace already running carries over to another request that
takes over the ask at once. It acts only with `admission: enforce` and `preempt_by_priority: true`; otherwise vramstoker logs
whom it would ask.

**Liveness.**

- A retried `POST /leases` must not create a second lease. `LeaseRequest.request_id` carries a client-generated id,
  and the broker answers a repeated `(tenant, request_id)` with the lease it already made. It remembers this in memory,
  so not across a restart. A client that gives up and falls back to its local lease leaves any grant vramstoker made to be
  reclaimed for want of a first heartbeat (below).
- A queued request stays queued only while its client is polling it (`GET /leases/{id}?wait_s=`). One with no poll for
  about 2 × `wait_s` is dropped, not granted. `GET /leases/{id}` then returns that lease as `expired` while the broker
  still holds it, and `404` after it is forgotten. The client re-POSTs.
- A grant that receives no first heartbeat within 30 s is reclaimed (`expired`). A later heartbeat of that id is `404`.
  The client re-attaches with `POST /leases` and `resume=<id>` if the work is still running.
- A heartbeat proves the client is alive, not that it works. A grant with no GPU activity for `lease_stall_s` (30 min;
  its resident never busy or used in the last minute, no change in `progress`, `stage` or `peak_vram_mb`; for a
  target with no resident, GPU utilisation on the node) is marked stalled. While a queued lease waits on its node,
  its heartbeat replies set `yield_requested`. With `lease_stall_reclaim` it is ended `refused` ("reclaimed") once it
  has ignored that for `lease_stall_s / 2`, and a `resume` of it stays refused, so a keepalive loop that outlived its
  job cannot hold the reservation (2026-11-18: a 17 GB proof-eval lease beat for 1h38m with ComfyUI idle, blocking
  an atlas bake). `lease_stall_reclaim` is off by default (ADR-0006). The reclaim
  itself stops no process, but it ends the lease's protection: the waiting lease may then unload the job's model, or
  stop its container where `evict_by: stop` and an enforced rule allow it. Vramstoker cannot tell a long CPU or I/O phase from
  a stuck client, so before turning it on, have clients with such phases send a `progress` or `stage` that changes at
  least once every `lease_stall_s`, or release the lease for the phase.

**Placement.** A lease names a target, not a host:

- `comfyui`: the node(s) running ComfyUI (rtx3090). Of several, the one with fewer jobs goes first: its granted
  leases, or its own queue when that is longer, since a ComfyUI also runs prompts from clients that take no lease.
- `ollama:<model>`: rtx4060 first, spill to gtx1070 when rtx4060 cannot admit it and the model fits gtx1070. Where both fit, the Ollama serving
  fewer granted leases goes first (then the one with the model loaded), so concurrent jobs spread over the two; an
  Ollama whose `/api/tags` lacks the model is skipped unless none has it. A lease that fits nowhere waits on the node
  its running leases would free.
- `xtts`: rtx4060's XTTS sidecar first, then rtx3090's argus-echo XTTS (same studio speakers), which declares
  `serves: [xtts]` (#40). A service answers a target named after its id, its adapter, or anything in `serves`, so one
  target can have a service on several nodes, and the grant's `base_url` says which one to call.
- `in-process` with constraints: `min_vram_mb`, `bf16`, `min_cc`, or an explicit node for a process pinned to a host.

**Room that never comes back** (#40). Each poll, vramstoker sums what admission can never free on a node: pinned residents
(a pin that dropped out and is due to be restored included), processes it has no adapter for and no tenant owns,
externals it may not stop, and the context an unloaded, CPU-parked or failed service keeps. A service whose
need (the larger of `warm_mb` and the most it has been seen holding; a resident over its `warm_mb` logs `resident_over_warm_mb` once) exceeds what is left beside that is `crowded_out`: on
`/health` (`crowded_out`), the node's services (`need_mb`, `room_mb`), `vramstoker_service_crowded_out`, the dashboard, and a
`service_crowded_out` log naming the biggest holders. It is a report, not an action: the operator moves a pin, adds a
node for the target (`serves`), or lets `restart_residual_mb` return a residue.

## Policy: schedules, keepalive, idle-kill

One YAML policy file, owned by the operator, merged over the hints in tenant manifests:

```yaml
timezone: UTC                      # cron fields are read in this zone; times on the wire are UTC
nodes:
  rtx3090: { reserve_mb: 3500 }   # desktop display
windows:
  - name: nightly-audit
    cron: "0 1 * * *"              # opens at 01:00
    duration: 5h
    tenant: ai-code-auditor
    target: "ollama:*"
    class: batch                   # or background: what the window's jobs run at
  - name: forge-training
    cron: "0 0 * * 6"              # Saturday midnight
    duration: 30h
    tenant: argus-forge
    node: rtx3090
    class: background
residents:                         # first matching rule wins
  - match: { node: gtx1070, ollama: "qwen3:8b" }
    keepalive: { cron: "0 8 * * 1-5", duration: 10h }   # pinned in working hours: never evicted then
    idle_kill: 15m
  - match: { node: gtx1070, ollama: "*" }
    idle_kill: 5m                  # one model fills the card; keep it moving
  - match: { node: rtx3090, service: comfyui }
    idle_kill: 30m                 # replaces COMFYUI_IDLE_TIMEOUT_SECONDS
```

- **keepalive**: a resident is pinned during its window. For Ollama, vramstoker refreshes `keep_alive` before it expires.
- **idle_kill**: time since the resident was last used, after which vramstoker evicts it. That is its last lease, or, for
  residents no lease ever touches (observed tenants, direct ComfyUI traffic), the agent's idle time.
- **windows**: a time range for a scheduled, unattended operation, such as ai-code-auditor's overnight runs or a forge
  training session. A window names the tenant (and optionally target or node) it is for and the class its jobs run at:
  `batch` to get through before morning, `background` to use only what is spare. Outside its window the tenant's
  leases run at the class they ask for. A window does not stop other tenants running; it only sets the
  priority for this one, and never above the tenant's class ceiling (see "Tenant manifests"). Jobs can also carry `not_before`.

## Tenant manifests

Every repo that uses a GPU, inside the suite or not, commits `gpu-tenant.yaml`. The schema lives in argus-cortex
(`gpu-tenant-schema.json`, generated and drift-tested like the taxonomy and provenance schemas). A service POSTs its
manifest to vramstoker on startup; vramstoker also accepts manifests from its config directory for tenants that never call it.

**Self-registration** (2026-11-23). Adding or removing a GPU service needs only the broker URL and token on the
service. A registered manifest's residents become services without an `vramstoker.yaml` entry: the agents report every
container on their hosts (`inventory` in the snapshot, with compose labels and published ports; the broker reads that
with the broker→agent token, and it is not on an open `/snapshot`), and a resident lands on
the node whose agent has its container, at that node's host and the container's published port (`port` disambiguates).
The caller's host is never trusted, so a registration cannot point the broker, or a token, anywhere but a node. The
admin token for `admin_auth` routes comes with the registration (`X-Argus-Admin-Token`) and goes only to that tenant's
services. Vramstoker sends a registered service nothing, that token included, until an operator approves its address (port
included), container, paths and lease targets, and a change to any of them needs approving again (ADR-0025, ADR-0026).
Registrations saved by 0.5.0 or earlier are the exception: they are approved as first placed.
The caller token is shared and the container id (`X-Argus-Container-Id`) is the caller's word, so neither
proves who is registering. What holds instead: a token goes only where its own sender's registration pointed it. A
process that registered from a container gets its own token there or none, and a manifest that changes the tenant's
residents inherits no token from the one before (an earlier sender's still goes to that sender's own container, unless
that is on the host's network, where the manifest's port could be any process on the host). So a
caller using another tenant's name can disturb that tenant's services, but cannot have its token sent to a container of
the caller's choosing. What stays open until tenants have a credential each: a caller can replace another tenant's
kinds, take its services out of use until the tenant registers its own manifest again, or purge it, after which an
operator has to approve it again. Configured entries win. A
sign-off (`DELETE /tenants/{t}`, sent on every client shutdown) lapses the registration; its services stay while their containers exist, since vramstoker may have stopped them, and go when the
container is removed. Agents announce themselves the same way (`POST /nodes`, with the agent token), so a new GPU host
needs no broker config. An announcement cannot move a known node to another URL, lapsed or not (409): the node's
services and their admin tokens would follow it, and the shared agent token does not say it is the same agent. An
operator forgets it first (`DELETE /nodes/{name}`, operator token; ADR-0012, ADR-0020). Nor does that token vouch for a
new node, whose inventory is its own word: its services get no admin token until an operator approves it (ADR-0021).
Starting a registered container still needs that host's consent: its agent's allowlist, or the
`vramstoker.manage` label where the agent opted in to it (`VRAMSTOKER_AGENT_MANAGE_LABEL`).

```yaml
tenant: argus-darkroom
kinds:
  - kind: generate
    target: comfyui
    model_mb: 6500               # checkpoint, stays resident in ComfyUI
    working_mb: 2500             # latents and activations, only while running
    class: interactive           # default; callers may pass a lower class through
    preemptible: false
  - kind: expand
    target: "ollama:qwen3:8b"
    model_mb: 5200
    working_mb: 800              # KV cache
    class: interactive
residents: []                    # darkroom holds nothing itself; ComfyUI and Ollama do
```

SUITE.md gains a short GPU column summarising each repo's manifest, and argus-ci checks the file exists in repos that
use a GPU.

## API (v1)

The lease and manifest models are `argus_cortex.gpu_wire` (`LeaseRequest`, `LeaseStatus`, `Heartbeat`,
`HeartbeatReply`, `LeaseRelease` at `lease_version` 1.0; `TenantManifest` at `tenant_version` 1.0), with committed
schemas `gpu-lease-schema.json` and `gpu-tenant-schema.json`. Vramstoker imports them; it does not define its own. Writes go
through cortex's `WriteGuard` and need `Authorization: Bearer <ARGUS_GPU_BROKER_TOKEN>`; with that token unset on the
broker they are refused with 403 (ADR-0013).

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/leases` | `LeaseRequest` → `LeaseStatus` (`queued` with `position` and `reason`, `granted`, or `refused`). Vramstoker may hold the request up to `wait_s`. `resume=<id>` re-attaches running work after an vramstoker restart: granted at once, same id. |
| `GET` | `/leases/{id}?wait_s=N` | `LeaseStatus`, long-polled until the state changes or N elapses. `404` when unknown; the client re-POSTs. |
| `POST` | `/leases/{id}/heartbeat` | `Heartbeat` (`peak_vram_mb`) → `HeartbeatReply` (`state`, `yield_requested`, `ttl_s`, `reason`). `404` when unknown; the client re-attaches with `resume`. |
| `POST` | `/leases/{id}/release` | `LeaseRelease` (`outcome` ok / failed / oom / cancelled, `peak_vram_mb`, `detail`). `cancelled` on a queued lease drops it from the queue. |
| `POST` | `/tenants` | Register a `TenantManifest` (headers `X-Argus-Admin-Token`, `X-Argus-Container-Id`); its residents become services where an agent reports their containers. |
| `DELETE` | `/tenants/{tenant}` | Sign off: the registration lapses now. `?purge=true` drops it and its services at once. |
| `GET` | `/services`, `/registry` | Every service with its origin (`config` or `tenant`); registered tenants with where each resident landed or why not, and nodes with theirs. |
| `POST` | `/nodes` | An agent announces its node (agent token). `DELETE /nodes/{name}` forgets an announced one (operator token). |
| `GET`, `PUT`, `DELETE` | `/operator`, `/operator/nodes/{name}`, `/operator/services/{id}` | Services and nodes an operator adds (operator token, not the caller's; ADR-0015). Kept in the state directory; the config file wins. |
| `POST` | `/operator/nodes/{name}/approve` | Let an announced node's services have their tenants' admin tokens (operator token; ADR-0021). Body: the `agent_url` being approved. |
| `POST` | `/operator/probe` | Whether the broker reaches a URL (name, TCP, HTTP), with what to try for the step that fails (operator token). |
| `GET` | `/directory`, `/directory/{peer}`, `/directory/sd` | Service directory (#48): containers labelled `argus.peer` with URL and health; peer lookup (caller token); Prometheus http_sd. |
| `GET` | `/nodes`, `/residents`, `/queue`, `/stats` | State for the dashboard and for operators. |
| `POST` | `/services/{id}/warm` | Manual: start the service's container through its agent if the service is down, wait for its health check, then call its `warm_path`. A stopped service has no resident, so this targets the service. |
| `POST` | `/residents/{id}/evict` | Manual eviction from the dashboard (step 4). |
| `GET`, `POST` | `/bench` | Benchmark one pulled Ollama model (ADR-0032): the broker runs a lease client against its own routes, so the run queues and yields like any caller. `GET` lists what can be benchmarked, the run in progress and the last reports. |
| `GET` | `/events` | SSE stream of every state change, for the dashboard. |
| `GET` | `/metrics` | Prometheus (gauges plus queue, wait and eviction counters). |
| `GET` | `/health` | Liveness and the reachability of each agent. |

How the client reacts to errors constrains the status codes: a 5xx, a transport error or a `404` on `POST /leases`
makes it fall back to its local lease; any other 4xx raises in the caller. So "busy" is always `queued`, never a 4xx.
Auth misconfiguration is explicitly a hard failure: a caller with a wrong or missing token gets 401, and writes while
the broker has no token configured are refused with 403 (ADR-0013). These raise `BrokerError` in the caller rather
than falling open, stopping GPU jobs so security misconfigurations are noticed and not silently bypassed.
`LeaseRequest.priority` and `.preemptible` are `None` unless the caller set them; vramstoker fills them from the manifest's
kind, else `interactive` and not preemptible. For a tenant with a manifest, the kind's class (`interactive` for a kind
it does not declare) is a ceiling: a higher class asked for is clamped down to it, so only a kind that declares
`realtime` gets it, and a preemptible kind stays preemptible whatever the caller sends. A tenant with no manifest is
held to `unregistered_priority_ceiling` (default `interactive`) the same way, so a caller that holds only the shared
token cannot claim `realtime`: the class a caller sends is a request vramstoker clamps, never a grant. An open policy window
sets the class instead, but never above either ceiling: a window matches on the tenant name the caller sends, so one
that raised a class would hand it to any caller using that name (ADR-0030). A window may name any class, and a class
above the ceiling gives the ceiling.

## Client: argus-cortex

The client lives in cortex so every service gets it through the existing `GpuCoordinator` protocol:

- `BrokerCoordinator` in `argus_cortex.gpu`, behind `[remote]`, selected by `ARGUS_GPU_COORDINATOR=broker` and
  `ARGUS_GPU_BROKER_URL`.
- `lease()` gains optional `priority=`, `target=`, `kind=` and `preemptible=`; existing calls keep working. It yields
  a handle with `should_yield()`, `node` and `base_url`, and runs the heartbeat in the background. An async `alease()`
  serves the FastAPI services.
- The lease and manifest wire models live in cortex (pydantic only), so client and broker share one definition.
- **Fails open**: if vramstoker is unreachable (transport errors, 5xx, or 404), the coordinator logs a warning and falls back
  to `LeaseCoordinator` (or `NullCoordinator`), and a target lease falls back to the caller's configured URL. The
  fail-open guarantee does not hold for auth failures: auth misconfiguration (401/403) is a hard failure and stops GPU
  jobs.

## Who takes which lease

| Caller | Lease |
|---|---|
| argus-darkroom | One per generation on `comfyui`; one per prompt expansion on `ollama:<model>`. The class comes from the caller (`X-Argus-Priority`): mint sample runs are `batch`, safelight and studio users `interactive`. Darkroom queues behind vramstoker instead of returning 409, so mint's and mask's retry loops go. |
| argus-atlas | `batch` on `comfyui`, per tile so it can yield. |
| argus-mask | A pinned `realtime` resident for a2f while a broadcast is live; `interactive` for MisoTTS voice generation. |
| argus-mint | Bio writer on `ollama:<model>` (`batch` for sample runs). Renders go through darkroom. |
| argus-lens, argus-curator | No code change: `ARGUS_GPU_COORDINATOR=broker`. |
| argus-proof | `batch` on `comfyui` or in-process with constraints. |
| argus-forge | Exclusive whole-card `background` lease on rtx3090, inside a window. |
| agent-composer | `ollama:<model>` per call; its sidecars are argus-http residents. |
| ai-code-auditor | `batch` on `ollama:<model>`, in a window. |
| ComfyUI's direct clients, Immich | Observed, no lease. |

## Taking over existing lifecycle code

Vramstoker must not fight the mechanisms it replaces (idle watchers, per-request `keep_alive`, sidecar timers), so each is
handed over explicitly: evict the resident correctly by hand once, then in one change disable its own timer and set
`enforce: true` on the matching rule. Until then the rule only reports what it would do.

## Dashboard

Served by the broker, fed by `/events` (history waits on `/stats`):

- per node: VRAM bar split into leases, residents, reserve and free; host RAM; agent reachability
- queue per class with wait times and position, and the lease each job is waiting on
- residents with idle time, keepalive window, and evict buttons; services with a warm button
- history: waits, evictions, OOM refusals, learned vs declared footprints per tenant
- benchmark: run the fixed text workload on a pulled Ollama model and read the report (speed, VRAM, power)

Prometheus `/metrics` remains for Grafana.

## Rollout

1. **cortex**: lease and manifest wire models, `gpu-tenant-schema.json`, `BrokerCoordinator`, the additive `lease()`
   arguments. Minor release.
2. **vramstoker, observe-only**: agents on every host, adapters read-only, the dashboard. No evictions, no leases
   enforced. This shows real footprints and idle times before vramstoker acts on them.
3. **vramstoker, leases**: admission, the ledger, placement, priority classes. lens and curator switch by environment
   variable; darkroom adopts the client and queues instead of returning 409.
4. **vramstoker, residency**: idle-kill and keepalive, one tenant at a time, retiring each old mechanism as it goes.
5. atlas, mask, mint, proof and the outside repos adopt leases; cooperative yield; learned footprints; schedule
   windows; forge.

## Decisions

Settled 2026-11-15:

- One broker; fail-open when it is down is acceptable (see Broker), but auth misconfiguration is a hard failure (ADR-0013).
- ComfyUI work submitted without a lease is not gated; the comfyui adapter treats it as unannounced load.
- Auth: a shared bearer token for callers, and a separate one for broker→agent calls. Revisit if the agent or broker
  needs per-caller identity, for example to attribute metrics.
- Footprints are declared as `model_mb` plus `working_mb` (see Admission). cortex's wire models carry the total, `vram_mb`, and an optional `model_mb` beside it; `working_mb` is the difference. A request that sends `vram_mb` without `model_mb` is counted whole as working memory: it gets no credit for a model a service already has loaded. A request that sends no figures takes both `vram_mb` and `model_mb` from its tenant's kind. Either way, an in-process lease is counted less the VRAM its tenant's own process already holds on the node (#36).
- argus-cortex owns rollout step 1 (wire models, schema, `BrokerCoordinator`); vramstoker starts at step 2.
