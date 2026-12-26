# Changelog

Notable changes to `vramstoker`, which was `argus-iris` up to 0.7.0. Versions come from git tags via `hatch-vcs`.
Entries up to 0.7.0 use the names of their time (`argus-iris`, `IRIS_*`, `iris.yaml`).

## [Unreleased]

## [0.8.0] - not yet released

### Renamed: argus-iris is now vramstoker

- The project, the package (`pip install vramstoker`), the command, the image (`ghcr.io/smk762/vramstoker`), the
  config file (`vramstoker.yaml`), the environment variables (`VRAMSTOKER_*`), the metrics (`vramstoker_*`), the
  managed-container label (`vramstoker.manage`), the zeroconf type (`_vramstoker._tcp`) and the container, volume and
  path names (ADR-0033). The routes, the config format, the lease contract and the ports are unchanged.
- **An install you do not touch keeps working.** Each release is also pushed as `ghcr.io/smk762/argus-iris`; in it
  the `argus-iris` command still exists, `IRIS_*` variables are read as `VRAMSTOKER_*`, `argus.iris.manage` still opts
  a container in, every metric is also served as `iris_*`, and the broker is advertised as `_argus-iris._tcp` too.
  The broker and agent say at start which old names they were given. These will be removed in a later release,
  announced here one release before.
- **Running the installer again, or deploying with `scripts/deploy/`, moves a host over** and keeps its config, tokens
  and registrations: the state volume is copied to the new compose project and the old containers are replaced.
  **If you run the compose files from a checkout by hand, follow
  [docs/upgrading-from-argus-iris.md](docs/upgrading-from-argus-iris.md) before `docker compose up`**: the compose
  project and volume have new names, so starting it without those steps gives a second broker with no state.
- `/health` still reports `"service": "argus-iris"`, which the Home Assistant integration checks.
- No `argus_iris` import alias: the Python module is `vramstoker`. The `argus-iris` package on PyPI gets no further
  releases.
- The project page, the docs and the guided demo have new addresses (`dragonhound.dev/packages/vramstoker/`,
  `docs.dragonhound.dev/packages/vramstoker/`, `vramstoker.dragonhound.dev`), and the README's picture shows the renamed
  dashboard.
- Set `VRAMSTOKER_LEGACY_METRICS=0` to stop serving the `iris_*` metric names once nothing reads them.

### Added

- **Test my system** (#318, ADR-0032): the dashboard's Benchmark tab and `vramstoker bench` time a fixed text workload
  on an Ollama model you have already pulled, and report tokens per second, time to first token, load time, VRAM and
  power. The benchmark takes a lease like any other caller, so it waits its turn and makes way for higher classes; it
  downloads nothing, and the report stays on the broker (`GET /bench`, the last 10, until a restart). Starting one
  needs the caller token and is refused on a report-only broker.
- The agent reports each card's power draw: `gpu.power_w` on `/nodes` (read surface 1.2), `null` where the card or
  driver has no sensor. The dashboard shows it per GPU. Agents older than 0.8.0 send none, so a benchmark on their
  node has no power figure.

### Changed

- Every variable the broker, the agent and the command read is declared in one place, and `.env.example` at the
  repository root lists them all (argus-cortex#409). No variable changes its name, and `IRIS_*` is still read.
  `deploy/.env.example` stays the one to copy for the compose files.
- **A `VRAMSTOKER_REPORT_ONLY` that is not a yes or a no (`1`/`true`/`yes`/`on`, `0`/`false`/`no`/`off`) stops the broker
  from starting.** It was read as off, so a typo made a broker that acts.
- A variable that is set but blank is unset everywhere: a blank `VRAMSTOKER_AGENT_POLL_S`, `VRAMSTOKER_AGENT_PORT` or other
  agent number gives the default, where the agent used to stop with an error. Spaces around a value are dropped.
- CI calls argus-ci v1.5.0 and runs the tests in four processes (`test-workers: 4`), so a PR waits less for them.
- `docs/operating.md` names 0.7.0 as the first release that reads the agent token file in "The agent's token",
  and the fleet-deploy steps point there instead of repeating a version of their own.
- The standalone installer's LAN finish prints the next GPU machine's join command with the pairing token in
  `VRAMSTOKER_AGENT_TOKEN`, not on `--token`, so the secret stays off argv. `--token` still works.
- CI checks the branch rules: PRs into `dev`, and `main` following `dev` (`.github/workflows/branch-rules.yml`).

### Fixed

- A `registrations.json` of the wrong shape no longer stops the broker from starting. A bad row is skipped and logged;
  a bad section is left out and the file is kept beside the new one. The file is also flushed to disk when saved.
- **The config refuses `poll_s` and `agent_timeout_s` that are not above 0, and a `registration_ttl_s` over ten years
  or `.inf`.** `poll_s: 0` polled without a pause, and `.inf` made every registration fail with a 500.
- `scripts/deploy/deploy-agent.sh` no longer overrides settings kept in `deploy/.env` with empty ones, the container
  allowlist among them. `deploy-broker.sh` ignores a token that is only whitespace instead of saving it.
- One service with a health reply the broker cannot read no longer ends the service directory's round for the others.
- When Docker fails while the agent reads a container's label, the answer is Docker's error, not "not on this agent's
  allowlist".
- `vramstoker agent --port` announces that port to the broker, not the one in `VRAMSTOKER_AGENT_PORT`.
- The benchmark sends a failed heartbeat again, says why it stopped, and starts no further run once its lease has gone
  unrenewed for its whole ttl.
- The Octopus runbooks evict-resident, warm-service and restart-agent fail when no machine matches, instead of
  succeeding without doing anything.
- One service can no longer stop polling for every node. A port that is not one, a token no HTTP header can carry, a
  newer `resident_version` or a deeply nested reply used to end the whole round, each time, and leave every node's
  state stale. Now that service alone reads as down (a newer `resident_version` as up, off contract) and
  `service_read_failed` is logged once. The service directory's round is held to the same.
- Adding a service from the dashboard refuses a bad port and a token that is not printable ASCII.
- `scripts/deploy/render-config.sh` removes the files it staged when it fails or the check refuses them. They stayed,
  and `deploy-broker.sh` run after it by hand put the refused config live. It also stops on a missing config instead
  of rendering an empty one.
- A changed operator-service token takes effect at once. Polling kept sending the old one until something else about
  the service changed.
- An SGLang whose reply to `/release_memory_occupation` was lost is resumed before the next lease there. It was taken
  for awake, so the lease was granted on a server with its memory released.
- Enter in the token, service and GPU host dialogs saves. It pressed Cancel and dropped what was typed.
- `vramstoker bench` finds the caller token in the file `ARGUS_ENV_FILE` names, as the broker does. On an install that
  keeps its tokens in `broker.env` it sent none, and the broker refused it.
- A container whose `stop_grace_period` is longer than the default is no longer reported as a failed stop or restart
  while Docker is still stopping it. The agent waits for the container's own stop timeout, up to 2 minutes, and past
  that says the stop may still complete. Update the agent and the broker for this.
- A change in a card's power draw alone no longer sends a `node` event. Nearly every poll of every node sent one.
- The dashboard re-reads `/nodes` every 10 seconds, so load, power, free RAM and "seen … ago" stay current on a quiet
  node. They kept the figures of the last event.
- A warm or evict stays busy on the dashboard until it ends, on the table, the card and the single-GPU view alike, and
  its result shows on all of them. Any update in between made the button clickable again and lost the result, and the
  card's button lost its icon.
- Under Home Assistant, the Connect tab's service environment names the broker's own address instead of Home
  Assistant's ingress URL, which no service can use.
- The Benchmark tab keeps trying after a failed read. One failure stopped it, with its button stuck on "Running…".
- "Add a service" and "Add a GPU host" refuse a name already added instead of replacing it. The two `PUT` routes answer
  412 for one when sent `If-None-Match: *`; without it they add or change, as before.
- The dashboard shows a node called `host`, `port`, `gpu` or any other name its own page used as an id.
- The dashboard opened while the broker restarts recovers by itself: it asks again until the broker answers, where the
  version, the mode and every control stayed missing until a reload.
- The dashboard lists leases that are on no GPU, in a table of their own while there are any.
- The Manage tab says when the broker cannot be reached instead of staying empty, and its checkboxes are no longer
  stretched across the form.

## [0.7.0] - 2026-12-24

### Security: read before upgrading

- The agent reads its token from a file, so `docker inspect` no longer shows it (ADR-0029). **If you run
  `deploy/agent.compose.yaml` by hand, move the token first**: put the value of `IRIS_AGENT_TOKEN` in
  `/etc/argus/iris-agent/token` on each GPU host (root, mode 600; `docs/operating.md` "The agent's token") and delete the
  line from `deploy/.env`. Until then that agent starts without a token: no container actions, no announcement, and the
  broker sees none of its containers. `deploy-agent.sh` and the Octopus process write the file themselves, as root;
  give the script the token on the first deploy. These deploy files need the 0.7.0 image or later.
- An agent joined with the dashboard's command or `install.sh agent` keeps its token in its environment until you remove
  it (`docker rm -f iris-agent`) and join it again. The dashboard's command is now two lines.
- A policy window no longer raises a lease above its class ceiling (#282, ADR-0030). **If a window in your policy
  names a class higher than its tenant may ask for**, such as `class: realtime` for a tenant with no manifest, its
  leases now get the ceiling instead. To keep the higher class, declare it on the kind in the tenant's manifest, or
  raise `unregistered_priority_ceiling`. A window that lowers a class works as before.
- A node needs `same_machine: true` before iris uses a port published only on `127.0.0.1` (#249, ADR-0028). 0.6.0
  took any node with a loopback `agent_url` for the broker's own machine, which is also what an agent behind an SSH
  tunnel looks like. **If you installed on one machine and keep your own `iris.yaml`**, add `same_machine: true` under
  the node (or tick the box in Manage → GPU hosts), or services published only on loopback stop being registered; the
  Services tab says so beside each. A new install's `iris.yaml` has it.
- A lease on a service published only on the broker machine's loopback, asked for from another machine, is granted
  without a node or a `base_url` and says why. It used to carry `http://127.0.0.1:<port>`, which pointed the caller
  at itself.

### Added

- `IRIS_AGENT_TOKEN_FILE`, and `argus-iris agent-token` to write that file.
- `evict_by: sleep` for `adapter: vllm` and `adapter: sglang` (#207, #209, ADR-0031): iris frees the server's memory
  with its own route (vLLM sleep mode, SGLang `release_memory_occupation`) instead of stopping its container, and
  wakes it when it grants a lease there or on a warm. Off unless a service asks for it: a sleeping server answers
  nothing to clients that take no lease. Each server needs launch flags, and iris refuses to release an SGLang that
  would lose its weights. A lease poll wakes it only with the caller token, and a report-only broker never does. Tried against vLLM 0.35.0 and SGLang 1.0.1 with a small model. See
  [compatibility.md](docs/compatibility.md#sleep-and-wake-evict_by-sleep).
- A `comfyui` lease goes to the ComfyUI with fewer jobs, counting prompts queued by clients that take no lease, not
  only the leases iris granted (#27).

### Fixed

- A host-RAM or residual restart reads the node again just before it acts, and is called off when a job has arrived
  since the poll that decided it. ComfyUI takes work with no lease, so the queue could fill in between.
- `install.sh agent` stops when it cannot read the broker's release (a development build, say) and asks for `IRIS_TAG`.
  It used to run the `latest` image, which may be another release than the broker's.
- No peer can be called `sd`: `GET /directory/sd` is the Prometheus document, so a lookup of that name never reached
  the peer. A container labelled `argus.peer: sd` is left out and logged, and `peers: {sd: …}` fails at load.
- A lease resumed after it ended, when nothing can take it, is no longer counted on the service it was on before.
- `/health` no longer echoes userinfo from `IRIS_PAIRING_URL`. The route needs no token, so a URL written as
  `user:password@host` is returned without the credentials (#250).
- A tenant with no manifest can no longer claim `realtime` (or any class above `interactive`) by asking for it: its
  class is clamped to the new `unregistered_priority_ceiling` (default `interactive`), as a manifest's kind clamps its
  own tenant's. A service that needs `realtime` registers a manifest whose kind declares it, or the operator raises
  the ceiling.
- The Octopus runbooks "Evict resident" and "Warm service" no longer pass the caller token as a `curl` argument, where
  any local user could read it in the process list.
- `make brand-sync` names a directory that sits where a brand file goes, and copies nothing, instead of crashing
  partway.
- The docs say what `IRIS_INGRESS` leaves open on a directly reachable port, how to bind the broker to one LAN address,
  and how a client recovers a lost `lease` event.

### Changed

- Requires argus-cortex 0.23 (`>=0.23.0,<0.24`; was 0.22), and CI calls argus-ci at `v1.4.0`. The suite-rules baseline
  records the catalogue's new rules (one `cortex-util-copy` hit, in `scripts/sync_brand.py`).

## [0.6.0] - 2026-12-20

### Security: read before upgrading

- An agent with no `IRIS_AGENT_TOKEN` shares its container list only with a broker that reaches it over loopback
  (`agent_url` of `127.0.0.1` or `localhost`, as the standalone compose file has). A broker on another host, or in a
  bridge-networked container on the same one, sees none of that node's containers, so its services are not listed or
  registered: set a token (ADR-0027).
- **Upgrade the broker before the agents.** An agent with `IRIS_AGENT_TOKEN` now wants a token on `/snapshot`; an
  older broker sends none and would see the node as down. A node added from Manage whose agent has a token must
  announce itself (`IRIS_BROKER_URL`, and `IRIS_AGENT_URL` set to exactly the address you added) (ADR-0024). The Octopus process now deploys the broker first.
- `/config`, `/policy`, `/registry` and `/tenants` need the caller or operator token (ADR-0024).
- The broker and agent answer 421 to a `Host` that is a public-style DNS name. List yours in `IRIS_ALLOWED_HOSTS`
  (a tailnet name, for instance) (ADR-0023).
- A tenant's new or changed service gets no request from iris until an operator approves it on the **Services** tab.
  Services registered before the upgrade stay approved (ADR-0025).
- That approval also covers the lease targets the service claims (its name, adapter and `target`), shown beside
  **Approve**: a re-registration cannot keep its approval and take another service's leases. A service approved on a
  development build of 0.6.0 needs approving again (#238, ADR-0026).
- The pairing command publishes the agent on the address you type, not on every interface, and has the agent
  announce that address (`IRIS_AGENT_URL`).
- Request bodies are capped at 1 MiB, validation errors no longer echo input, and `/docs`, `/redoc` and
  `/openapi.json` are gone.
- Containers run read-only, with no capabilities and `no-new-privileges`. The image's dependencies are locked by hash,
  and `uv` is no longer in it.

### Added

- `deploy/standalone/install.sh` installs iris with one command, and joins another GPU machine to a broker with the
  command it prints.
- `IRIS_PAIRING_URL` sets the broker address in the Connect tab's command (`none`: there is none yet), for the Home
  Assistant add-on. The tab also says not to run it on a machine that already has an agent.
- `adapter: llama-cpp` for llama.cpp's `llama-server` (#208): the models it has loaded and whether it is working. A
  router is evicted with `POST /models/unload`, confirmed by NVML; a single-model server has no unload route and is
  freed only with `evict_by: stop`. Start it with `--metrics`, or iris's `/slots` read keeps it from sleeping. A new
  `source` value, `llama-cpp`, in the read surface. See [compatibility.md](docs/compatibility.md#llamacpps-server).
- `adapter: vllm` (#207) and `adapter: sglang` (#209): the model each serves and whether it is working. iris frees
  their memory only with `evict_by: stop`; it calls neither vLLM's sleep mode nor SGLang's
  `release_memory_occupation`, after which a server answers nothing until woken. Two new `source` values, `vllm` and
  `sglang`, in the read surface. Not yet tried against a real server. See
  [compatibility.md](docs/compatibility.md#vllm-and-sglang).
- `GET /leases`, `GET /queue` and the `lease` events of `GET /events` carry `position`, a queued lease's place in the
  queue (read surface 1.1), and a queued lease is sent again when its place changes. The dashboard lists queued leases
  in the order the broker will serve them, after the granted ones, and shows each one's place (#147).
- Preemption by priority (#195): with `admission: enforce` and `preempt_by_priority: true`, a queued lease that cannot
  otherwise fit asks preemptible leases of a lower class to yield, and a lease that does not ends `yield_grace_s`
  (120 s) after it was told, while ending it would still make room. Off by default, where iris only logs whom it would ask (`lease_would_yield`,
  `iris_lease_preemptions_total`). See ADR-0022.
- Dashboard: a node whose name another agent asked for from a second address says so on its row under
  **Services** > **Nodes**, and the **Services** tab is marked (#221).
- Docs: [home-assistant.md](docs/home-assistant.md) says what to open when Home Assistant is on its own VLAN (one
  broker per fleet, the connections each layout needs, TLS across the boundary, zeroconf not crossing subnets), and
  [operating.md](docs/operating.md) has an upgrade order from 0.2.x and a `registrations_unreadable` entry.

### Fixed

- On a node whose `agent_url` is on loopback, a port published only on that address is now used for registered
  services and the directory, instead of being reported as unreachable. `/directory/{peer}` and `/directory/sd` give
  it only to callers on loopback (#245, ADR-0028).
- Resuming (or forgetting) a queued lease no longer drops its eviction from the book while the eviction is still
  running. A lease for the model being unloaded was granted as if it were loaded, and could not fit once it was gone.
- A lease naming a model is no longer placed on a single-model llama.cpp server that serves another one while a server
  that does is configured (#232).
- A lease that names a model on a ComfyUI, argus-http or external service (`comfyui:flux`) now counts as using that
  service, so idle-kill leaves it alone and its priority class is remembered (#225).
- Dashboard on a touch screen: a resident's policy note, what **Warm** and **Evict** do, why a busy resident's
  button is off, and what the services **Queue** figures mean are printed where only a hover tooltip had them (#148).
- Dashboard on a touch screen: the header chips, a granted lease's reason and admissible-at-grant, a resident's tenant
  note, the crowded-out explanation and the **Approve**, **Forget** and container-count tooltips are printed too (#217).
- Dashboard: a loaded resident reads busy or idle instead of `gpu`; services and hosts added on the Manage tab are
  labelled "added here" instead of "config"; an unreachable host no longer claims nothing is loaded.
- Dashboard on a phone: the Manage lists name their columns, the header scrolls away instead of covering the page,
  and **Copy** no longer sits on top of a long line. Empty tables, the pairing form and the token dialog say or
  style what was missing.
- Dashboard on a phone: cards hold two columns of values and leave out empty ones, and on a touch screen a button's
  explanation is printed once per table instead of on every row (#222).

### Changed

- The deploy scripts moved from `.octopus/scripts/` to [scripts/deploy/](scripts/deploy/): they need no Octopus. Change
  any path of your own that names the old place.

## [0.5.0] - 2026-12-16

### Added

- A release tag now creates its GitHub Release, with the version's CHANGELOG section as notes and the wheel and
  sdist attached, once the version is on PyPI (the template's `github-release` job). 0.2.3 to 0.4.0 had none; they
  were added by hand.

### Changed

- **Breaking, security:** a node that announces itself gets no tenant's admin token until an operator approves it
  (ADR-0021): **Approve** on the dashboard's **Services** tab, or `POST /operator/nodes/{name}/approve` with the
  operator token. It is polled and takes leases before that; only routes marked `admin_auth` need the approval. Nodes
  the broker already knew when it was upgraded count as approved, so check that list once. A broker without
  `IRIS_OPERATOR_TOKEN` cannot approve: list such a node under `nodes` in `iris.yaml`. `/registry` shows `approved`.
  The approval lives in the state directory: a broker without one (no `IRIS_STATE_DIR`) loses every approval when it
  restarts, so list its nodes under `nodes` in `iris.yaml` instead. A rollback to 0.4.0 drops the record of which
  nodes are unapproved, and they count as approved after upgrading again: check the list after one. A refused Approve
  (a 409 when the node has moved) stays on its row after the list reloads.
- **Breaking, security:** `DELETE /nodes/{name}` (forget an announced node) needs the operator token,
  `IRIS_OPERATOR_TOKEN`, not the caller token every service holds (ADR-0020). Forgetting frees the name for another
  address, and the node's services and their tenants' admin tokens go with it, so ADR-0012 meant it to be an operator's
  step. It answers 403 while the broker has no operator token. The dashboard asks for that token on a node's Forget.
  A proxy that adds the tokens (`IRIS_INGRESS`, the Home Assistant add-on) must send the operator token for this route
  too, not only under `/operator`: until it does, Forget on a node answers 401 there.
- Requires argus-cortex 0.22 (`>=0.22.0,<0.23`; was 0.19). Cortex's lease clients since 0.20 send the broker token over plain
  `http://` only to loopback or a host in `ARGUS_PLAIN_HTTP_KEY_HOSTS`. `docs/operating.md` and the dashboard's Connect
  snippet now say so, and the snippet adds the line for a plain-http broker that is not loopback.

### Fixed

- **Security:** a tenant registered again with different residents no longer passes the admin tokens it already held to
  the new ones. Any holder of the shared caller token could register under a tenant's name and have iris send that
  tenant's token to a container of their choice. A token sent with an earlier manifest now goes only to the container
  that sent it (not even there on the host's network, where the new manifest could name any port of the host), and a
  container whose process sent none gets none instead of another instance's. Only what decides where a token goes
  counts as different residents (names, containers, ports, `base_url`, `admin_auth`, the node of a host process):
  instances whose manifests differ in hints such as `vram_mb` keep their tokens.
- **Security:** the standalone agent listens on 127.0.0.1 whatever `IRIS_BIND` says. It followed the broker onto the LAN,
  which exposed a root-equivalent service and broke `iris.yaml`'s `agent_url`. The compose file no longer says a `:ro`
  Docker socket prevents actions: it does not (the missing `IRIS_AGENT_TOKEN` does).
- `deploy-broker.sh` given only some of the tokens keeps the others in `broker.env` instead of dropping them. Removing a
  token now means deleting its line. The file keeps its own order, less the lines that set a given token, and the given
  tokens go last, so a line the script cannot recognise (a no-break space) never outlives a rotated token.
- **Security:** a lease the book forgot can be resumed only by the tenant that held it, for 24 hours after it was
  forgotten (then the id is pruned, as a reclaimed one is, so the book does not grow with every lease). Another tenant's resume of that id was granted as a new lease under the old id. After a restart an unknown id still
  re-attaches, as DESIGN.md says.
- **Security:** the operator probe (ADR-0015) reads at most a capped body and stops when the reply keeps coming, so an
  address that never ends its response no longer hangs it or fills memory. The cap counts bytes on the wire: it asks
  for no compression and never inflates a body that comes compressed anyway. Deeply nested JSON and a URL httpx refuses
  (a zero-padded IPv4) are a probe result, not a 500. The HTTP step has twice `timeout_s` in all. Its firewall hints put the caller-supplied
  `source` into the shell and PowerShell commands they suggest only when it is a valid IP address or CIDR range, and
  show a placeholder otherwise.
- Docs: the agent's Docker socket is root-equivalent whatever the allowlist says, `CUDA_VISIBLE_DEVICES` from an NVML
  index needs `CUDA_DEVICE_ORDER=PCI_BUS_ID`, and the Home Assistant guide sends the caller token only over TLS or a
  trusted link.
- The Octopus render step (`.octopus/scripts/render-config.sh`) wrote the config `root:root`, mode 640, which the image's
  user (uid 8120, non-root since 0.3.0) cannot read: the step's own `check` failed with `Permission denied:
  '/cfg/iris.yaml.next'`, so no broker upgraded from 0.2.x through Octopus. The deploy directory and its config and
  policy files, `.next` and live, are now group `IRIS_SECRETS_GID` (8120), like `broker.env`. The deploy directory is
  not (it holds `secrets/`): the check mounts the four files one by one.

## [0.4.0] - 2026-12-16

### Added

- One command pairs a GPU machine with the broker (#158, ADR-0019). The dashboard's **Connect → Add a GPU host** fills in
  the broker's address and a free node name, and the agent it starts announces itself. The agent token goes in only
  when asked for, with the operator token (`POST /operator/pairing`): a broker that generates its tokens makes one then
  (`<state_dir>/agent-token`), and one set by hand is never shown. The page says what to open when the broker listens on
  loopback only or is the Home Assistant add-on.
- `IRIS_ZEROCONF=1` (#157, ADR-0018) advertises the broker on the LAN as `_argus-iris._tcp`, so the Home Assistant
  integration can find it without a typed URL. Off by default, never on a loopback address, and the TXT records
  (`version`, `read_surface_version`, `name`) never carry a token. `zeroconf` is the new `[zeroconf]` extra, which the
  image includes.
- `IRIS_INGRESS=1` (#156, ADR-0017), for a broker served through a proxy that adds the bearer tokens itself: the Home
  Assistant add-on's ingress. A browser write whose origin is the host it was sent to passes the write guard under
  any host name, and the dashboard asks for no token. Off by default, and it grants nothing: every write route still
  needs its token.
- A read surface outside clients can rely on (#155, ADR-0016), for the Home Assistant integration (#153) and anything
  else that reads the broker over HTTP. `/health` carries its version as `wire.read_surface_version` (`1.0`),
  [docs/read-surface.md](docs/read-surface.md) lists the promised routes, fields and `/events` kinds with the rule for
  what bumps the version, and `read-surface-schema.json` is its schema, checked in CI.
- `/events` sends a `ready` event after the replay on connect, with the surface version, `mode` and `report_only`.
- `GET /auth/caller` says whether a presented bearer token is the caller token (204, 401, or 403 while the broker has
  none) and changes nothing.
- [docs/home-assistant.md](docs/home-assistant.md) (#154): GPU sensors, warm and unload from automations and the
  dashboard in the sidebar, with Home Assistant's own `rest` and `rest_command`. It says where each piece runs: the
  agent does not run on Home Assistant OS.
- Property tests for the dashboard (#110): Bombadil clicks, types and signs in at random on a broker seeded with fake
  GPUs and services (`tests/bombadil/`, `make ui-properties`, CI job `ui-properties`), once per broker mode (tokens
  set, no tokens, report-only), and checks the dashboard's properties in every state it reaches.
- The image is published for `linux/arm64` as well as `linux/amd64` (#146), so a Raspberry Pi or an Apple Silicon Mac
  runs the broker in Docker without emulation. The release checks that the pushed manifest lists both.

### Fixed

- The standalone docs said to set `IRIS_BIND` to the machine's LAN address. The broker then lost its own agent, which
  `iris.yaml` reaches at `127.0.0.1`. They now say `IRIS_BIND=0.0.0.0`.
- The agent's `announce_failed` log names the error. A timeout (a firewall, usually) logged nothing after `error=`.
- `GET /` redirects to the relative `ui/`, so it stays under a reverse proxy's path prefix (#156).
- Dashboard: Back to a page the browser had kept (the back/forward cache) showed it as it was left, Manage's entries
  included, even after the tab's operator token was cleared; such a page now loads fresh. The page also closes its
  event stream when left, so kept pages no longer hold the browser's few connections to the broker. Found by the new
  Bombadil run (#110).
- `deploy-broker.sh` writes `IRIS_OPERATOR_TOKEN` to `broker.env` with the other tokens, so a fleet deployed with it
  gets a working Manage tab (#149). Run with no token at all, it leaves `broker.env` as it is instead of emptying it.

### Removed

- Python 3.11 (#167). 3.12 is the minimum, and the image now runs 3.13. A host that runs the agent or the broker
  without Docker on 3.11 has to upgrade Python before it upgrades argus-iris.

### Changed

- `ui/brand/` is checked like `vendor/dh/`: CI fails if a file there is added, removed or edited without
  `make brand-sync`. The copy is argus-cortex `brand/packages/iris`.
- Octopus Deploy is optional: [docs/operating.md](docs/operating.md#deploying-a-fleet-by-hand) shows the same deploy
  scripts run by hand.

## [0.3.0] - 2026-12-13

### Added

- The dashboard's **Manage** tab adds, edits and removes services and GPU hosts (the `/operator` routes) with the
  operator token, and tests an address from the broker before saving it: each step passed or failed, and what to try
  for the one that failed. `/registry` nodes gain `reserve_mb` and `headroom_mb`.
- `deploy/standalone/`: one machine, one GPU, ComfyUI and Ollama, from the published image with nothing to clone or
  build (#118). Broker and agent share the host's network and listen on 127.0.0.1; the GPU is requested with
  `deploy.resources` rather than `runtime: nvidia`, so it also works where the runtime is not registered. The README
  leads with it, for Linux and macOS and in PowerShell for Windows, and says who iris is for and which platforms it
  runs on (#115). The quickstart downloads its files from `main`, the latest release, so they match the `latest` image
  they pull; the README's other links go to `dev`.
- Operators can add, change and remove services and nodes over the API (`/operator/…`, ADR-0015), kept in the state
  directory beside registrations; the config file still wins. `POST /operator/probe` says whether the broker reaches an
  address and, for the step that fails, what to try (firewall rules per OS, loopback binds, container networking).
  These routes need the new operator token, `IRIS_OPERATOR_TOKEN`, which callers never hold; a standalone broker
  generates it (`argus-iris token --operator`). `/health` gains `operator_token`.
- `docs/compatibility.md`: platforms, several GPUs on one host (one agent, a node per `gpu` index), Docker, Podman and
  processes outside containers, vLLM / llama.cpp / LM Studio through `adapter: external`, and taking a lease over plain
  HTTP without the argus-cortex client (#119). `docs/operating.md` gains a Troubleshooting section: unreachable agents,
  `nvml_error`, `docker_error`, services down, unattributed VRAM, closed write routes, an ignored `broker.env`, a
  root-owned `iris-state` volume and refused announcements (#120).

- Dashboard first run and modes (#116, #117).
  - A broker with no nodes says so and links to **Connect → Add a GPU host**, instead of waiting for a first poll
    that never comes.
  - A report-only broker shows a `report-only` chip and no warm or evict buttons.
  - A node's agent problems are worded as what to check, with a link to Troubleshooting: unreachable, no NVIDIA
    driver, no Docker. The raw error is kept below.
  - Empty rows say what would appear there.
  - **Suite** is marked optional, and **Connect** leads with adding ComfyUI, Ollama or another service in `iris.yaml`.
  - The agent's snapshot carries `docker_error`, and `/nodes` carries `nvml_error` and `docker_error` beside `error`.
  - The token handling moved to `ui/token.js` (`getToken`, `askToken`, `authedFetch`, `onTokenChange`,
    `setBrokerToken`) for every view that writes, with a caller and an operator kind, each in its own session
    storage. With `/health`'s `caller_token` (#136) false, the dashboard says it is read-only and hides warm, evict and
    forget.
- Dashboard phone pass (#121). On a touch screen every button and tab is at least 44px tall, the small table buttons
  included. The VRAM legend prints each block's size, which a touch screen could not reach in a block a few pixels
  wide. The leases column `Held` is now `Duration`: for a queued lease it is how long it has waited.
- A standalone broker can generate its own caller token (ADR-0014). With `IRIS_GENERATE_CALLER_TOKEN=1` and no token
  set, it writes one to `<state_dir>/caller-token` (mode 600) on first start; `argus-iris token` prints it. `/health`
  gains `caller_token` (whether one is set, never the value).
- `docs/adr/`: architecture decision records (cortex ADR-0001's MADR format), with an index, cortex's template and ten
  records backfilled from `CLAUDE.md`, `DESIGN.md` and merged PRs, accepted (#83).
- Property-based tests (Hypothesis, #110) for the eviction plan, the fit arithmetic, the queue's order, the policy
  schedules (`Cron` compared with croniter, `parse_duration`) and the procfs readers, and a model-based test of the
  lease lifecycle. `HYPOTHESIS_PROFILE=deep` runs thousands of examples; CI runs a fixed set. `hypothesis` and
  `croniter` are dev dependencies only.

### Changed

- The standalone compose file generates the caller and operator tokens (`IRIS_GENERATE_CALLER_TOKEN: "1"`, ADR-0014)
  in its `iris-state` volume, instead of commented-out lines for a `broker.env`. The quickstart says how to read them
  (`docker compose exec broker argus-iris token`, `--operator`) and that `down -v` makes new ones. Settings such as
  `IRIS_BIND` go in compose's own `.env`; no token goes through an `env_file` (ADR-0011).
- The package description and `argus-iris --help` no longer say iris is only for the Argus suite (#118).
- ADR-0012 (an announced node keeps its agent URL until an operator forgets it) is accepted (#131).
- `/registry` shows a node's last refused announcement (`refused`: the URL it came from, when, and how many), so a
  host whose address changed is seen as the cause of its lapse without reading the logs (#131).
- **Breaking for hand-run brokers.** The broker's tokens no longer reach it through its container environment or the
  suite file (ADR-0011, audit packs `pack-argus-iris-197a605726`, `pack-argus-iris-615931fc82`).
  `deploy/broker.compose.yaml` passes no `ARGUS_GPU_BROKER_TOKEN`, `IRIS_AGENT_TOKEN`, `ARGUS_ADMIN_TOKEN` or
  `RAG_CHAT_API_KEY` (`docker inspect` showed them), and mounts `${IRIS_SECRETS_DIR:-/etc/argus/iris}` instead of all of
  `/etc/argus`, with `ARGUS_ENV_FILE=/etc/argus/iris/broker.env`. Before upgrading a hand-run broker, move its tokens
  from `deploy/.env` or the suite file into that file (root, group 8120, mode 640; `docs/operating.md` "Tokens"), or it
  starts with every token route closed. Octopus's deploy step writes the file from the same variables, and a changed
  token now restarts the broker.
- CI calls argus-ci at its `v1.0.0` release, pinned by commit SHA, instead of the moving `@v1` tag; Dependabot proposes each later argus-ci release as a PR.
- The image runs as `iris` (uid 8120, group `argus`, gid 8120) instead of root. The broker's state directory
  `/var/lib/argus-iris` belongs to it, so a new `iris-state` volume is writable; an existing one is root-owned and needs
  `docker run --rm -v argus-iris_iris-state:/s busybox chown -R 8120:8120 /s` once (the staging broker's
  `argus-iris-staging_iris-staging-state` likewise), or the broker logs `registrations_not_saved`. The agent keeps root
  (`user: root` in `deploy/agent.compose.yaml`): it needs the Docker socket.
- Requires argus-cortex 0.19 (`>=0.19,<0.20`).
- The local `models.utcnow()` is gone: iris uses argus-cortex's `utc_now()`, the same aware-UTC `datetime` (#86).
- An announced node whose agent has not renewed within `registration_ttl_s` is lapsed: its registered services get no
  tenant admin token until the agent announces again. `/registry` nodes carry `lapsed`.
- **Breaking for brokers without `ARGUS_GPU_BROKER_TOKEN`.** The lease routes (`POST /leases`, heartbeat, release)
  and `POST`/`DELETE /tenants` need the caller token and answer 403 while it is unset on the broker; before, they were
  open to anyone who reached :8120 (ADR-0013, pack `pack-argus-iris-b306dbd513`). Set the token on the broker and on
  every caller (`ARGUS_GPU_BROKER_TOKEN`). cortex's client raises `BrokerError` on the 403 instead of falling back.
  The report-only staging broker, which holds no tokens, now refuses leases and registrations too.
- **Operators:** an announced node keeps its agent URL even once it has lapsed (ADR-0012, pack
  `pack-argus-iris-d6b1359fff`). An announcement at another URL is a 409 until `DELETE /nodes/{name}` (caller token)
  forgets the node. Before, any host holding the shared agent token could take over a lapsed node's name, and with it
  the node's services and their tenants' admin tokens. A host whose address really changed needs that `DELETE` first.
- CI runs argus-ci's suite rules (`suite-rules.yml` at v1.1.0). The 7 violations already on `dev` are in
  `.suite-rules-baseline.json`, which may only shrink.
- CI calls argus-ci at its `v1.2.0` release (python-ci and suite-rules). The baseline records the catalogue's two new
  rules (`cortex-fs-copy`, `data-path-join`); neither has a hit here.
- The image pins `python:3.11-slim` and uv (0.13.9) by digest (`PYTHON_IMAGE`, `UV_IMAGE` build args), and the
  workflows pin every third-party action to a commit SHA. CI's `dh-shared` job runs the vendored checker only if its
  sha256 matches `DH_SHARED_CHECKER_SHA256` in `ci.yml`; nothing fetched at run time is executed.
- CI's token is read-only (`contents: read`) and `dh-shared` keeps no checkout credentials. In the release workflow
  only the two PyPI publish jobs get `id-token: write`, and a pre-release tag (`v1.5.0-rc1`) no longer moves the
  image's `latest`.
- The agent checks its allowlist inside `Agent.act`, next to the Docker call, not only in the HTTP route.
- A tenant's resident can no longer be placed on a container another tenant registered from (its
  `X-Argus-Container-Id`); the placement says whose it is. `DELETE /tenants/{t}` with an unknown container id is a
  404 and changes nothing.
- Package metadata: Trove `Topic ::` classifiers, so PyPI lists the package under its subject. They reach PyPI with the next release.

### Fixed

- Operator entries (release review of #144):
  - An operator service on an announced node now survives a broker restart.
  - An operator node may no longer take an announced node's name. That returns 409, as an announcement may not
    move a held node (ADR-0012).
  - The agent token goes to an operator node only after an agent holding it has announced from that node's URL. Until
    then, container actions there are refused with what to do (ADR-0015).
  - Forgetting an announced node that operator services still use is refused (409).
  - A node whose agent URL changes forgets the old machine's peaks and stops.
  - The probe fails a malformed URL at the parse step instead of answering 500, and counts a redirect as a failure,
    since iris follows none.
  - Editing a service or node in **Manage** keeps a base URL's path and leaves out the scheme's default port.
  - A token file that is not text is refused instead of stopping the broker at start.

- Admission's eviction bookkeeping: a plan cut short (its lease left the queue, or the task was cancelled) no longer
  counts residents it never reached as confirmed evictions; an evict callback that raises no longer leaves its lease
  skipped by every pass until it expires; and a resume of a queued lease drops that lease's eviction plan. Packs
  `pack-argus-iris-12f516825e`, `pack-argus-iris-8537bcf162`, `pack-argus-iris-d4bda3475c`.
- A forgotten node's residents leave no peaks, residuals, over-`warm_mb` warnings or pending rewarms behind, so a host
  announced again under that name starts from a clean ledger (pack `pack-argus-iris-466b26b7ce`).
- A lease for a model that is being evicted for a queued lease is no longer admitted as if the model were loaded: its
  weights count towards what it needs until the eviction ends, so it waits behind that lease instead of taking the
  memory being freed for it. Found in review of the lease lifecycle model (#111).
- A queued lease whose deadline passed between two ticks is refused when the queue is next served, not granted: the
  deadline was only checked by `tick()`, so a request, release or finished eviction in that second could grant it
  late. Found by the lease lifecycle model (#110).
- A retried `request_id` is still answered with its lease after another lease record carrying the same `request_id`
  (a `resume` of a lease the broker had forgotten) is pruned; pruning that record used to drop the newer lease's
  entry, so the retry made a second lease (#110).
- The agent's procfs readers no longer raise on a file they cannot parse, which failed the whole poll: a figure
  written in digits `int()` refuses, a file that is not UTF-8, or a cgroup path the OS cannot open now read as "no
  figure". A cgroup path with a `..` step anywhere (not only at its start) is unusable, and `read_anon_mb` reads
  nothing for one (#110).
- A tenant renewal without `X-Argus-Admin-Token` no longer erases the admin token an earlier registration stored.
- An evictor that finishes at once no longer makes the queue re-admit leases it just granted (a running grant was
  stamped "waiting for ... MB"); a long poll that times out no longer leaves its waiter behind.
- The agent retries a `/proc/<pid>/cgroup` read that failed instead of leaving that process unattributed for good.
- Evicting on a node forgotten mid-action answers 404 (`Broker.refresh` raises `UnknownNode`) instead of a `KeyError`.
- A ComfyUI body of the wrong shape, or an external service URL httpx rejects (`InvalidURL`), is read as unreachable
  instead of failing the whole poll round for every node.
- An eviction of a resident with no measured footprint (0 MB) is never "confirmed" on free memory merely holding.
- An NVML sampling failure no longer empties the agent's container and cgroup caches.
- `tests/test_image.py` reads continued Dockerfile lines, `FROM --platform=...`, `$VAR` args and `COPY --chown ...
  --from=`, treats a service with no `user` as its image's user, and sees a socket exposed through `/run` or `/var/run`.
- Octopus deploys no longer finish "with warnings" on a host where the broker and the agent share a compose project: compose reported each as the other's orphan.
- A directory entry recreated at another address (published port or `argus.health` path) no longer keeps the old address's health: it is ranked as unread and probed on the next round instead of a whole `directory_health_s` later.
- The dashboard clears the summary card and GPU count when the registry forgets the last node.
- iris can pin, extend and unload an embedding-only Ollama model: Ollama refuses `/api/generate` for one with 400, so
  its keep_alive now goes through `/api/embed` with an empty input.
- A malformed `/api/tags` body no longer drops an Ollama service whose `/api/ps` answered: its model list reads as
  unknown.
- The service directory reads a 503 as `starting` even when its body says `ok`.

### Removed

- `LENS_ADMIN_TOKEN` (`deploy/.env.example`, the broker compose file, the Octopus deploy step) and the example config's
  `lens` service: argus-lens 0.16 registers itself and sends its own admin token. Its policy example matches the
  registered resident, `lens-captioner`. A broker whose own config still lists lens with `token_env: LENS_ADMIN_TOKEN`
  must take the token from the suite file, or drop the entry once lens 0.16 runs.
- `ECHO_ADMIN_TOKEN` (`deploy/.env.example`, the broker compose file, the Octopus deploy step) and the example config's
  argus-echo services (#80): echo's engines register themselves with their own admin token, XTTS on two nodes as
  `xtts-<node>`, both answering target `xtts`. The example policy matches `rtx4060/xtts-rtx4060`. A broker whose own
  config still lists echo with `token_env: ECHO_ADMIN_TOKEN` needs the token in the suite file, or the entries dropped
  once its engines register (`ARGUS_GPU_BROKER_URL` set on them). `ARGUS_ADMIN_TOKEN` stays for configured services.

## [0.2.4] - 2026-11-28

Deployment tooling only: the package code is the same as 0.2.3.

### Added

- **Octopus runbooks** (#65) as OCL in [.octopus/project/runbooks/](.octopus/project/runbooks/): evict resident, warm service, restart agent and an hourly health check (scheduled by Terraform).

### Changed

- The Octopus broker deploy no longer restarts the broker when the rendered config and policy are byte for byte the deployed ones; compose then recreates it only for a new image or environment.

### Fixed

- Octopus steps call the deploy scripts through `bash`: the package Octopus builds from a GitHub tag drops the execute bits (GitHub's own archive has them), so the scripts were not executable on the target.
- Docker's pull and start progress no longer goes to stderr, where Octopus marked healthy steps as finished with warnings.

## [0.2.3] - 2026-11-27

### Added

- **Octopus Deploy** (#65). [.octopus/](.octopus/README.md) has the scripts each step and runbook runs, and Terraform for the Octopus space: environments, lifecycle, feeds and project. Staging is a report-only broker on `:8121` ([deploy/broker.staging.compose.yaml](deploy/broker.staging.compose.yaml)).
- `argus-iris check` validates a config and policy without starting anything, and says whether the change needs approval: any difference from the deployed config or policy as the broker reads them.
- `IRIS_REPORT_ONLY=1`: the broker reports and never acts, whatever its config and policy say; the manual warm and evict routes answer 403. `/health` shows `report_only`.

### Fixed

- Without the `cli` extra, the `argus-iris` command says what to install instead of failing with a `typer` import traceback.

## [0.2.2] - 2026-11-25

Documentation only: the code is the same as 0.2.1.

### Changed

- README links the [guided demo](https://iris.dragonhound.dev), and its links work on PyPI.

## [0.2.1] - 2026-11-25

### Added

- **Self-registration** (#47). A service registers its `gpu-tenant.yaml`; its address comes from the node agents' container inventory, never from the caller. Agents can announce their own node.
- **Service directory** (#49). Containers labelled `argus.peer` are listed with their health: `/directory`, peer lookup, Prometheus service discovery and a dashboard view.
- **Suite settings and service health** (#51). Tokens can come from the suite file, and `/health` on the broker and agent is argus-cortex's `ServiceHealth`.
- **Pin restore** (#37). A pinned model that drops out is loaded again when no lease is active on the node and there is room.
- **Crowded-out reporting and `serves`** (#41). A service that nothing can make room for is flagged, and one lease target can have a service on several nodes.
- **External services** (#30). Read for up/down, and optionally stopped to free VRAM and started again.
- **Memory accounting.** A tenant's own GPU memory counts toward its own leases (#38), the broker fills in peaks clients can't report (#44), and room is judged by the larger of `warm_mb` and the observed peak (#45).
- `SECURITY.md` and `docs/operating.md`; a rewritten README (#56).

### Changed

- **Ports bind to localhost by default** (#56). Set `HOST_IP` (compose), `IRIS_HOST` or `IRIS_AGENT_HOST` to the host's LAN address. A multi-host install that relied on `0.0.0.0` must set it.
- **The image is multi-stage** (#56): no git history and no build context in it. `.dockerignore` now excludes env files and live config at any depth.
- Ollama placement skips hosts that lack the model and spreads concurrent leases (#26).
- Needs argus-cortex 0.16.1 (`>=0.16.1,<0.17`).

### Fixed

- Ollama keep-alive calls send the context the model was loaded with (#31), and model names compare case-insensitively (#28).
- A model loaded during an unload is no longer written off as the service's floor (#33).
- The directory probes the broker's own container on loopback (#54).
- Audit findings in the agent, broker and dashboard (#46, #55).

## [0.2.0] - 2026-11-24 [YANKED]

Tagged on the wrong commit: the same code as 0.1.0. Use 0.2.1.

## [0.1.0] - 2026-11-20

First release: node agents, leases and admission, eviction confirmed by NVML, residency policy, stall watchdog and dashboard.
