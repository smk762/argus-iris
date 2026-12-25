# CLAUDE.md — vramstoker

Guidance for AI agents working in this repo. Human-facing usage lives in [README.md](README.md); this file holds only what no check catches. What a test enforces is in [INVARIANTS.md](INVARIANTS.md); how a module works is in its docstring.

## What this is

VRAM-aware GPU lease broker for homelabs and small GPU fleets: priorities, schedules, keepalive and idle-kill across NVIDIA cards, standalone or in the Argus suite

Named argus-iris until ADR-0033; `.octopus/project`, `.octopus/terraform`, `ui/brand/`, the accepted ADRs and the
changelog's history keep that name on purpose.

It decides whether a GPU job may start now, on which node, and what must be unloaded first. It does not run the work. **[DESIGN.md](DESIGN.md) is the plan the first releases build to; read it before changing anything.** The decisions behind its rules are
[docs/adr/](docs/adr/README.md): a change that makes or reverses one cites or adds an ADR (cortex ADR-0001). The client (`BrokerCoordinator`) and the lease and tenant-manifest wire models live in argus-cortex's `gpu` module, so callers and broker share one definition.

## Argus suite
<!-- argus-suite: keep this block; argus-ci checks for it -->
This repo is part of the Argus suite. The suite map below lists every sibling and what it owns; check it before
building something a sibling may already do. **A release that changes this repo's Kind or Port, or what it owns in
SUITE.md's "Need it? Use it", updates argus-cortex's SUITE.md** (a PR to argus-cortex in the same release), as
SUITE.md's own "Keep it current" says. Other releases leave it alone.

@../argus-core/SUITE.md

Not checked out? Read https://github.com/smk762/argus-cortex/blob/dev/SUITE.md

## Layout

`src/vramstoker/` — the package. Each module's docstring says how it works; this is the map. Rollout step 3: leases,
placement and admission (`admission: observe` grants everything and records `fits`; `enforce` queues, spills and
evicts). Step 4's residency policy (`policy.py`, `residency.py`) is report-only per rule until `enforce: true`.

- `models.py` — agent snapshot and broker read models. Lease and tenant-manifest models come from
  `argus_cortex.gpu_wire`, directory models from `argus_cortex.service`.
- `read_surface.py` — the routes and fields outside clients rely on (ADR-0016), versioned as
  `wire.read_surface_version`; `read-surface-schema.json` is its committed schema (`make schema`). A change to
  `NodeState`, `Resident` or `LeaseRecord` changes it: additive is a minor, anything else a major.
- `agent/` — `vramstoker-agent` (`[agent]` extra, `vramstoker agent`, :9110): NVML sampling, idle tracking, cgroup
  mapping, a minimal Docker client, and the allowlisted container actions.
- `broker/` — `config.py`, `adapters/` (read-only), `state.py` (`Broker`), `leases.py` (`LeaseBook`), `policy.py`,
  `residency.py`, `resident_facts.py` (what residency and the actions both read), `actions.py` (warm/evict),
  `registry.py` (self-registration), `directory.py` (service directory), `caller_token.py` (a standalone broker's
  generated caller and operator tokens, ADR-0014, and the agent token made for a pairing command, ADR-0019), `probe.py` (can the broker reach an address, and what to try;
  ADR-0015), `advertise.py` (zeroconf, `VRAMSTOKER_ZEROCONF`, the `[zeroconf]` extra; ADR-0018). Operator-added services and nodes live in `registry.py` (ADR-0015).
- `bench.py` — the benchmark (`vramstoker bench`, `POST /bench`, the dashboard's Benchmark tab; ADR-0032). It is a
  lease client and must stay one: no service call that a granted lease does not cover.
- `declared.py` — every variable the package reads, as cortex `Setting`s; `.env.example` is generated from it. Read a
  setting through it, never `os.environ`. The names stay `VRAMSTOKER_*` (ADR-0033, not cortex ADR-0010's prefix), and
  only the process environment is read, never the suite file (ADR-0011, ADR-0029).
- `token_file.py` (a file holding one token, mode 600: the broker's generated ones and the agent's, ADR-0029), `guards.py` (Host check, body cap; ADR-0023) and `agent_read.py` (the derived `/snapshot` token; ADR-0024), shared by broker and agent.
- `legacy.py` — every name the project had as argus-iris that is still read (ADR-0033): `IRIS_*` variables, the
  `argus-iris` command, the old label, metric names and zeroconf type. **A new setting gets no old name.** `/health`'s
  `service` stays `argus-iris` (read surface 1; the Home Assistant integration checks it) and so does the label in
  `agent_read.py`: neither is compatibility to clean up.
- `server/app.py` — the broker API (`[server]` extra, `vramstoker serve`, :8120).
- `ui/` — the dashboard at `/ui/`: plain HTML and ES modules, no build step, shipped in the wheel. It is a thin
  client over the broker's routes and never computes what the broker decides. `brand/` (from argus-cortex
  `brand/packages/iris`) and `vendor/dh/` (`dh-tokens.css`, `dh-theme.js` from dh-shared 1.2.8 via argus-sightline)
  are copies: **never edit them**, re-copy from a newer sync. CI job `dh-shared` runs the vendored
  `sync-shared.mjs --check` only if its sha256 matches `DH_SHARED_CHECKER_SHA256` in ci.yml, so a re-sync updates
  that too. CI job `brand` checks `brand/` the same way (`.brand.json`, `make brand`, `make brand-sync CORTEX=…`).
  Colours come from `--dh-*` tokens only.
- `cli.py` — `vramstoker` (`serve`, `agent`, `bench`, `check`, `token`, `agent-token`, `version`).
- `scripts/deploy/` — render config, deploy broker or agent, verify. Plain env only, so they run by hand.
- `.octopus/` — Octopus Deploy (#65), optional: vramstoker must never need it. Its steps call `scripts/deploy/` (the step's
  inline prelude exports the variables), `runbooks/` (plain env too), `terraform/` (the Octopus space), `project/`
  (Config as Code OCL, written by Octopus).
  `vramstoker check` validates config and policy and lists what needs approval; `VRAMSTOKER_REPORT_ONLY`
  (`config.report_only`) unenforces every rule, forces observe and refuses manual warm/evict (403), for the staging
  broker (`deploy/broker.staging.compose.yaml`). `VRAMSTOKER_INGRESS` (`config.ingress()`, ADR-0017) is for the Home
  Assistant add-on only: same-host writes pass the write guard and the dashboard stops asking for tokens.
- `compose.yaml` includes `deploy/broker.compose.yaml` and `deploy/agent.compose.yaml` with `deploy/.env` (project
  `vramstoker`); `deploy/` holds the example broker config and policy.

## Commands

```bash
make install   # uv venv + editable install with the "dev" extras
make test      # pytest --tb=short -q
make lint      # ruff check + format --check (pinned ruff 0.15.16)
make format    # ruff format + --fix
make schema     # regenerate read-surface-schema.json after a model change
make env-example # regenerate .env.example after a change to declared.py
make dh-shared # sync-shared.mjs --check: vendor/dh must match .dh-shared.json
make brand     # sync_brand.py --check: ui/brand must match .brand.json
make brand-sync CORTEX=../argus-cortex # re-copy brand/packages/iris and rewrite .brand.json
make ui-properties # Bombadil explores the dashboard on a seeded fake broker (tests/bombadil/), per broker mode
```

Run one test: `uv run --no-sync pytest tests/test_x.py::test_name -q`.

## Conventions & gotchas

- **Changed a dependency? `make lock`** re-pins `requirements-image.txt`, which is all the image installs.
- **Versioning is git-tag-derived** (`hatch-vcs`). Never hand-edit a version; `src/vramstoker/_version.py` is generated (gitignored). Tag `vX.Y.Z` to release.
- **Any endpoint that does something is a boundary.** There's no auth by default — treat reaching the port as host access. Gate state-changing routes behind the shared read-only / origin guards, and fence any caller-supplied path under a configured root.
- Wire schemas (if any) are checked in and verified in CI — regenerate and commit when the types change, don't let the committed copy drift.
- **Ports:** the broker is :8120 (argus-mask's a2f holds :8110); the agent is :9110.
- **The agent is root-equivalent** (Docker socket, `pid: host`). Its container actions stay behind its own token and
  allowlist (INVARIANTS.md); never let broker config or a POSTed manifest widen it.
- **Memory is MiB** everywhere (`*_mb`), times are aware UTC.
- **Don't 4xx for "busy"** on lease routes: cortex's client treats any 4xx other than 404 as a caller error. Busy is
  `queued` (ADR-0003).

## Branches

`dev` is the default branch and the base for every PR, as in the rest of the suite. Cut feature branches from
`origin/dev` and bring them up to date by merging `origin/dev`, never `main`. Never push work to `main` or open a PR
against it, except the release PR from `dev`: `main` must never be ahead of `dev`. A release fast-forwards `main` to a
`dev` commit that passed CI (`git push origin origin/dev:main`), then tags `vX.Y.Z` on it. If `main` is protected, the
release is a reviewed PR from `dev` into `main`; its merge commit is the one thing `main` may have that `dev` lacks
(same tree). Leave it there and don't merge `main` back into `dev`.

## CI / release

CI runs via the shared [`argus-ci`](https://github.com/smk762/argus-ci) reusable workflow. Release publishes to PyPI (OIDC trusted publishing) + GHCR on `v*` tags. Run `copier update` to pull template (CI/release/tooling) changes.
