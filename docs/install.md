# Installing vramstoker

vramstoker has two parts. The **broker** serves the dashboard and needs no GPU. An **agent** runs on each machine with an
NVIDIA GPU. One machine can run both.

**What has been tested:** the broker and agent on Ubuntu, in Docker and natively. Everything else below follows from
what each part needs and is marked **untested**. If you try one,
[tell us how it went](https://github.com/smk762/vramstoker/issues/new/choose).

| Your machine | Runs | Status |
|---|---|---|
| [Ubuntu, Debian](#ubuntu-and-debian) | broker and agent | Ubuntu tested; Debian untested |
| [Fedora](#fedora) | broker and agent | untested |
| [Arch](#arch) | broker and agent | untested |
| [Windows](#windows) | broker and agent | untested |
| [macOS, Raspberry Pi](#macos-and-raspberry-pi-broker-only) | broker only | untested on the hardware |

## The install script

On Linux, one command installs vramstoker and says what is missing if it cannot:

```bash
curl -fsSL https://raw.githubusercontent.com/smk762/vramstoker/main/deploy/standalone/install.sh | sh
```

It checks Docker, and that containers can see your GPU; starts the broker, dashboard and agent in `~/vramstoker`; and lists
only the Ollama and ComfyUI it finds running. It asks one question: whether other machines may reach the broker (`--lan`
or `--local` answers it beforehand). With no NVIDIA GPU it installs the broker alone. It installs no drivers, and
running it again updates vramstoker and keeps your `vramstoker.yaml`, `policy.yaml` and `.env` (a changed `compose.yaml` is saved as
`compose.yaml.bak`). That updates this machine only: on another GPU machine, `docker rm -f vramstoker-agent` and run its
command again. [Read it](../deploy/standalone/install.sh) first if you like.

### A release you have looked at

The command above runs what is on `main` now and installs the `latest` image. To choose both, take the script and the
files it downloads from one [release](https://github.com/smk762/vramstoker/releases) (0.8.0 or later) and run its
image:

```bash
V=X.Y.Z                                # the release you chose
base=https://raw.githubusercontent.com/smk762/vramstoker/v$V/deploy/standalone
curl -fsSLO "$base/install.sh"
less install.sh                        # read it before you run it
VRAMSTOKER_BASE_URL=$base VRAMSTOKER_TAG=$V sh install.sh
```

The tag is kept in `.env`, so updating means doing this again with a newer `V`. A git tag can be moved; a commit
cannot, so for files that stay exactly as you read them put the release's full commit SHA in `base` instead of `v$V`.

If you said yes, it ends with:

- a command to run on each other GPU machine, which installs its agent and joins it to this broker (it holds the agent
  token, so treat it like a password);
- the two steps for [Home Assistant](home-assistant.md): add the integration, which finds the broker by itself, and
  add the dashboard as a **Webpage**.

The sections below do the same by hand.

## One machine with a GPU

Once your platform's [prerequisites](#prerequisites-by-platform) are in place:

```bash
mkdir vramstoker && cd vramstoker
for f in compose.yaml vramstoker.yaml policy.yaml; do
  curl -fsSLO https://raw.githubusercontent.com/smk762/vramstoker/main/deploy/standalone/$f
done
docker compose up -d
```

Open <http://localhost:8120/ui/>.

### Check it worked

1. `docker compose ps` shows `broker` and `agent` as `Up`.
2. The **GPUs** tab shows `gpu0` with your card's name and its VRAM within a few seconds.
3. **Services** lists ComfyUI and Ollama. They show **down** unless they answer on `localhost:8188` and
   `localhost:11434`. Edit `vramstoker.yaml` to point at yours or remove them, then `docker compose restart broker`.

Nothing is unloaded or stopped until you turn it on: admission only watches, and the policy only reports.

If the card is missing, `docker compose logs agent` says why; see [Troubleshooting](operating.md#troubleshooting).

### Check it from a terminal

```bash
curl -s localhost:8120/health    # "mode":"observe-only", "caller_token":true, "operator_token":true, "agents":{"gpu0":true}
curl -s localhost:9110/health    # the agent: "nvml_error":null, "docker_error":null
curl -s localhost:8120/nodes     # your card, with "reachable":true and its total_mb and free_mb
curl -s localhost:8120/residents # what holds VRAM now
```

### Take a test lease

A job asks for a lease before it starts, keeps it alive while it works, and releases it. Every lease route needs the
caller token:

```bash
H="Authorization: Bearer $(docker compose exec -T broker vramstoker token)"
curl -s -o /dev/null -w '%{http_code}\n' -H "$H" localhost:8120/auth/caller    # 204: the token is right

curl -s -H "$H" -H 'Content-Type: application/json' localhost:8120/leases \
  -d '{"tenant": "my-script", "vram_mb": 4000, "priority": "batch", "ttl_s": 60}'
# {..."lease_id":"<id>","state":"granted","node":"gpu0",...}

LEASE=<id>
curl -s -H "$H" -H 'Content-Type: application/json' localhost:8120/leases/$LEASE/heartbeat -d '{"progress": 0.5}'
curl -s -X POST -H "$H" localhost:8120/leases/$LEASE/release    # ..."state":"released"...
```

An unused lease expires by itself. While admission only watches, every lease is granted.
[Taking a lease without the argus-cortex client](compatibility.md#taking-a-lease-without-the-argus-cortex-client) says
what each field does.

## Change the setup

**Your services.** Each line under `services` in `vramstoker.yaml` is one service: an `id`, the `node` it runs on, an
`adapter` (`comfyui`, `ollama`, another one from [compatibility.md](compatibility.md), or `external` for anything else
with a health check), its `base_url`, and the Docker
`container` name if it has one.

```yaml
services:
  - { id: ollama, node: gpu0, adapter: ollama, base_url: "http://127.0.0.1:11434" }
  - { id: llm, node: gpu0, adapter: external, base_url: "http://127.0.0.1:1234", health_path: /v1/models, container: lmstudio }
```

**Unload idle models.** `policy.yaml` already has idle-kill rules that only report. Add `enforce: true` to the one you
want vramstoker to act on:

```yaml
residents:
  - match: { node: gpu0, ollama: "*" }
    idle_kill: 15m
    enforce: true                          # now vramstoker unloads an Ollama model idle for 15 minutes
```

Check both files, then restart the broker:

```bash
docker compose exec broker vramstoker check -c /etc/vramstoker/vramstoker.yaml --policy /etc/vramstoker/policy.yaml
docker compose restart broker
```

`admission: observe` in `vramstoker.yaml` is a separate switch. Set it to `enforce` once the dashboard's "would it fit"
answers look right, and leases that do not fit will wait.

## Upgrade

In the same directory, fetch `compose.yaml` again, since a release can change more than the image, then pull and
restart. Your `vramstoker.yaml`, `policy.yaml`, `.env` and tokens stay as they are. Read the release's notes in the
[CHANGELOG](../CHANGELOG.md) first. If you edited `compose.yaml`, make your changes again in the new one.

For a pinned install ([a release you have looked at](#a-release-you-have-looked-at)), fetch `compose.yaml` from the
same release tag as the new `VRAMSTOKER_TAG` in `.env` so the file matches the image you reviewed:

```bash
TAG=v0.8.0  # match VRAMSTOKER_TAG in .env (without the leading v)
curl -fsSLO "https://raw.githubusercontent.com/smk762/vramstoker/$TAG/deploy/standalone/compose.yaml"
docker compose pull && docker compose up -d
```

If you track `main` and `latest` instead, fetch from `main`:

```bash
curl -fsSLO https://raw.githubusercontent.com/smk762/vramstoker/main/deploy/standalone/compose.yaml
docker compose pull && docker compose up -d
```

## Settings

The standalone `compose.yaml` reads these from a `.env` file beside it. Run `docker compose up -d` after a change.

| Variable | Default | What it sets |
|---|---|---|
| `VRAMSTOKER_TAG` | `latest` | The image version, for example `0.5.0`. |
| `VRAMSTOKER_BIND` | `127.0.0.1` | The address the broker listens on. `0.0.0.0` opens it to your network. |
| `VRAMSTOKER_PORT` | `8120` | The broker's port. |
| `VRAMSTOKER_AGENT_PORT` | `9110` | The agent's port. Change `agent_url` in `vramstoker.yaml` to match. |
| `VRAMSTOKER_ZEROCONF` | off | `1` advertises the broker on your network; needs `VRAMSTOKER_BIND=0.0.0.0`. |

The others are not read from `.env`. These are the common ones; [.env.example](../.env.example) lists every variable
the broker and agent read. Set them where you run vramstoker without Docker, or under a service's `environment:`
in your own copy of `compose.yaml`.

| Variable | For | What it sets |
|---|---|---|
| `VRAMSTOKER_STATE_DIR` | broker | Where registrations and generated tokens are kept. Compose sets it to a volume. |
| `VRAMSTOKER_GENERATE_CALLER_TOKEN` | broker | `1` creates the tokens at first start. Compose sets it. |
| `VRAMSTOKER_REPORT_ONLY` | broker | `1` never acts: no enforcement, and manual warm and unload are refused. |
| `VRAMSTOKER_AGENT_NODE` | agent | The node name, matching `vramstoker.yaml`. Compose sets `gpu0`. |
| `VRAMSTOKER_AGENT_POLL_S` | agent | Seconds between GPU samples (5). |
| `VRAMSTOKER_AGENT_CONTAINERS` | agent | Containers vramstoker may start and stop, comma separated. Also needs an agent token. |
| `ARGUS_GPU_BROKER_TOKEN` | broker | Your own caller token in place of the generated one. Under Docker use a token file, not `environment:`. |
| `VRAMSTOKER_OPERATOR_TOKEN` | broker | Your own operator token. Same rule. |

Keep tokens out of `compose.yaml` and `.env`: a container's environment is readable with `docker inspect`. See
[Tokens](operating.md#tokens).

## Prerequisites by platform

Every GPU machine needs an NVIDIA driver, Docker with the Compose plugin, and the
[NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html).
This command shows all three work, and should print your card:

```bash
docker run --rm --gpus all ubuntu nvidia-smi
```

### Ubuntu and Debian

Install the driver from your distribution, Docker Engine from
[Docker's instructions](https://docs.docker.com/engine/install/), and the Container Toolkit from NVIDIA's apt
repository. Then register the runtime and restart Docker:

```bash
sudo nvidia-ctk runtime configure --runtime=docker
sudo systemctl restart docker
```

### Fedora

*Untested.* Install the driver from [RPM Fusion](https://rpmfusion.org/Howto/NVIDIA), then Docker Engine and the
Container Toolkit, and register the runtime as for Ubuntu.

- Fedora ships Podman, which vramstoker has not been tested with: see
  [Docker, Podman and processes outside containers](compatibility.md#docker-podman-and-processes-outside-containers).
- SELinux may block the containers from reading `vramstoker.yaml` and `policy.yaml`, or the agent from reaching the Docker
  socket. `sudo ausearch -m avc -ts recent` shows what was refused.

### Arch

*Untested.* Install `nvidia` (or `nvidia-open`), `docker`, `docker-compose` and `nvidia-container-toolkit` with
pacman, then register the runtime as for Ubuntu.

### Windows

*Untested.* Use Docker Desktop with the WSL 2 backend and a current NVIDIA driver on Windows. Turn on
**Settings → Resources → Network → Enable host networking**. In PowerShell:

```powershell
mkdir vramstoker; cd vramstoker
foreach ($f in "compose.yaml", "vramstoker.yaml", "policy.yaml") {
  Invoke-WebRequest "https://raw.githubusercontent.com/smk762/vramstoker/main/deploy/standalone/$f" -OutFile $f
}
docker compose up -d
```

WSL does not report per-process GPU memory, so expect to see VRAM used by ComfyUI and Ollama models only. Whether the
containers reach an Ollama or ComfyUI installed natively on Windows at `localhost` is also unchecked.

## macOS and Raspberry Pi: broker only

These have no NVIDIA GPU, so they run the broker and dashboard for GPU machines elsewhere on your network. Do not run
a bare `docker compose up -d`: it would also start the agent, which needs a GPU.

1. Download the three files as [above](#one-machine-with-a-gpu). On Docker Desktop, turn on host networking.
2. Replace the contents of `vramstoker.yaml` with an empty setup. GPU machines add themselves later:

   ```yaml
   nodes: {}
   services: []
   admission: observe
   ```

3. Let other machines reach the broker, and start it alone:

   ```bash
   echo "VRAMSTOKER_BIND=0.0.0.0" >> .env
   docker compose up -d broker
   ```

   Anyone on your network can then read the dashboard. These broker reads need no token: `GET /health`, `GET /nodes`,
   `GET /residents`, `GET /services`, `GET /leases`, `GET /queue`, `GET /events`, `GET /directory`, `GET /directory/sd`,
   `GET /metrics` and the dashboard's files. `GET /directory` lists labelled containers and peer addresses, and
   `GET /directory/sd` does too. Configuration (`GET /config`, `GET /policy`, `GET /registry`, `GET /tenants`) needs the
   caller token, or the operator token. Container listings need a token too: Docker's `GET /containers/json` is the
   agent's socket, not this port, and that inventory leaves `GET /snapshot` only with the broker→agent token. This
   bind does not publish the local agent. Changing anything still needs a token, sent over plain HTTP: do this only
   on a network you trust, or put a TLS proxy in front.

4. Open the dashboard's **Connect** tab, press **Add a GPU host**, and run the command it gives you on the GPU
   machine. It asks for the operator token: `docker compose exec broker vramstoker token --operator`. That token,
   and the agent token in the command, cross your network over plain HTTP like every other token here: on a network
   you do not trust, put a TLS proxy in front of the broker first. The proxy does not cover the agent token the
   broker later sends to the GPU machine's port 9110: that needs a VPN between the machines.
   [Pairing a GPU machine](operating.md#pairing-a-gpu-machine) covers ports and errors.

## Without Docker

See the [README](../README.md#quickstart-one-machine-one-gpu): `uvx` or `pip`, on Python 3.12 or later. Start the
broker with `VRAMSTOKER_GENERATE_CALLER_TOKEN=1` and `VRAMSTOKER_STATE_DIR` set, or the lease routes and buttons stay closed.
