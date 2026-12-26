# Operating vramstoker

What runs where, and on which GPUs and workloads: [compatibility.md](compatibility.md). Something wrong: [Troubleshooting](#troubleshooting).

## Run

One machine with one GPU needs none of this: [deploy/standalone/](../deploy/standalone/compose.yaml) runs the broker
and an agent from the published image (the README's quickstart).

For the compose files, copy [deploy/.env.example](../deploy/.env.example) to `deploy/.env` and fill in the host's
section. Without Docker, the variables the broker and agent read are in [.env.example](../.env.example).

```bash
docker compose up -d              # broker + this host's agent
docker compose up -d vramstoker-agent   # agent only (other GPU hosts)
docker compose build              # ghcr.io/smk762/vramstoker:${VRAMSTOKER_TAG} from this checkout (set VRAMSTOKER_TAG=local)
```

[compose.yaml](../compose.yaml) includes [deploy/broker.compose.yaml](../deploy/broker.compose.yaml) and
[deploy/agent.compose.yaml](../deploy/agent.compose.yaml) with `deploy/.env`; each also runs on its own with `-f`.

On each GPU host (see [deploy/agent.compose.yaml](../deploy/agent.compose.yaml)):

```bash
VRAMSTOKER_AGENT_NODE=rtx3090 VRAMSTOKER_AGENT_TOKEN=... VRAMSTOKER_AGENT_CONTAINERS=comfyui vramstoker agent   # :9110
```

It listens on localhost unless `VRAMSTOKER_AGENT_HOST` is set (the broker: `VRAMSTOKER_HOST`; compose: `HOST_IP`).
The agent needs `pid: host`, `cgroup: host`, NVML, the Docker socket and `/sys/fs/cgroup` read-only. Container actions are disabled
unless the agent has a token, and apply only to containers in `VRAMSTOKER_AGENT_CONTAINERS`. The token is `VRAMSTOKER_AGENT_TOKEN`, or
better, in a file that `VRAMSTOKER_AGENT_TOKEN_FILE` names; the compose file reads only the file ([The agent's token](#the-agents-token)).

The broker, on one host (see [deploy/vramstoker.example.yaml](../deploy/vramstoker.example.yaml)):

```bash
vramstoker serve --config vramstoker.yaml   # :8120 — /nodes, /residents, /leases, /tenants, /events, /metrics, /health
```

Check a config and policy without starting anything (the deployment pipeline runs this in the release's image):

```bash
vramstoker check -c vramstoker.yaml --policy policy.yaml --previous-config live/vramstoker.yaml --previous-policy live/policy.yaml
```

It prints the admission mode, the nodes and the enforced rules as JSON, and exits 1 when a new file does not load.
Given the files deployed now, `approval` lists what needs a person to look at it: any difference between the old and
the new config or policy as the broker reads them (a comment or a default spelled out is not one), naming a changed
admission mode and each enforced rule that is new or changed. A deployed file this release no longer reads cannot be
compared, so that needs approval too.

`VRAMSTOKER_REPORT_ONLY=1` makes a broker report and never act: every policy rule is unenforced and admission is `observe`,
whatever the files say, the manual warm and evict routes answer 403, and `/health` shows `report_only: true`. A staging broker beside production needs it, because
enforced rules act through the services' own APIs (Ollama `keep_alive`, argus-http evict and warm), not through the
agent token. A value that is not a yes or a no stops the broker from starting. [deploy/broker.staging.compose.yaml](../deploy/broker.staging.compose.yaml) runs one on `:8121`.

`VRAMSTOKER_INGRESS=1` is for a broker served through a proxy that authenticates the user and adds the bearer tokens
itself, which is what the Home Assistant add-on does (ADR-0017). A browser write whose origin is the host it was sent
to then passes the write guard under any host name, and the dashboard asks for no token. It grants nothing: every
write route still needs its token, so the proxy must add it. Leave it unset everywhere else. It is safe only while the
proxy is the one way to reach the broker's port: unless `VRAMSTOKER_ALLOWED_HOSTS` is set, the broker then answers any `Host`
name, so a web page that rebinds its own DNS name to a directly reachable port can read vramstoker (ADR-0023), and its writes
pass the guard and are stopped only by the token. Bind the broker to loopback or an interface only the proxy reaches,
or list the names you use in `VRAMSTOKER_ALLOWED_HOSTS`. A token typed into the dashboard is kept in the tab's session
storage, which any script on the dashboard's origin can read. The dashboard works under
a path prefix either way; point the proxy at `/ui/`, with the trailing slash.

`VRAMSTOKER_PAIRING_URL` is the address other machines use for this broker, which the Connect tab puts in its command in
place of the browser's guess. Set it to `none` while there is no such address (the port is not published), and the tab
says so instead of showing a command. The Home Assistant add-on sets it. `/health` repeats that address with any
userinfo removed, because the route needs no token.

`VRAMSTOKER_ZEROCONF=1` advertises the broker on the LAN over zeroconf (mDNS), as `_vramstoker._tcp` at its port, so a
client such as the Home Assistant integration can offer it without a typed URL (ADR-0018). It is off by default, and
does nothing while the broker listens on a loopback address. The TXT records are the package `version`, the
`read_surface_version` and the instance `name`: never a token. The name is the host name unless `VRAMSTOKER_ZEROCONF_NAME`
is set. Listening on `0.0.0.0`, the broker advertises the one address its default route uses, not every Docker
bridge; listen on a specific address to advertise that one instead. In a container it needs the host's network
(`network_mode: host`, as the standalone compose file has): on a bridge network the multicast never leaves Docker.
It needs the `zeroconf` package, which the image has and `pip install 'vramstoker[zeroconf]'` adds. Without it, or
when advertising fails, the broker logs `zeroconf_not_advertised` with the reason and runs as before.

### Upgrading from 0.2.x

0.3.0 moved the image from root to uid 8120 (group `argus`). Upgrading a broker from 0.2.x, in this order:

1. **Make the config readable by group 8120.** The broker must be able to read `vramstoker.yaml` and `policy.yaml`:
   `chgrp 8120` them and keep mode 640. If you deploy with the scripts in `scripts/deploy/`, use 0.5.0 or later,
   which does this itself; earlier render steps wrote `root:root` and failed with
   `Permission denied: '/cfg/vramstoker.yaml.next'`.
2. **Stop the old broker, then chown its state volume, then start the new one.** Changing the volume while 0.2.x still
   runs does not hold: it rewrites `registrations.json` as root, mode 600, at its next registration. The new broker
   then logs `registrations_unreadable`, starts with no registrations, and moves the unreadable file aside to
   `registrations.json.unreadable-<timestamp>` (logging `registrations_backed_up` with the path) before its first save.
   The tenants come back as they re-register, within `registration_ttl_s`, while nodes and services added in **Manage**
   and node approvals can be recovered from the backup ([Troubleshooting](#troubleshooting)). Run the two commands below
   on the broker host, then start the new broker straight after.

   ```bash
   docker stop vramstoker    # the broker's container (`container_name` in deploy/broker.compose.yaml)
   docker run --rm -v vramstoker_vramstoker-state:/s busybox chown -R 8120:8120 /s
   ```

### Deploying a fleet by hand

This is the default way to deploy a fleet ([ADR-0034](adr/0034-deploy-by-hand-and-keep-octopus-optional.md)): it needs no deploy tool. The scripts in [scripts/deploy/](../scripts/deploy/) read plain environment variables,
so they run the same from a shell as from Octopus. On the broker host, from a checkout of the release you deploy:

```bash
export VRAMSTOKER_ENV=production VRAMSTOKER_TAG=0.7.0 HOST_IP=<the LAN address services bind to>
# Writes {vramstoker,policy}.yaml.next in the deploy directory (VRAMSTOKER_DEPLOY_ROOT) and checks them with the release's own image.
VRAMSTOKER_CONFIG_BODY="$(cat vramstoker.yaml)" VRAMSTOKER_POLICY_BODY="$(cat policy.yaml)" sudo -E scripts/deploy/render-config.sh
# Swaps the files in and restarts the broker only when something changed.
sudo -E scripts/deploy/deploy-broker.sh
```

`render-config.sh` prints the diff against the deployed files and an `approval` list: read it before you run
`deploy-broker.sh`. Tokens can be exported with the rest: `deploy-broker.sh` defaults `VRAMSTOKER_SECRETS_DIR` to
`$VRAMSTOKER_DEPLOY_ROOT/secrets`, writes the tokens it is given to `$VRAMSTOKER_SECRETS_DIR/broker.env`
([Tokens](#tokens)), and exports `VRAMSTOKER_SECRETS_DIR` for compose (which mounts it at `/etc/vramstoker/secrets`
inside the container) without passing any token in the container environment. Tokens it is not
given stay in that file as they are: to remove one, delete its line and restart the broker. On each GPU host:

```bash
export VRAMSTOKER_TAG=0.7.0 VRAMSTOKER_AGENT_NODE=<node name in vramstoker.yaml> HOST_IP=<LAN address> VRAMSTOKER_BROKER_URL=http://<broker>:8120
export VRAMSTOKER_AGENT_TOKEN=<agent token>   # first deploy, and to change it; see The agent's token
sudo -E scripts/deploy/deploy-agent.sh
```

It writes the token to [its file](#the-agents-token), replaces the running agent and waits until it reports that version. `VRAMSTOKER_ENV=staging` runs the report-only
broker on `:8121` instead; with `VRAMSTOKER_AGENT_TOKEN` exported, the script gives it the read-only token it needs.

### Octopus Deploy (optional)

[.octopus/](../.octopus/README.md) deploys the broker and the agents through Octopus Deploy: a report-only staging
broker first, then production, with the image pinned per release and runbooks for evict, warm, restart and health.
The [write-up](https://dragonhound.dev/updates/2026-11-28-iris-octopus-deploy/) covers what it replaced, what was tested and what it cost.

### Adding a service or a GPU host

A service needs two settings: `ARGUS_GPU_BROKER_URL=http://<broker>:8120` and `ARGUS_GPU_BROKER_TOKEN`. With
argus-cortex 0.20 or later and a plain `http://` broker that is not loopback, it needs a third,
`ARGUS_PLAIN_HTTP_KEY_HOSTS=<broker>:8120` (in the suite file, comma-separated), or vramstoker served over https: otherwise
the client never sends its token, never registers, and runs every lease on its local fallback, with only a warning in
its own log to say so. The dashboard's Connect tab adds the line when it is needed. With argus-cortex 0.15 the client takes the broker coordinator from the URL alone, finds `gpu-tenant.yaml`, registers it at
startup (`POST /tenants`) and renews it every five minutes. Older clients register with their first lease and also need
`ARGUS_GPU_COORDINATOR=broker`. Each manifest resident becomes a service once some node's agent reports its container
(by name, else compose service): the node is that agent's, and `base_url` is that agent's host plus the container's
published port (the resident's `port` picks one when it publishes several). The caller's own host is never used. A
resident with `admin_auth` is called with the admin token the client sent (`X-Argus-Admin-Token`, from its
`ARGUS_ADMIN_TOKEN`), and only that: an operator's `token_env` never goes to a registered host. When a tenant registers
a manifest with different residents, tokens sent with the earlier one go only to the containers that sent them (and not
to one on the host's network), until each registers again. `vramstoker.yaml` entries win:
a resident whose container a configured service already reads is left to it. `GET /services` lists every service with
its origin, and `GET /registry` shows each tenant's residents and where they landed or why not (the dashboard's
Services view).

Removal needs nothing either. A client signs off on shutdown (`DELETE /tenants/{tenant}`), which only lapses the
registration: its services stay while their containers exist, because vramstoker may be the one that stopped them, and go
once an agent reports the container removed. `?purge=true` (the dashboard's Forget) drops it at once. Registrations,
with their tokens, persist in `$VRAMSTOKER_STATE_DIR/registrations.json` (mode 0600; the compose file mounts a volume).

For vramstoker to start or restart a registered container, the host's agent must allow it: on `VRAMSTOKER_AGENT_CONTAINERS`, or,
where the agent sets `VRAMSTOKER_AGENT_MANAGE_LABEL=1`, labelled `vramstoker.manage: "true"` in the service's own compose file.
Neither the broker nor a manifest can widen that.

A new GPU host runs `vramstoker-agent` with `VRAMSTOKER_AGENT_NODE`, `VRAMSTOKER_BROKER_URL` and the [agent token](#the-agents-token). It announces itself
every minute (`POST /nodes`, authenticated with the agent token) and becomes a node at the address it called from
(`VRAMSTOKER_AGENT_URL` overrides that). Configured nodes win on name; `DELETE /nodes/{name}` forgets an announced one. An announced node keeps its address,
lapsed or not: if a host's address changes (a re-IP, a new DHCP lease, often without `VRAMSTOKER_AGENT_URL`), its
announcements get a 409 and the node stays lapsed until it is forgotten (ADR-0012). `/registry` shows the last refused
announcement on the node (`refused`: its URL, when, how many since), until the node is forgotten; the dashboard shows it on the node's row under **Services** > **Nodes**
and marks the tab. Forgetting needs the operator token
(`VRAMSTOKER_OPERATOR_TOKEN`, ADR-0020); without one, stop the broker and remove the node from `registrations.json`.

**Approve a new node before its services need an admin token** ([ADR-0021](adr/0021-an-operator-approves-an-announced-node-before-it-gets-admin-tokens.md)). An
announced node is polled and takes leases at once, but vramstoker withholds tenants' admin tokens from it, so warm and evict
fail on services with `admin_auth`. Check its address under **Services** on the dashboard and press **Approve**, or:

```bash
curl -X POST -H "Authorization: Bearer $VRAMSTOKER_OPERATOR_TOKEN" -H "Content-Type: application/json" \
  -d '{"agent_url": "http://192.0.2.12:9110"}' http://rtx3090:8120/operator/nodes/gtx1070/approve
```

A forgotten node needs approving again if it comes back. Nodes in `vramstoker.yaml` or added from Manage need no approval, and
neither do nodes announced before the broker had approvals. Without an operator token, list the node in `vramstoker.yaml`.
Approvals are kept in `$VRAMSTOKER_STATE_DIR/registrations.json`: a broker run without a state directory forgets them when it
restarts, so put its nodes in `vramstoker.yaml`. After a rollback to 0.4.0 and back, nodes nobody approved count as approved
again (0.4.0 does not keep the mark): check the list.

`register_services: false` or `register_nodes: false` in `vramstoker.yaml` turns either off.

### Pairing a GPU machine

The dashboard's **Connect** tab has a command, two lines to paste together, under **Add a GPU host** ([ADR-0019](adr/0019-the-operator-pairs-an-agent-with-one-command.md)).
Run it on the GPU machine. Its first line saves the agent token in a Docker volume, `vramstoker-agent-token`, and its second
starts the agent in Docker with this broker's address and a node name, reads the token from that volume,
publishes port 9110 on the machine's LAN address only (type it in; Docker's published ports bypass ufw), and the node appears on the GPUs tab within a minute. If it will run services with an admin token, then press **Approve**
for it under **Services**.

- **The agent token** goes into the command only when you press the button for it, which needs the operator token. A
  broker that generates its tokens (`VRAMSTOKER_GENERATE_CALLER_TOKEN=1`) makes the agent token at that moment and keeps it in
  `<state_dir>/agent-token`, mode 600. An agent token you set yourself (`VRAMSTOKER_AGENT_TOKEN`) is never shown: paste it in.
- **The broker must be reachable from the GPU machine.** A standalone broker listens on `127.0.0.1`. Put
  `VRAMSTOKER_BIND=<this machine's LAN address>` in the `.env` file beside `compose.yaml` and run `docker compose up -d`; the
  dashboard is then at that address, no longer at `localhost`, so point anything on this machine that uses
  `127.0.0.1:8120` there too, and give each service among them `ARGUS_PLAIN_HTTP_KEY_HOSTS=<that address>:8120`, or it
  stops using the broker ([why](#adding-a-service-or-a-gpu-host)). `VRAMSTOKER_BIND=0.0.0.0` keeps `localhost` working but
  listens on every interface, a VPN's included. Either opens the
  broker (8120) to your network, not the local agent, which stays on `127.0.0.1`. Anyone there can read the broker,
  with no token; changing anything still needs one. To narrow that, allow port 8120 only from the GPU machine's
  address in this machine's firewall. The Home Assistant
  add-on's port 8120 is closed until you set it under the add-on's **Configuration → Network**. Opening it makes the
  port directly reachable with `VRAMSTOKER_INGRESS=1` set: anyone who can reach it can read the broker, and it does not check
  the `Host` name ([Run](#run)). The add-on has no setting that narrows this, so open the port only on a network you
  trust, and close it if you stop using it.
- **The GPU machine's port 9110 must be reachable from the broker.** The broker polls the agent there.
- **The tokens cross your network unencrypted**: the operator token you type into the dashboard, the agent token in
  the command it gives back, and the agent token each agent and the broker send one another. Anyone who can capture
  traffic between the machines can read them, and the agent token starts and stops the containers each agent allows.
  Pair on a network you trust. A TLS proxy in front of the broker, with its `https://` address in the dashboard and
  in the command, covers only what the browser and the agents send the broker. The broker still sends the agent token
  to each agent's port 9110 over plain HTTP whenever it starts, stops or restarts a container, so between machines on
  a network you do not trust, use a VPN such as WireGuard as well.

If the node does not show up, run `docker logs vramstoker-agent` on the GPU machine. The agent tries again every minute:

| It says | Do this |
|---|---|
| `agent_token_file_missing`, `agent_token_file_refused` | It has no usable token. Run the command's first line again, then `docker restart vramstoker-agent`. |
| `announce_failed` | It cannot reach the broker: check the address, the broker's bind and the firewall. |
| `announce_refused`, 401 | The token is not this broker's agent token. Copy the command again. |
| `announce_refused`, 403 | The broker has no agent token. Press the button on the Connect tab, or set `VRAMSTOKER_AGENT_TOKEN`. |
| `announce_refused`, 409 | Another agent holds that node name. Use another name, or forget the old node (ADR-0012). |
| Nothing, but the node is unreachable | The broker cannot open port 9110 on the GPU machine. |

To run the command again, remove the old container first: `docker rm -f vramstoker-agent`. To take the token off the machine
as well, `docker volume rm vramstoker-agent-token`.

### Adding services and nodes without editing the config

The dashboard's **Manage** tab, or the `/operator` routes, add, change and remove services and nodes at run time ([ADR-0015](adr/0015-operators-edit-services-and-nodes-with-their-own-token.md)).
They need the operator token, `VRAMSTOKER_OPERATOR_TOKEN`, which callers never hold, and are closed (403) while it is unset.
Put it in the broker's token file like the others, or let a standalone broker generate it (`vramstoker token
--operator`). What they add is kept in the state directory with the registrations and survives a restart. The config
file still wins: an id or node name it holds cannot be taken, and `GET /config` shows only the file.

```bash
OP="Authorization: Bearer $VRAMSTOKER_OPERATOR_TOKEN"
# Can the broker reach it? Steps, and what to try for the one that failed (firewall rules per OS, loopback binds…)
curl -s -H "$OP" -H 'Content-Type: application/json' -d '{"url": "http://192.0.2.20:11434/api/tags"}' \
  http://localhost:8120/operator/probe
curl -s -X PUT -H "$OP" -H 'Content-Type: application/json' -d '{"agent_url": "http://192.0.2.20:9110"}' \
  http://localhost:8120/operator/nodes/lab
curl -s -X PUT -H "$OP" -H 'Content-Type: application/json' \
  -d '{"node": "lab", "adapter": "ollama", "base_url": "http://192.0.2.20:11434", "token": "optional"}' \
  http://localhost:8120/operator/services/ollama-lab
curl -s -H "$OP" http://localhost:8120/operator            # what operators added; tokens show as set or not
```

A service takes the config file's fields except `id` (the path) and `token_env`: give `token` as a value instead. It
is kept (mode 600) and never shown back. Leave it out to keep the current one, or send `""` to clear it. A node is
removed only once no operator service uses it. A `PUT` changes an entry that is already there; add
`-H 'If-None-Match: *'` to be refused (412) instead.

### Approving a tenant's services

A service a tenant registered gets no request from vramstoker until an operator has seen where it is, which paths it uses
and which lease targets it claims (ADR-0025, ADR-0026). Until then it shows as awaiting approval, and vramstoker places no lease on it: the caller is granted one with no
address and uses its own. On the **Services** tab, check the address, container, paths and lease targets under the tenant and press
**Approve**. Without the dashboard:

```sh
curl -s -H "$OP" http://rtx3090:8120/registry        # each placement has "approval" and "approved"
curl -s -X POST -H "$OP" -H 'Content-Type: application/json' -d '{"approvals": ["<id>"]}' \
  http://rtx3090:8120/operator/tenants/<tenant>/approve
```

A changed address, port, container, path or lease target needs approving again. So does a service approved on a
development build of 0.6.0 whose approvals did not cover lease targets.

Services registered with 0.5.0 or earlier are approved as they are first placed after the upgrade, with the lease targets
they were saved with; a target claimed after that needs an operator. So does a service first placed later than
`registration_ttl_s` after the upgraded broker's first start. Nobody has reviewed the targets approved this way: check them on the
**Services** tab. To withdraw such an approval, press **Forget** on the tenant; when it registers again, it waits for
approval.

### Service directory

Any container whose compose file labels it `argus.peer: <name>` (the name callers ask for: `nudenet`, `singguard`,
`lens`) is listed in vramstoker's service directory, GPU or not. vramstoker finds it in the node agents' inventories and reaches it
at the agent's host and the published port. The rules match registered residents: the optional `argus.port` label picks
one when a container publishes several. A port published only on loopback is used when the node has
`same_machine: true` and its `agent_url` is that same loopback address (`localhost` covers `127.0.0.1` and `::1`);
otherwise it is reported and not served. Set `same_machine` only for an agent that runs on the broker's own machine,
never for one reached through a tunnel: a loopback `agent_url` alone does not say which machine answers. The
one-machine `vramstoker.yaml` sets it. Such a service is for callers on that machine: `/directory/{peer}` and
`/directory/sd` give it only to callers on loopback, and a lease asked for from anywhere else is granted without a
node or a `base_url`, with the reason. Publish on the LAN a service that callers elsewhere use. Health comes from
`argus.health` (default `/health`) every 30 s. A body that validates as argus-cortex's `ServiceHealth` is read through
that model (`health.contract` is true); anything else is read field by field and is up or down by its HTTP status.
`health.capabilities` is always a list of the names that are on, whether the service sent a list or a map of name to
boolean (`service_version` 1.1, argus-cortex 0.16.1).
`peers:` in `vramstoker.yaml` adds URLs for peers outside the agents' view; configured peers come first.

The entries and the lookup reply are argus-cortex's wire models (`argus_cortex.service.DirectoryEntry`, `EntryHealth`,
`PeerLookup`; `directory_version` 1.0, `service-directory-schema.json`), the ones cortex's `peers` client reads. A peer
name is lowercase letters, digits and single hyphens (`^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$`), and never `sd`, which is
the directory's own route below. A container labelled with
anything else, or with a health path that is not a path, is left out of the directory and logged once
(`directory_label_refused`); a `peers:` key that is not a peer name fails when the config loads.

- `GET /directory`: every entry, with its URL (or why it has none) and health. It needs no token, like `GET /nodes`
  and `GET /services` (ADR-0024): anyone who can reach the broker's port can read which labelled containers run where
  and at which addresses, so [bind or firewall the port](#pairing-a-gpu-machine) to the network that should see that.
- `GET /directory/{peer}`: where to reach a peer, best first (healthiest, then node order). Callers use it to find a
  peer (`argus_cortex.peers.peer_url(..., discover=True)`). It decides where work is sent, so it needs
  `ARGUS_GPU_BROKER_TOKEN` set on the broker and presented by the caller. A peer with nothing reachable, or a name no
  peer can have, is a 404.
- `GET /directory/sd`: Prometheus HTTP service discovery (`http_sd_configs`), one target per reachable service, labelled
  `argus_peer`, `argus_service`, `node`, `container` and `argus_health_path`. It needs no token either, so that
  Prometheus can read it, and it lists the same addresses as `GET /directory`.

The dashboard's **Suite** view (`/ui/#suite`) lists them, with any failing checks at the top.

vramstoker is in its own directory: its compose files label the broker `argus.peer: vramstoker` and each host's agent
`argus.peer: vramstoker-agent`.

### Health

`GET /health` on the broker and on the agent is argus-cortex's `ServiceHealth` (`service`, `version`, `status`,
`started_at`, `wire`, `checks`, ...) with each one's own fields beside it, unchanged: the broker's `mode`, `polls`,
`leases`, `agents`, `pins_missing`, `crowded_out` and `registered`; the agent's `node`, `last_poll_age_s`, `nvml_error`,
`docker_error` and `actions_enabled`. `status` is `degraded` while the broker cannot reach an agent (check `agents`), or
while the agent has no NVML sample (check `nvml`); both read the last poll, so they are never stale, and the route always
answers 200. `GET /health?checks=0` skips the checks.

### Tokens

`vramstoker serve` reads the tokens its config names (`caller_token_env`, `agent_token_env`, each service's
`token_env`) from an env file (`argus_cortex.settings`) when the environment leaves them unset or blank. The
environment wins, nothing else is taken from the file, and only the names are printed. `ARGUS_ENV_FILE` names the file
(`off` disables it); unset, it is the suite file (`~/.config/argus/suite.env`, or `/etc/argus/suite.env`). The agent
reads neither ([The agent's token](#the-agents-token)).

In a container the broker reads a file of its own, never the suite file ([ADR-0011](adr/0011-the-broker-reads-its-tokens-from-a-broker-only-file.md)):
`deploy/broker.compose.yaml` mounts `${VRAMSTOKER_SECRETS_DIR:-/etc/vramstoker/secrets}` read-only at `/etc/vramstoker/secrets`, sets
`ARGUS_ENV_FILE=/etc/vramstoker/secrets/broker.env`, adds group 8120 and passes no token in its environment. On the host:

```bash
sudo install -d -m 0750 -g 8120 /etc/vramstoker/secrets
sudo install -m 0640 -g 8120 /dev/null /etc/vramstoker/secrets/broker.env   # then add NAME=value lines as root
```

The file must be root-owned, group `argus` (gid 8120), mode 640, or the broker ignores it (and logs why). The broker
copies the tokens in at start, so restart it after editing the file. A host without the directory still starts, with
every token route closed. `deploy-broker.sh` can write it for you ([Deploying a fleet by hand](#deploying-a-fleet-by-hand)) — it defaults `VRAMSTOKER_SECRETS_DIR` to `$VRAMSTOKER_DEPLOY_ROOT/secrets` and exports it for compose so the same directory is mounted at `/etc/vramstoker/secrets` — and does under Octopus. The staging
broker reads no file.

A standalone broker can make its caller token itself ([ADR-0014](adr/0014-a-standalone-broker-generates-its-own-caller-token.md)).
With `VRAMSTOKER_GENERATE_CALLER_TOKEN=1`, no caller token set, and a state directory, it writes a random token to
`<state_dir>/caller-token` (mode 600) on its first start and reads it back on later ones. Print it with
`vramstoker token` (in compose: `docker compose exec broker vramstoker token`), then enter it in the dashboard and give
it to callers as `ARGUS_GPU_BROKER_TOKEN`. A token that is set always wins and nothing is written. To rotate it, delete
the file and restart. `/health` says whether the broker has a caller token (`caller_token`), never what it is.

### The agent's token

Every agent holds the same token, the broker's `VRAMSTOKER_AGENT_TOKEN`. In a container the agent reads it from a file, so
`docker inspect` does not show it ([ADR-0029](adr/0029-the-agent-reads-its-token-from-a-file.md)). `deploy/agent.compose.yaml` mounts
`${VRAMSTOKER_AGENT_SECRETS_DIR:-/etc/vramstoker-agent}` read-only and reads the file `token` there. On each GPU host:

```bash
sudo install -d -m 0700 /etc/vramstoker-agent
sudo install -m 0600 /dev/null /etc/vramstoker-agent/token   # then put the token in it as root, and nothing else
docker compose up -d --force-recreate vramstoker-agent
```

The file must belong to root and be closed to everyone else (mode 600), or the agent refuses it and logs
`agent_token_file_refused`. `deploy-agent.sh` writes it for you. The agent reads this file from 0.7.0.
Releases up to 0.6.0 do not read it, so set `VRAMSTOKER_TAG` to 0.7.0 or later. `GET :9110/health` shows
`actions_enabled: true` once the agent has a token. An `VRAMSTOKER_AGENT_TOKEN` line left in `deploy/.env` does
nothing now: move its value to the file and delete the line.

An agent you run without a container takes `VRAMSTOKER_AGENT_TOKEN`, which wins, or `VRAMSTOKER_AGENT_TOKEN_FILE`, a file of the same
kind owned by the user it runs as. `vramstoker agent-token --file PATH` writes one from standard input.

### Leases

Callers take leases with the broker coordinator (above). A service target goes to the configured services that serve it, in config order (`ollama-rtx4060` before
`ollama-gtx1070`), preferring a node where the model is already loaded and skipping services that are down; the grant
carries that node and its `base_url`. A service also answers the names in its `serves` list, and a registered resident
answers its own name: argus-echo's XTTS registers on rtx4060 and rtx3090 as `xtts-rtx4060` and `xtts-rtx3090`, so an
`xtts` lease that does not fit on one goes to the other. The lease and tenant routes require `ARGUS_GPU_BROKER_TOKEN` as a bearer
token; with it unset on the broker they answer 403, and cortex's client raises instead of leasing (ADR-0013). `GET /leases` lists what is queued or granted (`?all=true` adds the last ten
minutes' finished leases).

One manual action exists: bring a service back up. If its health check fails, the node's agent starts its container
(it must be on that agent's `VRAMSTOKER_AGENT_CONTAINERS`), and vramstoker waits for it to answer:

```bash
curl -X POST -H "Authorization: Bearer $ARGUS_GPU_BROKER_TOKEN" http://rtx3090:8120/services/comfyui/warm
```

It needs `ARGUS_GPU_BROKER_TOKEN` (callers) and `VRAMSTOKER_AGENT_TOKEN` (matching the agents') set on the broker.

The other manual action frees a resident's VRAM through its adapter: Ollama gets `keep_alive: 0` for that model,
ComfyUI `POST /free`, a llama.cpp router `POST /models/unload` for each model it runs, an argus-http service its
`evict_path` (GPU to CPU, kept warm) or else its `unload_path`, and an external service (Immich's ML server) or a
vLLM, SGLang or single-model llama.cpp server has its container stopped, only with `evict_by: stop` (else 422). A vLLM
or SGLang with `evict_by: sleep` is put to sleep instead, and a warm or a lease wakes it
([compatibility.md](compatibility.md#sleep-and-wake-evict_by-sleep)). A busy
resident is refused with 409; vramstoker then waits until the agent sees the memory come back (`evict_confirm_s`, 30 s) and
reports what the resident still holds (a CUDA context, say, which only a restart frees):

```bash
curl -X POST -H "Authorization: Bearer $ARGUS_GPU_BROKER_TOKEN" \
  "http://rtx3090:8120/residents/rtx4060/xtts-rtx4060/evict?mode=auto"   # mode: auto | evict | unload
```

The broker also serves a dashboard at `http://<broker>:8120/ui/` (`/` redirects there). **GPUs** has a card per node
and then each node in full: VRAM split into
residents, unattributed, held-back and admissible memory, plus residents with idle times, services with a warm button, residents with an evict button,
and the node's leases (marked "over" where admission would have refused them). A service is flagged when what the node
can never free (pins, unmanaged processes, unloaded residues) leaves less room than it needs; `/health` lists those
under `crowded_out`.
It updates live from `/events`. **Services** (`/ui/#services`) lists every service with where it came from, how vramstoker
reaches it and whether its agent will start it, each registered tenant with where its residents landed (or why not),
and every node, with Forget for registrations and announced nodes, and Approve for a new one. **Connect** (`/ui/#connect`) has the settings to copy
for a new service, and the command that pairs a new GPU host. To warm, evict or forget a registration from the page,
enter `ARGUS_GPU_BROKER_TOKEN` under "Broker token". Forgetting or approving a node asks for `VRAMSTOKER_OPERATOR_TOKEN`. Each is kept in
that tab's session storage only.

### Benchmark

**Benchmark** (`/ui/#bench`) times a fixed text workload on one Ollama model that is already pulled, and reports
tokens per second, time to first token, load time, the model's VRAM and the card's power draw. From a shell:

```bash
docker compose exec broker vramstoker bench              # what can be benchmarked
docker compose exec broker vramstoker bench ollama qwen3:8b   # add --json for the whole report
```

The command reads the caller token where the broker does: the environment, the file `ARGUS_ENV_FILE` names, or the
token the broker generated.

What it does to a running fleet:

- It takes a `batch`, preemptible lease as tenant `vramstoker-bench` (ADR-0032), so with `admission: enforce` it queues
  behind other work for up to 5 minutes and stops between runs when a higher class needs the GPU. With
  `admission: observe` every lease is granted, so it runs beside whatever else is on the card and both slow down.
- A model that is not loaded is loaded with a 4096-token context, which on an enforcing broker can evict an idle
  model, as any lease can. A model that is loaded runs with the context it has; the report says which.
- It sends at least 3 runs of 256 tokens, and keeps going until 30 s of generation (12 runs at most), so a fast card
  still gets a few power samples. It pulls nothing and sets no `keep_alive`.

Power is the whole card's draw, sampled once per broker poll (`poll_s`), so other work on the card is in it. It needs
agents on 0.8.0 or later and a card that reports power; otherwise the report has no power figure and says so.
Starting a benchmark needs `ARGUS_GPU_BROKER_TOKEN` and is refused on a report-only broker; one runs at a time.
`GET /bench` shows the run in progress and the last 10 reports, which are kept in memory and go on a restart. Nothing
is sent outside the broker.

The command needs to reach the service at the address `GET /services` gives, so run it where the broker runs.


## Troubleshooting

Start with the two health routes. Each answers 200 even when something is wrong, and says what:

```bash
curl -s localhost:8120/health    # the broker: "agents" says which nodes it cannot reach
curl -s localhost:9110/health    # an agent: "nvml_error" and "docker_error" say what it cannot read
```

`docker compose logs broker agent` (or the terminal, when run natively) has the rest. Look for `warning` lines.

**The broker shows a node as unreachable** (`"agents": {"gpu0": false}`, and the node card says
`ConnectError: All connection attempts failed`). The broker cannot open the node's `agent_url`.

- Check that the agent is running and answers on that URL from the broker's side.
- In the multi-host compose files, each agent listens on `HOST_IP`. With the default (127.0.0.1), no other host can
  reach it, and neither can a broker container on the same host, which reaches it at the LAN address. Set `HOST_IP` to
  the host's LAN address.
- In the standalone compose file, broker and agent share the host's network, and `agent_url` is
  `http://127.0.0.1:9110`.
- The broker container does not read the host's `/etc/hosts`: use names your DNS resolves, or IPs.

**`nvml_error` on the agent.**

- `NVMLError_LibraryNotFound: NVML Shared Library Not Found`: the agent cannot see the driver. In Docker, the
  container did not get the GPU. Check that `docker run --rm --gpus all ubuntu nvidia-smi` works, and install or
  configure the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
  if not.
- `could not select device driver "nvidia" with capabilities: [[gpu]]`, when the container starts: the same cause,
  reported by Docker.
- Natively: check that `nvidia-smi` works for the user that runs the agent.

**`docker_error` on the agent** (`docker unreachable: [Errno 2] No such file or directory`). The agent cannot open the
Docker socket. GPU sampling still works, but GPU processes appear by PID instead of by container, and container
actions fail. The compose files mount `/var/run/docker.sock`. A native agent needs a user in the `docker` group. For
Podman, set `VRAMSTOKER_AGENT_DOCKER_SOCKET` to Podman's socket ([compatibility.md](compatibility.md#docker-podman-and-processes-outside-containers)).

**A service shows `down`.** The broker cannot reach its `base_url`.

- With the multi-host compose files, the broker runs on a bridge network, where `127.0.0.1` is the broker container
  itself. Use the host's LAN address, and make the service listen on it. Ollama listens on 127.0.0.1 unless
  `OLLAMA_HOST=0.0.0.0` is set.
- The standalone compose file uses the host's network, so `127.0.0.1` works there.

**A service's VRAM shows as `unattributed` or as a `process` resident instead of under the service.** Set the
service's `container` to its container's exact name (`docker ps`). The agent needs `pid: host` and `cgroup: host` to
match processes to containers. Both compose files set them.

**Leases, registrations, warm or evict answer 403 ("this route is closed").** The broker has no
`ARGUS_GPU_BROKER_TOKEN` ([ADR-0013](adr/0013-close-every-write-route-while-the-caller-token-is-unset.md)). Reads and the dashboard still work. Put the token in `broker.env`
([Tokens](#tokens)) and restart the broker. A 401 means the caller sent a different token, or none.

**The broker ignores `broker.env`.** Its log says why, as `suite settings file /etc/vramstoker/secrets/broker.env: not read:
...`, naming the cause (wrong owner, too-open mode, not found). The file must be root-owned, group 8120, mode 640, in
the directory `VRAMSTOKER_SECRETS_DIR` mounts.

**`registrations_not_saved` in the broker's log.** The `vramstoker-state` volume is not writable. A volume created before
the image ran as uid 8120 is root-owned. Fix it once with
`docker run --rm -v vramstoker_vramstoker-state:/s busybox chown -R 8120:8120 /s` (the volume's name is
`<compose project>_vramstoker-state`). Until then, registrations live in memory and clients re-register within
`registration_ttl_s`.

**`registrations_unreadable` in the broker's log.** The broker could not read `registrations.json` at start, usually
because an older, root-run broker wrote it after the volume was chowned ([Upgrading from 0.2.x](#upgrading-from-02x)).
It starts with no registrations and, before its first save, moves the unreadable file aside to
`registrations.json.unreadable-<timestamp>` (logged as `registrations_backed_up`) so operator-added nodes, services in
**Manage** and node approvals are not lost. Stop the broker, chown the volume, restore the backup if needed, and start
it again.

**An agent's announcement is refused (409, `node_announce_refused` in the broker's log).** A node keeps the agent URL
it was first announced from, even after it has lapsed ([ADR-0012](adr/0012-an-announced-node-keeps-its-url-until-it-is-forgotten.md)). If the host's address really changed,
forget the node first, with `DELETE /nodes/{name}` and the operator token, or with Forget under **Services** on the
dashboard.

**The dashboard says `observe-only` and nothing is ever queued or evicted.** That is the default. `admission: observe`
grants everything and records whether it would have fit. A policy rule acts only with `enforce: true`.
`VRAMSTOKER_REPORT_ONLY=1` forces both off. See [DESIGN.md](../DESIGN.md) before switching to `enforce`.
