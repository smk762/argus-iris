---
status: accepted
date: 2026-12-07
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [secrets, deployment, octopus]
---

# 0011. The broker reads its tokens from a broker-only file, never its container environment or the suite file

## Context and problem

The broker holds up to four secrets: the callers' token (`ARGUS_GPU_BROKER_TOKEN`), the token it sends the agents for
container actions (`VRAMSTOKER_AGENT_TOKEN`), and the admin tokens its config's `token_env` entries name (`ARGUS_ADMIN_TOKEN`,
`RAG_CHAT_API_KEY`). `deploy/broker.compose.yaml` got them two ways at once. Compose interpolated each from the host
environment into the container's environment, where `docker inspect` and the compose project show them, and it also
mounted all of `/etc/argus` read-only so `argus_cortex.settings` could fill blanks from the suite file
(cortex ADR-0009). The second gives the broker every suite secret, not just its own. The broker serves an HTTP API with
no auth by default (CLAUDE.md), so a compromise of it would expose every service's credentials. A diff audit raised
both (packs `pack-argus-iris-197a605726` and `pack-argus-iris-615931fc82`).

## Decision drivers

- Secrets in container metadata are readable by anyone with Docker access, and stay in it (pack `pack-argus-iris-197a605726`).
- Least privilege: the broker needs its own tokens, not the suite file's (pack `pack-argus-iris-615931fc82`).
- `argus_cortex.settings` already reads any file `ARGUS_ENV_FILE` names, under the same rules as the suite file: root-owned
  and group-readable (mode 640), or owned by the process (cortex ADR-0009). No code change is needed.
- The image runs as `vramstoker` (uid 8120) in group `argus` (gid 8120) since #90, so a root-owned, group-8120, mode-640
  file is readable by the broker and by no other local user.
- Production deploys through Octopus (ADR-0010), whose Tentacle runs as root on the broker host and already gets the
  four tokens as sensitive variables.

## Considered options

1. **A broker-only env file**, mounted as its own directory and named by `ARGUS_ENV_FILE`. Chosen.
2. **Docker secrets** (`secrets:` in compose). Compose secrets without Swarm are bind mounts of one file each, mounted
   with the host file's owner and mode, which is the same as option 1 with one mount per token and no
   `argus_cortex.settings` support.
3. **Keep the suite file and drop only the environment entries.** Fixes the first finding, not the second.

## Decision

- `deploy/broker.compose.yaml` passes no token in `environment:`. It mounts `${VRAMSTOKER_SECRETS_DIR:-/etc/vramstoker/secrets}`
  read-only at `/etc/vramstoker/secrets`, sets `ARGUS_ENV_FILE=/etc/vramstoker/secrets/broker.env` and keeps `group_add: ["8120"]`.
  It never mounts `/etc/argus` or a parent of the suite file.
- The file is `broker.env`: `NAME=value` lines, owned by root, group 8120, mode 640, in a directory of its own (mode
  750, group 8120).
- Octopus's deploy step (`scripts/deploy/deploy-broker.sh`) writes it for production under `$VRAMSTOKER_DEPLOY_ROOT/secrets`
  from the variables it already gets, by temporary file and rename, prints only the names, and unsets the token
  variables before any `docker` call. A changed file forces a recreate, since `vramstoker serve` copies the tokens in at
  start. The staging broker keeps `ARGUS_ENV_FILE=off` and gets no file (ADR-0010).
- `tests/test_broker_secrets.py` checks the compose file and the deploy script.

## Consequences

- Good: no token in `docker inspect` output or the compose project's environment, and a broker compromise exposes four
  tokens, not the suite file.
- Bad: a hand-run broker that kept its tokens in `deploy/.env` or the suite file starts with every token route closed
  until they are moved into `broker.env` (CHANGELOG, `docs/operating.md` "Tokens"). A token both the broker and other
  services use (`ARGUS_GPU_BROKER_TOKEN`) now lives in two files on the broker's host.
- Bad: rotating a token in the file needs a broker restart; the suite file did not promise more, since `serve` already
  copied tokens in at start.
- This departs from cortex ADR-0009's one suite file for every service. If other services follow, the convention
  belongs in a cortex ADR.

## When to revisit

When argus-cortex adopts a suite-wide per-service secrets convention, or when the broker gains auth on its own routes.

## Sources

- Audit packs `pack-argus-iris-197a605726` and `pack-argus-iris-615931fc82` (ai-code-auditor diff review of
  `deploy/broker.compose.yaml`).
- [cortex ADR-0009](https://github.com/smk762/argus-cortex/blob/dev/docs/adr/0009-containers-read-a-root-owned-group-readable-suite-file.md).
- smk762/vramstoker#90 (the image runs as `vramstoker`, uid 8120, group `argus`).
- [ADR-0010](0010-deploy-through-octopus-with-a-report-only-staging-broker.md), smk762/vramstoker#65.
- `src/vramstoker/cli.py` `serve` (copies the configured token names from the file at start).
