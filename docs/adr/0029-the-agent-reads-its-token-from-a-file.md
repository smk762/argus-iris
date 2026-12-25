---
status: accepted
date: 2026-12-22
deciders: [smk762]
supersedes: []
superseded-by: []
amends: [19]  # the pairing command is two lines, and the agent's `docker inspect` no longer shows the token
tags: [security, secrets, agent, deployment]
---

# 0029. The agent reads its token from a file, never its container environment

## Context and problem

The agent token lets its holder start and stop the containers an agent allows, read its inventory and announce a node.
Every agent holds the same one. The agent took it only from `VRAMSTOKER_AGENT_TOKEN`, so the compose file, the installer and
the dashboard's pairing command all put it in the container's environment, where `docker inspect` shows it on every GPU
host, as does any support bundle or monitoring tool that collects container metadata. The broker stopped doing that in
ADR-0011. A diff audit raised the agent's half (`pack-argus-iris-3cc738e12a`).

## Decision drivers

- One shared token: what leaks on one GPU host works against all of them.
- The agent container runs as root with every capability dropped, so it reads a file only if root owns it or it is
  open to others.
- Joining a GPU machine must stay a paste, without `sudo` (ADR-0019), in bash, PowerShell and cmd.
- An agent run without a container, with the variable set, must keep working.

## Considered options

1. **A file holding only the token, named by `VRAMSTOKER_AGENT_TOKEN_FILE`.** Chosen.
2. **`ARGUS_ENV_FILE` and an env file, as the broker has.** Rejected: the agent has one secret and no use for the rest
   of the format, and a host that sets the variable for other services would hand the agent the suite file.
3. **Compose `env_file:`.** Rejected: its values end up in the container's environment, so `docker inspect` shows them.
4. **Docker secrets.** Without Swarm these are bind mounts of a file, which is option 1 with more to write.

## Decision

- The agent's token is `VRAMSTOKER_AGENT_TOKEN` if set, else the one in the file `VRAMSTOKER_AGENT_TOKEN_FILE` names, read once at
  start. The file must be a regular file owned by the agent's user with no access for anyone else (mode 600), the rule
  the broker's generated tokens already have (ADR-0014).
- With the file missing or refused, the agent logs why and runs without a token: it samples, and it neither acts nor
  announces itself, and its inventory stays on its own machine (ADR-0027).
- `deploy/agent.compose.yaml` passes no token. It mounts `${VRAMSTOKER_AGENT_SECRETS_DIR:-/etc/vramstoker-agent}` read-only
  and reads `token` there.
- `deploy-agent.sh` writes that file from the `VRAMSTOKER_AGENT_TOKEN` it is given, unsets the variable before any `docker`
  call, always recreates the agent, which reads the file only at start, and fails if the agent did not take it. It stops before replacing a
  running agent whose token would be lost: one that has it in its environment only, or an image that cannot read the file.
- `vramstoker agent-token` saves a token, given as an argument or on standard input, to the file. `install.sh agent` and
  the pairing command run it in a container that is removed at once, writing to a Docker volume that the agent mounts
  read-only. That needs no root on the host.

## Consequences

- Good: `docker inspect` on a running agent shows a path, not the token.
- Bad: a host run by hand from `deploy/.env` loses its token on upgrade until it is moved to the file. The agent's log
  and the changelog say so. `deploy-agent.sh`, and so Octopus, moves it by itself.
- Bad: `deploy-agent.sh` now needs root when it is given a token.
- Bad: the pairing command is two lines, and the token is still in the shell history of whoever pastes it. It is also on
  the first container's command line for the second that container exists. `install.sh` uses standard input for that step.
- Unchanged: whoever may use Docker on the host can still read the file through a container. This removes casual and
  collected exposure, not access from someone who is already root there.
- Bad: images up to 0.6.0 do not read the file, so these deploy files need a later release.
- A token file is read at start only, so a new token needs a restart.

## When to revisit

When agents get a credential each (ADR-0019), or argus-cortex adopts a suite-wide per-service secrets convention.

## Sources

- `pack-argus-iris-3cc738e12a`; ADR-0011, ADR-0014, ADR-0019, ADR-0027.
- `src/vramstoker/token_file.py`, `src/vramstoker/agent/app.py`, `tests/test_agent_token_file.py`.
