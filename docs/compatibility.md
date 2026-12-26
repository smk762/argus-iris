# Compatibility

What vramstoker runs on, which workloads it understands, and how to use it from something other than the argus-cortex
client. The [README](../README.md#platforms) has the short version.

## Platforms

The **broker** (`vramstoker serve`) is plain Python. It runs anywhere Python 3.12 or Docker runs, and needs no GPU.
The image `ghcr.io/smk762/vramstoker` is built for `linux/amd64` and, from 0.4.0, `linux/arm64`,
so a Raspberry Pi (64-bit OS) or an Apple Silicon Mac can run the broker in Docker without emulation.

The **agent** (`vramstoker agent`) reads the GPU through NVML, NVIDIA's management library, which ships with the
driver. It also reads `/proc` and `/sys/fs/cgroup` to tell which container a GPU process belongs to.

| Host | Agent |
|---|---|
| Linux with an NVIDIA driver | Supported and tested, in Docker (with the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)) and natively. |
| Windows with an NVIDIA driver | Not tested. Under Docker Desktop's WSL 2 backend NVML reports each card's memory, but WSL does not report per-process GPU memory, so a resident is only seen through its adapter (ComfyUI's and Ollama's own APIs). Reports are welcome. |
| macOS | No NVIDIA GPU, so no agent. Run the broker for agents on other machines. |
| Raspberry Pi, other arm64 boards | No NVIDIA GPU, so no agent. Run the broker for agents on other machines. |
| Home Assistant OS | No NVIDIA driver, so no agent. Home Assistant reads a broker over HTTP: see [vramstoker in Home Assistant](home-assistant.md). |
| AMD (ROCm), Intel, Apple GPUs | Not supported: there is no NVML. |

When the agent cannot load NVML it keeps running. `/health` then shows `status: degraded` and an `nvml_error` such as
`NVMLError_LibraryNotFound: NVML Shared Library Not Found`, and the broker shows the node without a card. See
[Troubleshooting](operating.md#troubleshooting).

## Several GPUs on one host

Each GPU is one node. The agent samples every GPU on its host, and the broker picks a node's card by its `gpu`, the
NVML index (`nvidia-smi -L` numbers them the same way). Two cards on one machine need one agent and two nodes:

```yaml
nodes:
  gpu0: { agent_url: "http://127.0.0.1:9110", gpu: 0 }
  gpu1: { agent_url: "http://127.0.0.1:9110", gpu: 1 }
```

A service sits on one node: give each card's Ollama or ComfyUI instance its own entry under `services`.

`VRAMSTOKER_AGENT_GPU` matters only for an agent that announces itself to the broker (`VRAMSTOKER_BROKER_URL`). An announcement
names one node and one GPU, so a two-card host that announces itself runs two agents, with different
`VRAMSTOKER_AGENT_NODE`, `VRAMSTOKER_AGENT_GPU` and `VRAMSTOKER_AGENT_PORT` values.

## Docker, Podman and processes outside containers

The agent uses the Docker socket for two things. It reads container names, so that a GPU process is shown as the
container it belongs to. It also starts and stops containers, but only those on its `VRAMSTOKER_AGENT_CONTAINERS`
allowlist, and only with an agent token ([The agent's token](operating.md#the-agents-token)). The socket itself is host-root-equivalent: anyone who can use it
can create a privileged container or mount the host filesystem. The allowlist limits only the requests this agent
makes. The allowlist is not a security boundary. Treat the agent as root on that machine. A proxy that allows only
listing, starting and stopping containers, or rootless Podman, is the tighter boundary. Without the socket the
agent still samples the GPU. `/health` then shows a `docker_error`, and GPU processes appear by PID.

- **A service outside Docker** (an Ollama installed natively, a systemd unit) is fully readable through its adapter:
  Ollama's loaded models and ComfyUI's state come from their own APIs, and `container` is simply left out. vramstoker can
  still evict through the API, but cannot start or stop the service. Any other GPU process with no container shows up
  as a `process` resident named `pid-<pid>`.
- **Podman** is not tested. The agent recognises Podman's cgroup paths (`libpod-<id>.scope`), and Podman serves a
  Docker-compatible API: point `VRAMSTOKER_AGENT_DOCKER_SOCKET` at it. A rootful socket (`/run/podman/podman.sock`) is
  host-root-equivalent, the same as Docker's. Rootless Podman is the narrower choice.

## llama.cpp's server

`adapter: llama-cpp` reads [`llama-server`](https://github.com/ggml-org/llama.cpp/tree/master/tools/server):

```yaml
services:
  - { id: llama-cpp, node: gpu0, adapter: llama-cpp, base_url: "http://127.0.0.1:8080", container: llama-cpp }
```

With `--api-key`, set `token_env` to the name of a variable holding the key. Set `container`: the VRAM figure is what
the agent sees that container hold, so without it the server is listed up or down and its memory shows as a
`pid-<pid>` process. The whole server is one resident; `detail.models` names what it has loaded and `detail.sleeping`
what `--sleep-idle-seconds` has put to sleep.

| | Router mode (started without a model) | One model (`-m`, `-hf`) |
|---|---|---|
| Loaded models | `GET /models` | `GET /props` |
| Evict | `POST /models/unload` for every loaded and sleeping model, confirmed by NVML | no unload route: only `evict_by: stop` |

A single-model server therefore needs `evict_by: stop` to be freed, with everything that setting requires (below).
Without it vramstoker reports the server and never evicts it. In router mode, `evict_by` is ignored.

**Start it with `--metrics`.** vramstoker reads whether it is busy from `/metrics`, which does not count as use of the
server. Without it vramstoker falls back to `/slots`, and llama.cpp restarts its `--sleep-idle-seconds` timer on every such
read: **a server polled that way never goes to sleep**. With neither (`--no-slots` and no `--metrics`) vramstoker cannot tell,
treats the server as busy and never evicts it. A server that does not answer (hung, a wrong key) counts as busy too.
A sleeping model is not asked either way.

vramstoker does not load models: the router loads one on the next request for it. So a pinned llama.cpp resident is never
evicted, but is not restored if something else unloads it.

This was tried against llama.cpp b13499 on CPU. Unloading has not yet been measured on a GPU.

## vLLM and SGLang

`adapter: vllm` reads [vLLM's server](https://docs.vllm.ai/)
and `adapter: sglang` reads [SGLang's](https://docs.sglang.ai/):

```yaml
services:
  - { id: vllm, node: gpu0, adapter: vllm, base_url: "http://127.0.0.1:8000", container: vllm, evict_by: stop }
  - { id: sglang, node: gpu0, adapter: sglang, base_url: "http://127.0.0.1:30000", container: sglang, evict_by: stop }
```

`base_url` is the server's root, without `/v1`. With `--api-key`, set `token_env` to the name of a variable holding
the key. Set `container`, as for any service: without it the memory shows as a `pid-<pid>` process. Each server is one
resident, and `detail.models` names what it serves, LoRA adapters included. A lease may name one
(`vllm:Qwen/Qwen3-8B`): it is placed only on a server that serves that model, unless none does.

| | vLLM | SGLang |
|---|---|---|
| Model | `GET /v1/models` | `GET /v1/models` |
| Busy: requests running and waiting | `GET /metrics` | `GET /v1/loads` (no launch flag needed) |
| Evict | `evict_by: stop`, or `evict_by: sleep` (`POST /sleep`) | `evict_by: stop`, or `evict_by: sleep` (`POST /release_memory_occupation`) |
| Wake (after a sleep) | `POST /wake_up` | `POST /resume_memory_occupation` |

A server that does not answer, or whose counts cannot be read, counts as busy and is never evicted. That includes a
vLLM started with `--disable-log-stats`, which publishes no counts, and an SGLang release without `/v1/loads`.

Without `evict_by`, vramstoker reports the server and never evicts it. There are two ways to let it:

- **`evict_by: stop`**: the agent stops the container, with what that requires, below.
- **`evict_by: sleep`**: vramstoker asks the server to move its weights to host RAM, and the server keeps running.

### Sleep and wake (`evict_by: sleep`)

```yaml
services:
  - { id: vllm, node: gpu0, adapter: vllm, base_url: "http://127.0.0.1:8000", container: vllm, evict_by: sleep }
```

**A sleeping server answers nothing until it is woken.** vramstoker wakes it when it grants a lease on it, before the
caller is told, and when you press **Warm**. A client that calls the server without a lease (Open WebUI, a script)
wakes nothing: both servers hold its request, unanswered, until something else wakes them, and vramstoker does not see a
held request as work. Use `sleep` for a server whose clients take
leases, and `stop` or nothing for one they call directly.

What vramstoker does:

- **Evict** (the dashboard, idle-kill, or admission in `enforce`) puts an idle server to sleep, and counts it done
  when NVML shows the memory back. A busy server is refused, never interrupted.
- **A lease** placed on it wakes it first. The reply waits up to 60 s for that; a wake that fails or takes longer is
  logged and the lease is granted anyway. A client that polls a queued lease itself must send the caller token on
  `GET /leases/{id}` too: without it the poll only reads. A report-only broker (`VRAMSTOKER_REPORT_ONLY`) wakes nothing.
- A server admission put to sleep for another lease's room is woken again once no lease is active on its node and
  the node has room. One put to sleep by idle-kill or by hand stays asleep until a lease or a warm.
- Asleep, the resident shows as `cpu` with the model under `detail.sleeping`, and keeps what the server still holds
  on the card (its CUDA context). There is no further unload: `unload_after` does nothing to it.

What each server needs
([`examples/llm-servers.compose.yaml`](examples/llm-servers.compose.yaml) starts both this way):

| | vLLM | SGLang |
|---|---|---|
| Start it with | `--enable-sleep-mode`, and `VLLM_SERVER_DEV_MODE=1` in its environment | `--enable-memory-saver --enable-weights-cpu-backup --admin-api-key <key>` |
| Token | none: `--api-key` does not cover these routes | `token_env` names a variable holding the admin key |
| Host RAM | enough to hold the weights | enough to hold the weights |

- **vLLM.** `VLLM_SERVER_DEV_MODE=1` also turns on vLLM's other development routes, and none of them is behind
  `--api-key`: keep the server's port off any network you do not trust. vramstoker sleeps at level 1 with `mode=wait`, so
  requests in flight finish first. Without the flags the evict fails and says which are missing.
- **SGLang.** Without `--enable-weights-cpu-backup` a release throws the weights away and a resume brings back
  memory with nothing in it. vramstoker reads `/server_info` before every release and refuses unless the server reports
  both flags. SGLang refuses a release while requests run or wait, and holds requests that arrive while released.
  With both `--api-key` and `--admin-api-key` set to different values vramstoker cannot serve both from one `token_env`:
  set only the admin key, or the same value for both.
- **SGLang does not say whether it is released.** vramstoker knows what it did itself. After a broker restart it resumes
  the server before the first lease it grants there, which does nothing to a server that is not released, and until
  then a released SGLang shows as loaded with little memory.

If something else puts a vLLM to sleep with its weights off the GPU, vramstoker shows the resident as `cpu` whatever
`evict_by` says. Without `evict_by: sleep` vramstoker does not wake it, so a lease on it is still granted and its requests
wait until you do.

**Tried on real servers** on 2026-12-22: vLLM 0.35.0 and SGLang 1.0.1, each serving Qwen3-0.6B on an RTX 3090, with
vramstoker evicting, leasing and warming through its own routes. The next day both were run again from their
official images with the example compose file, with the same results.

| Seen | vLLM 0.35.0 | SGLang 1.0.1 |
|---|---|---|
| Evict, confirmed by NVML | 4736 MB to 836 MB, in about 1 s | 6432 MB to 1740 MB, in about 1 s |
| A lease on the sleeping server | woke it; granted in 0.13 s | resumed it; granted in 0.37 s |
| A request sent while asleep | held, then answered after the wake | held, then answered after the resume |
| Evict while a request runs | waits for it (`mode=wait`), then sleeps | refused with HTTP 400; vramstoker reports busy |
| Answers after a wake | as before | the same text as before the release |

What stays on the card while asleep (836 MB and 1740 MB here) is the server's CUDA context and buffers, and only
stopping it returns that. Larger models, LoRA adapters, several engines or GPUs per server, and vLLM's sleep level 2
were not tried. The unit tests still use replies written from both projects' sources.

## Workloads without their own adapter

vramstoker has seven adapters: `comfyui`, `ollama`, `llama-cpp`, `vllm`, `sglang`, `argus-http` (services that implement the Argus resident
contract) and `external` (anything else with an HTTP health check). LM Studio, text-generation-webui,
a training job and the like use `external`:

```yaml
services:
  - { id: lmstudio, node: gpu0, adapter: external, base_url: "http://127.0.0.1:1234", health_path: /v1/models,
      container: lmstudio }
  - { id: webui, node: gpu0, adapter: external, base_url: "http://127.0.0.1:7860", health_path: / }
```

What vramstoker knows about an `external` service:

- whether it is up: `health_path` answers 2xx
- how much VRAM it holds: through `container`, or as an unclaimed `pid-<pid>` process without one
- how long it has been idle: from the agent, as no change in its memory and no GPU utilisation
- what it cannot know: which model is loaded, or whether a request is in flight. So it can only be freed by stopping
  it, as below.

To let admission free its memory, add `evict_by: stop`: the agent then stops the container when a lease needs the
room, and starts it again once no lease is active there. That needs the container on the agent's
`VRAMSTOKER_AGENT_CONTAINERS`, the agent token, and a policy rule matching the resident with `enforce: true`. Use it only
for a service whose clients can wait for it, or fall back to something else, while it is down.

## Reading the broker from your own client

[read-surface.md](read-surface.md) lists the routes, fields and `/events` kinds a client outside vramstoker may rely on, and
how they are versioned.

## Taking a lease without the argus-cortex client

The [argus-cortex](https://github.com/smk762/argus-cortex) client (`BrokerCoordinator`) handles leases for Python
services: retries, heartbeats, and falling back when the broker is down. Anything else can use the HTTP API directly.
Every lease route needs `ARGUS_GPU_BROKER_TOKEN` as a bearer token, and answers 403 while the broker has none set
([Tokens](operating.md#tokens)).

```bash
H='Authorization: Bearer '"$ARGUS_GPU_BROKER_TOKEN"
# Ask for 4000 MB on any node. "target" defaults to "in-process": the caller's own process will use the memory.
REPLY=$(curl -s -X POST localhost:8120/leases -H "$H" -H 'content-type: application/json' \
  -d '{"tenant": "my-script", "vram_mb": 4000, "priority": "batch", "ttl_s": 60}')
echo "$REPLY"
# {"lease_id": "b232f9cc...", "state": "granted", "node": "gpu0", "device": 0, "vram_mb": 4000, ...}
LEASE=$(printf '%s' "$REPLY" | python3 -c 'import json, sys; print(json.load(sys.stdin)["lease_id"])')

# While working, heartbeat more often than ttl_s, or the lease expires
curl -s -X POST localhost:8120/leases/$LEASE/heartbeat -H "$H" -H 'content-type: application/json' -d '{"progress": 0.5}'

# When done
curl -s -X POST localhost:8120/leases/$LEASE/release -H "$H"
```

- **When it doesn't fit:** with `admission: enforce`, a lease that does not fit comes back `queued`, with a
  `position`. Poll `GET /leases/{id}` until it says `granted`, and heartbeat meanwhile. "Busy" is never an HTTP error.
- **Where to run:** `device` is the NVML index on the granted `node`. Pass it to `CUDA_VISIBLE_DEVICES` and set
  `CUDA_DEVICE_ORDER=PCI_BUS_ID` in the same environment. CUDA's default order is not NVML's PCI order, so without
  that the process can land on a different card than the lease.
- **Asking for a service:** to ask for room in a service rather than in your own process, set `target` to the
  service's id, or to `ollama:<model>` for an Ollama model. The grant's `base_url` then says which service to call.
- **The full schema:** the request and reply models are `LeaseRequest`, `LeaseStatus` and `Heartbeat` in argus-cortex's
  `gpu_wire`, and the broker serves them at `/docs`.
