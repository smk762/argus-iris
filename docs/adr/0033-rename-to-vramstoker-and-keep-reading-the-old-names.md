---
status: accepted
date: 2026-12-25
deciders: [smk762]
supersedes: []
superseded-by: []
amends: [16, 18]  # /health's `service` value is part of the read surface; the broker is advertised under two types
tags: [naming, compatibility, deployment, wire]
---

# 0033. Rename argus-iris to vramstoker, and keep reading the old names

## Context and problem

The project was named argus-iris: one package of the Argus suite, called iris after the Stargate's. Before its public
launch the name had two problems. "Iris" is crowded in search (a flower, a dataset, cameras, several products), so a
person who hears of the project cannot find it. And the `argus-` prefix says "part of a suite" about something that
runs alone on one machine with one GPU.

The new name is **vramstoker**: it contains the word its users search for, and nothing else uses it.

The old name is in everything an install touches: the image, the package, the command, 66 environment variables, the
config file's name, container and volume names, host paths, metric names, a container label and a zeroconf type.
The project has been public since 0.2.1, so there are brokers, agents, a Home Assistant integration and dashboards
that use those names.

## Decision drivers

- A public launch should happen under one name, used everywhere a newcomer looks.
- An install that nobody edits must keep working, and keep getting releases.
- A broker and an agent may run different releases for a while.
- The old names should be removable later by deleting code in one place.

## Considered options

1. **Rename everything, and keep reading the old names for now.** Chosen.
2. **Rename everything, with no compatibility.** Rejected: every broker, agent, the Home Assistant add-on and the
   demo would have to be reconfigured in the same hour they upgraded, and a dashboard would lose its history's names.
3. **Rename only what the public sees** (package, image, command, docs) and keep `IRIS_*`, the metrics and the paths.
   Rejected: the docs would describe vramstoker in terms of `IRIS_*` settings for good.

## Decision

- The project, package, module, command, image, config file, environment variables, metrics, label, zeroconf type,
  container names, paths and service directory names are `vramstoker` (`VRAMSTOKER_*`, `vramstoker_*`,
  `vramstoker.manage`, `_vramstoker._tcp`). [docs/upgrading-from-argus-iris.md](../upgrading-from-argus-iris.md) has
  the table.
- **The old names are still read**, and all of them are named in `src/vramstoker/legacy.py`:
  - `IRIS_X` is copied to `VRAMSTOKER_X` when the package is imported, where the new one is unset or blank. The new
    name wins. `serve` also takes an `IRIS_*` token name from `broker.env` where the new name got nothing.
  - The command is also installed as `argus-iris`.
  - `argus.iris.manage` opts a container in wherever the default label key is in use.
  - Each `vramstoker_*` metric is also served as `iris_*`, unless `VRAMSTOKER_LEGACY_METRICS=0`.
  - The broker is advertised as `_argus-iris._tcp` as well, with the same records.
  - The image creates `/var/lib/argus-iris`, and each release is also pushed as `ghcr.io/smk762/argus-iris`.
- **Two wire values keep the old name**, and are not part of the compatibility that will be removed:
  - `/health` reports `"service": "argus-iris"`. Clients check it before trusting the reply, so it belongs to read
    surface 1 (ADR-0016) and changes only with a major.
  - The agent read token is derived with the label `argus-iris:agent-read:v1` (ADR-0024). A broker and an agent on
    different releases must derive the same token.
- **The deploy scripts and the installer move an existing host over** instead of starting a second, empty broker:
  they keep its directory and token files, rename `iris.yaml`, copy the state volume to the new project's and replace
  the old containers. The old volume is never deleted.
- The Octopus project in `.octopus/` keeps its names. They are state in an Octopus instance, and the scripts read the
  `IRIS_*` variables it exports.
- The suite's files that argus-cortex owns keep their names: `ARGUS_GPU_BROKER_*`, `ARGUS_ADMIN_TOKEN`,
  `ARGUS_ENV_FILE`, the `argus.peer` labels and the `argus` group in the image.
- The old names are removed in a later release, announced in the changelog one release before.

## Consequences

- Good: one name everywhere a newcomer looks, and "VRAM" in it.
- Good: an untouched install runs the new release, and says at start which old names it was given.
- Bad: two names for everything until the old ones go. A scrape is twice the size until `VRAMSTOKER_LEGACY_METRICS=0`.
- Bad: `/health` says `argus-iris` under a project called vramstoker, until a read surface major.
- Bad: no `argus_iris` import alias. Code that imported the broker's own modules must change. Lease clients import
  `argus_cortex.gpu` and are unaffected.
- Bad: releases from before the rename exist only under the old image name, so the new installer cannot join an
  agent to an older broker.
- The copied brand files (`ui/brand/`) and the links to dragonhound.dev keep the old name until argus-cortex and the
  site are updated.
- Earlier ADRs and the changelog's history keep the names they were written with. `docs/adr/README.md` says how to
  read them.

## When to revisit

When the Home Assistant integration accepts either `service` value and has been out for a release: flip `/health`
with read surface 2. When no supported install reads an old name: delete `legacy.py`, the second image name and the
second zeroconf type.

## Sources

- `src/vramstoker/legacy.py`, `tests/test_legacy_names.py`, `scripts/deploy/lib.sh`, `deploy/standalone/install.sh`.
- ADR-0016 (the read surface), ADR-0018 (zeroconf), ADR-0024 (the agent read token).
