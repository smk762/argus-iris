# Changelog

Notable changes to `argus-iris`. Versions come from git tags via `hatch-vcs`.

## [Unreleased]

### Added

- `docs/adr/`: architecture decision records (cortex ADR-0001's MADR format), with an index, cortex's template and ten
  records backfilled from `CLAUDE.md`, `DESIGN.md` and merged PRs, accepted (#83).

### Changed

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
- `deploy/broker.compose.yaml` mounts the suite file (argus-cortex ADR-0009): the directory `/etc/argus`, read-only,
  with group 8120 (`argus`), replacing the commented-out file mount. The host file is `root:argus`, mode 640
  (`python -m argus_cortex.settings --container`); a host without it still starts.
- Requires argus-cortex 0.19 (`>=0.19,<0.20`).
- The local `models.utcnow()` is gone: iris uses argus-cortex's `utc_now()`, the same aware-UTC `datetime` (#86).
- An announced node whose agent has not renewed within `registration_ttl_s` is lapsed: its registered services get no
  tenant admin token until the agent announces again. `/registry` nodes carry `lapsed`.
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

### Fixed

- Octopus deploys no longer finish "with warnings" on a host where the broker and the agent share a compose project: compose reported each as the other's orphan.
- A directory entry recreated at another address (published port or `argus.health` path) no longer keeps the old address's health: it is ranked as unread and probed on the next round instead of a whole `directory_health_s` later.
- The dashboard clears the summary card and GPU count when the registry forgets the last node.
- iris can pin, extend and unload an embedding-only Ollama model: Ollama refuses `/api/generate` for one with 400, so
  its keep_alive now goes through `/api/embed` with an empty input.
- A malformed `/api/tags` body no longer drops an Ollama service whose `/api/ps` answered: its model list reads as
  unknown.
- The service directory reads a 503 as `starting` even when its body says `ok`.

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
