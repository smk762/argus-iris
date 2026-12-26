# vramstoker

[![CI](https://github.com/smk762/vramstoker/actions/workflows/ci.yml/badge.svg?branch=dev)](https://github.com/smk762/vramstoker/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/vramstoker)](https://pypi.org/project/vramstoker/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](https://github.com/smk762/vramstoker/blob/dev/LICENSE)
[![dragonhound.dev](https://img.shields.io/badge/dragonhound.dev-vramstoker-1d5f74)](https://dragonhound.dev/packages/vramstoker/)
[![Docs](https://img.shields.io/badge/docs-docs.dragonhound.dev-2a4a7a)](https://docs.dragonhound.dev/packages/vramstoker/)
[![Live demo](https://img.shields.io/badge/live_demo-vramstoker.dragonhound.dev-8f6210)](https://vramstoker.dragonhound.dev/)

**A VRAM-aware GPU lease broker for NVIDIA homelabs and small fleets.** ComfyUI, Ollama, llama.cpp, vLLM, SGLang,
speech, and training jobs share one or more NVIDIA GPUs, each assuming it owns the card, until one hits an
out-of-memory (OOM) crash. **vramstoker** decides whether a job may start now, on which GPU or host, and which idle
model must be unloaded first—verified against real NVML telemetry. It never proxies traffic or runs the work.

Formerly **argus-iris**: [upgrading from it](https://github.com/smk762/vramstoker/blob/dev/docs/upgrading-from-argus-iris.md)
changes nothing until you choose to.

**[Try the guided demo](https://vramstoker.dragonhound.dev)**: the published broker and its real dashboard, replayed on simulated
cards ([how it was recorded](https://github.com/smk762/argus-iris-demo#how-it-was-recorded)).

[![The demo: a guided tour beside the dashboard, with a batch job running, a training job queued and an interactive job granted ahead of it](https://raw.githubusercontent.com/smk762/vramstoker/dev/docs/demo.png)](https://vramstoker.dragonhound.dev)

## Who this is for

You have one to a few NVIDIA cards and more GPU services than they can hold at once: ComfyUI, Ollama, a speech model,
an occasional training run. vramstoker shows what each one holds, unloads what has sat idle, and can make a job wait,
or go to another card, instead of crashing into an out-of-memory error.

It runs **standalone**: one machine, one GPU, no other software needed. It is also the GPU broker of the
[Argus suite](https://dragonhound.dev/#suite), whose services take leases through the
[argus-cortex](https://github.com/smk762/argus-cortex) client, but you don't need the suite to use it.

```
 callers (argus-cortex client)          dashboard          Prometheus
       │ leases, heartbeats                │ SSE               │
       ▼                                   ▼                   ▼
 ┌───────────────────────── broker (:8120) ─────────────────────────┐
 │  queue and admission · VRAM ledger · residency policy · registry │
 │  adapters: ComfyUI · Ollama · llama.cpp · vLLM · SGLang · others │
 └────────┬──────────────────────┬──────────────────────┬───────────┘
   agent @ rtx3090        agent @ rtx4060        agent @ gtx1070
   NVML, cgroups, allow-listed container start/stop/restart
```

## What it does

- **Reserves VRAM.** With `admission: enforce`, a lease that does not fit is queued, sent to another node that has
  room, or given room by evicting the least recently used idle models. Priority classes age, so nothing starves (with preemption on, only up to `batch`).
- **Checks the GPU, not the service.** An eviction counts only when NVML shows the memory came back. What a service
  keeps anyway (a CUDA context, an allocator cache) is measured and reported.
- **Survives clients that don't clean up.** Leases expire without heartbeats. A job that heartbeats but does no GPU
  work is flagged as stalled and asked to yield.
- **Takes the GPU back politely.** With `preempt_by_priority: true` (and `admission: enforce`), a higher class that
  cannot fit asks preemptible background and batch leases to yield at their next safe point. Off by default.
- **Fails open.** If the broker is down, the client falls back to its local lease and work continues.
- **Is adopted gradually.** Admission starts in `observe`, and each residency rule only reports until it says
  `enforce: true`.
- **Measures your setup.** The dashboard's Benchmark tab (or `vramstoker bench`) times a fixed text workload on an
  Ollama model you have pulled: tokens per second, time to first token, VRAM and power. It takes a lease, so it waits
  its turn, and it downloads nothing.
- **Finds services itself.** Services register with a URL and a token; the node agents' container inventory says where
  they run. A caller can never name a host for the broker to contact.

## Quickstart: one machine, one GPU

Five minutes, nothing to clone or build. You need an NVIDIA GPU and Docker with the
[NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
(check: `docker run --rm --gpus all ubuntu nvidia-smi`).

On a Mac, a Raspberry Pi or another machine without an NVIDIA GPU, run the broker alone:
[docs/install.md](docs/install.md#macos-and-raspberry-pi-broker-only). That page also lists what each platform needs.

Linux, with [the install script](docs/install.md#the-install-script), which also checks your setup:

```bash
curl -fsSL https://raw.githubusercontent.com/smk762/vramstoker/main/deploy/standalone/install.sh | sh
```

Or by hand:

```bash
mkdir vramstoker && cd vramstoker
for f in compose.yaml vramstoker.yaml policy.yaml; do
  curl -fsSLO https://raw.githubusercontent.com/smk762/vramstoker/main/deploy/standalone/$f
done
docker compose up -d
```

Windows, in PowerShell with Docker Desktop (turn on host networking first: Settings → Resources → Network). Windows is
not tested yet, see [Platforms](#platforms):

```powershell
mkdir vramstoker; cd vramstoker
foreach ($f in "compose.yaml", "vramstoker.yaml", "policy.yaml") {
  Invoke-WebRequest "https://raw.githubusercontent.com/smk762/vramstoker/main/deploy/standalone/$f" -OutFile $f
}
docker compose up -d
```

The files come from `main`, the latest release, so they match the image they pull.

Open **http://localhost:8120/ui/**. Within a few seconds you should see:

- **gpu0** with your card's name, its VRAM split into what each service holds, and what is still free.
- **Residents**: what is loaded on the card. ComfyUI and Ollama models appear by name, and any other GPU process in a
  Docker container by its container name.
- **Services**: ComfyUI and Ollama, up or down. Ollama is expected on `localhost:11434` and ComfyUI on
  `localhost:8188`. Edit [vramstoker.yaml](https://github.com/smk762/vramstoker/blob/main/deploy/standalone/vramstoker.yaml) to change or remove them, then `docker compose restart broker`.
- A policy note on each resident, such as *idle-kill in 27m (report-only)*. Nothing is unloaded until you add
  `enforce: true` to a rule in [policy.yaml](https://github.com/smk762/vramstoker/blob/main/deploy/standalone/policy.yaml).
- Buttons that change something ask for a token, which the broker made on its first start:
  `docker compose exec broker vramstoker token` for warm, evict and leases, and
  `docker compose exec broker vramstoker token --operator` for the **Manage** tab, where you add services and GPU hosts.

The standalone compose file listens on 127.0.0.1 only. Host networking on Docker Desktop, which that file needs,
does not publish these ports on the LAN. `docker compose logs -f` shows what the broker and agent are doing, and
`docker compose down` stops both. The tokens live in the `vramstoker-state` volume with the registrations, so
`docker compose down -v` deletes them, and the next start makes new ones. This loopback claim is that compose file
only, not the multi-host setup below.

**Without Docker** (Python 3.12+, Linux or macOS shell), with [uv](https://docs.astral.sh/uv/) and the same two YAML files, in two terminals:

```bash
VRAMSTOKER_AGENT_NODE=gpu0 uvx --from 'vramstoker[agent,cli]' vramstoker agent                    # samples the GPU, :9110
VRAMSTOKER_STATE_DIR="$PWD/state" VRAMSTOKER_GENERATE_CALLER_TOKEN=1 \
  uvx --from 'vramstoker[server,cli]' vramstoker serve -c vramstoker.yaml --policy policy.yaml    # broker + dashboard, :8120
```

`VRAMSTOKER_GENERATE_CALLER_TOKEN=1` makes the broker create its tokens; without them every route that changes something
answers 403. Print one with `VRAMSTOKER_STATE_DIR="$PWD/state" uvx --from 'vramstoker[server,cli]' vramstoker token -c vramstoker.yaml`
(add `--operator` for the Manage tab's).

`pip install 'vramstoker[server,agent,cli]'` works too. A plain `pip install vramstoker` includes the `vramstoker` command; `serve` needs the server extra and `agent` the agent extra.

## Platforms

| | Broker and dashboard | GPU agent |
|---|---|---|
| **Linux** + NVIDIA | yes | yes: tested on Ubuntu with Docker 29, and natively |
| **Windows** + NVIDIA | yes (Docker Desktop or native) | not tested yet: Docker Desktop with WSL 2 should report VRAM totals, but WSL's NVML hides per-process usage, so attribution comes from the ComfyUI and Ollama APIs only. [Tell us how it goes.](https://github.com/smk762/vramstoker/issues/new/choose) |
| **macOS** | yes (Docker or native) | no NVIDIA GPU, so no agent; a Mac can run the broker for agents on other machines |
| **Raspberry Pi** (64-bit) | yes (Docker or native) | no NVIDIA GPU, so no agent: the broker watches agents on other machines |
| **Home Assistant OS** | yes, on any machine Home Assistant reaches; [use vramstoker from Home Assistant](https://github.com/smk762/vramstoker/blob/dev/docs/home-assistant.md) | no: Home Assistant OS ships no NVIDIA driver, so the agent runs on the GPU machine |
| AMD, Intel or Apple GPUs | | not supported: the agent reads NVML (NVIDIA's management library) |

The image is `linux/amd64` and, from 0.4.0, `linux/arm64`. On Docker Desktop, turn on host networking (Settings → Resources → Network) for the standalone compose file.

[docs/install.md](docs/install.md) has each platform's prerequisites and how to check the install worked.

## More GPUs and more hosts

One broker watches every GPU, and each GPU is a node. A machine with two cards still runs one agent: list two nodes
in `vramstoker.yaml` with the same `agent_url` and `gpu: 0` and `gpu: 1` (the NVML index, as `nvidia-smi -L` numbers them).
For another host, the
repository's [compose.yaml](https://github.com/smk762/vramstoker/blob/dev/compose.yaml) runs the broker and that host's agent with addresses on your LAN.
The multi-host agent listens on the LAN and holds the Docker socket:

```bash
git clone https://github.com/smk762/vramstoker && cd vramstoker
cp deploy/.env.example deploy/.env               # set VRAMSTOKER_AGENT_NODE and HOST_IP (this host's LAN IP)
cp deploy/vramstoker.example.yaml deploy/vramstoker.yaml     # your nodes and services: every setting, explained
docker compose up -d                             # broker and agent on this host; `docker compose up -d vramstoker-agent` elsewhere
```

Leases, tenant registration and the dashboard's warm and evict buttons need tokens. This broker reads them from a
broker-only file, `/etc/vramstoker/secrets/broker.env` (root, group 8120, mode 640), never from its container environment;
[docs/operating.md "Tokens"](https://github.com/smk762/vramstoker/blob/dev/docs/operating.md#tokens) has the commands, and the agent's own token file. (The standalone compose file
has the broker generate its own instead.) Without that file the broker still starts and the dashboard and reads
work, but those routes answer 403 (ADR-0013). Read [SECURITY.md](https://github.com/smk762/vramstoker/blob/dev/SECURITY.md) before you expose either port: the
agent holds the Docker socket.

## How vramstoker compares

| Approach | What it does | Where vramstoker differs |
|---|---|---|
| **Services running raw** | Each app (Ollama, ComfyUI, vLLM) assumes it owns the card | vramstoker tracks real NVML VRAM across all services, evicts idle models before admitting new work, and prevents CUDA OOM crashes |
| **HTTP model proxies** (e.g. `llama-swap`) | Sits in front of LLM endpoints and swaps models on incoming requests | vramstoker never proxies inference traffic; it coordinates heterogeneous workloads—ComfyUI, Ollama, llama.cpp, vLLM, SGLang, speech, and training—across one or more hosts |
| **Kubernetes GPU Operator / Slurm** | Datacenter cluster schedulers with container/job orchestration | vramstoker runs in five minutes with Docker Compose or `uvx`, works on mixed consumer NVIDIA cards, and understands per-model idle eviction inside running services |
| **NVIDIA MPS / MIG** | Hardware partitioning (MIG, datacenter GPUs only) or compute sharing (MPS) | Works on consumer GeForce/RTX cards without MIG, and enforces VRAM admission so processes don't oversubscribe memory and crash |

## FAQ

### Can Ollama and ComfyUI share one NVIDIA GPU without out-of-memory errors?

Yes. With `admission: enforce` and residency rules enabled in `policy.yaml`, vramstoker checks real NVML free VRAM before granting a lease, unloads idle Ollama or ComfyUI models to make room, and queues or reroutes work when the card is full.

### Does vramstoker proxy inference traffic or run my models?

No. vramstoker is strictly a control-plane lease broker and VRAM ledger. Clients continue talking directly to Ollama, ComfyUI, llama.cpp, vLLM, or SGLang with zero proxy overhead.

### Does it work with mixed NVIDIA GPUs across multiple machines?

Yes. One broker can coordinate mixed cards (for example an RTX 3090, an RTX 4060, and a GTX 1070) on one host or across a LAN. Each GPU host runs a lightweight `vramstoker agent`, and the broker itself can run on a Raspberry Pi, Mac, or any Linux host.

### What happens if the vramstoker broker goes down?

It fails open. Clients using the lease contract fall back to their local lease so jobs keep running instead of blocking on the broker.

### Can I monitor GPU VRAM and unload models from Home Assistant?

Yes. vramstoker exposes GPU and resident sensors, supports warming or evicting models from Home Assistant automations, and can be embedded in the Home Assistant sidebar. See [docs/home-assistant.md](https://github.com/smk762/vramstoker/blob/dev/docs/home-assistant.md).

### Are AMD, Intel, or Apple Silicon GPUs supported?

Not currently. The GPU agent relies on NVIDIA's NVML library to verify per-card and per-process VRAM usage. macOS and ARM64 hosts can still run the broker and dashboard for remote NVIDIA agents.

## Read more

- [DESIGN.md](https://github.com/smk762/vramstoker/blob/dev/DESIGN.md): the problem, admission, scheduling and eviction, and what is built or still planned.
- [docs/home-assistant.md](https://github.com/smk762/vramstoker/blob/dev/docs/home-assistant.md): GPU sensors, warm and unload from automations, and the dashboard in Home Assistant's sidebar.
- [docs/operating.md](https://github.com/smk762/vramstoker/blob/dev/docs/operating.md): deployment, adding services and GPU hosts, leases, the service directory.
- [docs/upgrading-from-argus-iris.md](https://github.com/smk762/vramstoker/blob/dev/docs/upgrading-from-argus-iris.md): what was renamed, what still works under the old names, and how to move an install over.
- [docs/read-surface.md](https://github.com/smk762/vramstoker/blob/dev/docs/read-surface.md): the routes, fields and events your own client may rely on, and how they are versioned.
- [.octopus/](https://github.com/smk762/vramstoker/blob/dev/.octopus/README.md): optional, deploying a fleet with Octopus Deploy, staging first, with runbooks. The same scripts [run by hand](https://github.com/smk762/vramstoker/blob/dev/docs/operating.md#deploying-a-fleet-by-hand). The write-up: [Moving a GPU broker from hand-run compose to Octopus Deploy](https://dragonhound.dev/updates/2026-11-28-iris-octopus-deploy/).
- [SECURITY.md](https://github.com/smk762/vramstoker/blob/dev/SECURITY.md): what each port can do, and how it is guarded.

## Develop

```bash
make install   # venv + editable install with the "dev" extras
make test
make lint
```

The version comes from git tags (`hatch-vcs`). CI and release use the shared
[argus-ci](https://github.com/smk762/argus-ci) workflows; a `v*` tag publishes to PyPI and GHCR.

Bug reports, questions and ideas are welcome in [issues](https://github.com/smk762/vramstoker/issues). Pull requests
target the `dev` branch.

vramstoker is part of the [Argus suite](https://dragonhound.dev/#suite). The client and wire models live in
[argus-cortex](https://github.com/smk762/argus-cortex).
