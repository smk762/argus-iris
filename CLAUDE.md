# CLAUDE.md — argus-iris

Guidance for AI agents working in this repo. Human-facing usage lives in [README.md](README.md); this file holds only what no check catches. What a test enforces is in [INVARIANTS.md](INVARIANTS.md); how a module works is in its docstring.

## What this is

VRAM-aware GPU lease broker for the Argus suite: priorities, schedules, keepalive and idle-kill across GPU nodes

It decides whether a GPU job may start now, on which node, and what must be unloaded first. It does not run the work. **[DESIGN.md](DESIGN.md) is the plan the first releases build to; read it before changing anything.** The decisions behind its rules are
[docs/adr/](docs/adr/README.md): a change that makes or reverses one cites or adds an ADR (cortex ADR-0001). The client (`BrokerCoordinator`) and the lease and tenant-manifest wire models live in argus-cortex's `gpu` module, so callers and broker share one definition.

## Argus suite
<!-- argus-suite: keep this block; argus-ci checks for it -->
This repo is part of the Argus suite. The suite map below lists every sibling and what it owns; check it before
building something a sibling may already do. **On every release, update this repo's row and capabilities in
argus-cortex's SUITE.md** (a PR to argus-cortex in the same release).

@../argus-core/SUITE.md

Not checked out? Read https://github.com/smk762/argus-cortex/blob/dev/SUITE.md

## Layout

`src/argus_iris/` — the package. Each module's docstring says how it works; this is the map. Rollout step 3: leases,
placement and admission (`admission: observe` grants everything and records `fits`; `enforce` queues, spills and
evicts). Step 4's residency policy (`policy.py`, `residency.py`) is report-only per rule until `enforce: true`.

- `models.py` — agent snapshot and broker read models. Lease and tenant-manifest models come from
  `argus_cortex.gpu_wire`, directory models from `argus_cortex.service`.
- `agent/` — `iris-agent` (`[agent]` extra, `argus-iris agent`, :9110): NVML sampling, idle tracking, cgroup
  mapping, a minimal Docker client, and the allowlisted container actions.
- `broker/` — `config.py`, `adapters/` (read-only), `state.py` (`Broker`), `leases.py` (`LeaseBook`), `policy.py`,
  `residency.py`, `resident_facts.py` (what residency and the actions both read), `actions.py` (warm/evict),
  `registry.py` (self-registration), `directory.py` (service directory).
- `server/app.py` — the broker API (`[server]` extra, `argus-iris serve`, :8120).
- `ui/` — the dashboard at `/ui/`: plain HTML and ES modules, no build step, shipped in the wheel. It is a thin
  client over the broker's routes and never computes what the broker decides. `brand/` (from argus-cortex
  `brand/packages/iris`) and `vendor/dh/` (`dh-tokens.css`, `dh-theme.js` from dh-shared 1.2.8 via argus-sightline)
  are copies: **never edit them**, re-copy from a newer sync; CI job `dh-shared` runs the vendored
  `sync-shared.mjs --check` only if its sha256 matches `DH_SHARED_CHECKER_SHA256` in ci.yml, so a re-sync updates
  that too. Colours come from `--dh-*` tokens only.
- `cli.py` — `argus-iris` (`serve`, `agent`, `check`, `version`).
- `.octopus/` — Octopus Deploy (#65): `scripts/` and `runbooks/` read plain env only (the step's inline prelude
  exports them), `terraform/` (the Octopus space), `project/` (Config as Code OCL, written by Octopus).
  `argus-iris check` validates config and policy and lists what needs approval; `IRIS_REPORT_ONLY`
  (`config.report_only`) unenforces every rule, forces observe and refuses manual warm/evict (403), for the staging
  broker (`deploy/broker.staging.compose.yaml`).
- `compose.yaml` includes `deploy/broker.compose.yaml` and `deploy/agent.compose.yaml` with `deploy/.env` (project
  `argus-iris`); `deploy/` holds the example broker config and policy.

## Commands

```bash
make install   # uv venv + editable install with the "dev" extras
make test      # pytest --tb=short -q
make lint      # ruff check + format --check (pinned ruff 0.15.16)
make format    # ruff format + --fix
make dh-shared # sync-shared.mjs --check: vendor/dh must match .dh-shared.json
```

Run one test: `uv run --no-sync pytest tests/test_x.py::test_name -q`.

## Conventions & gotchas

- **Versioning is git-tag-derived** (`hatch-vcs`). Never hand-edit a version; `src/argus_iris/_version.py` is generated (gitignored). Tag `vX.Y.Z` to release.
- **Any endpoint that does something is a boundary.** There's no auth by default — treat reaching the port as host access. Gate state-changing routes behind the shared read-only / origin guards, and fence any caller-supplied path under a configured root.
- Wire schemas (if any) are checked in and verified in CI — regenerate and commit when the types change, don't let the committed copy drift.
- **Ports:** the broker is :8120 (argus-mask's a2f holds :8110); the agent is :9110.
- **The agent is root-equivalent** (Docker socket, `pid: host`). Its container actions stay behind its own token and
  allowlist (INVARIANTS.md); never let broker config or a POSTed manifest widen it.
- **Memory is MiB** everywhere (`*_mb`), times are aware UTC.
- **Don't 4xx for "busy"** on lease routes: cortex's client treats any 4xx other than 404 as a caller error. Busy is
  `queued` (ADR-0003).

## Must never happen (gaps)

No test fully covers these yet.

| Never | Enforced by |
|---|---|
| A 4xx for "busy" on a lease route | **Partial**: `tests/test_admission.py::test_without_an_evictor_a_lease_waits_instead_of_sticking_in_evicting` shows the lease book queues it, and `tests/test_leases.py::test_routes_and_auth` the route's 4xx set, but no route test posts a request that has to wait. |

## Branches

`dev` is the default branch and the base for every PR, as in the rest of the suite. Cut feature branches from
`origin/dev` and bring them up to date by merging `origin/dev`, never `main`. Never push work to `main` or open a PR
against it, except the release PR from `dev`: `main` must never be ahead of `dev`. A release fast-forwards `main` to a
`dev` commit that passed CI (`git push origin origin/dev:main`), then tags `vX.Y.Z` on it. If `main` is protected, the
release is a reviewed PR from `dev` into `main`; its merge commit is the one thing `main` may have that `dev` lacks
(same tree). Leave it there and don't merge `main` back into `dev`.

## CI / release

CI runs via the shared [`argus-ci`](https://github.com/smk762/argus-ci) reusable workflow. Release publishes to PyPI (OIDC trusted publishing) + GHCR on `v*` tags. Run `copier update` to pull template (CI/release/tooling) changes.
