---
status: accepted
date: 2026-12-13
deciders: [smk762]
supersedes: []
superseded-by: []
amended-by: [19]
tags: [security, auth, configuration, dashboard]
---

# 0015. Operators add services and nodes from the dashboard, with a token callers never hold

## Context and problem

Every service and GPU host vramstoker knows came from the config file, a tenant's registration (ADR-0008) or an agent's
announcement. Changing the file means editing YAML on the broker's host and restarting it. A one-machine install, or
an operator adding a service outside the suite (an Ollama on another PC, a ComfyUI at a LAN address), should be able
to do it from the dashboard, test it reaches, and learn what is in the way when it does not (smk762, 2026-12-13).

Two things make that dangerous. An entry names a host vramstoker then calls, and vramstoker sends the service's token there. A
probe makes the broker connect where it is told. The caller token cannot guard either: every service that takes leases
holds it, so any of them could point vramstoker, and the tokens it sends, at a host of its choosing, or probe the network
from the broker's host. ADR-0008 already keeps a registration from naming its own host for the same reason.

## Decision drivers

- Config from the dashboard, with "actionable feedback to overcome firewalls etc depending on system" (smk762).
- A service holding the caller token must not gain control of vramstoker's configuration.
- An entry must not be able to send an existing secret (the agent token, another service's `token_env`) to a new host.
- The config file stays the reviewed base: Octopus renders it for production (ADR-0010).

## Considered options

1. **An overlay in the state directory, behind a separate operator token.** Chosen (smk762, 2026-12-13).
2. **The caller token for everything until logins exist.** Rejected: any service could edit vramstoker and probe the LAN.
3. **Logins and API keys first.** Deferred: the follow-up. The operator token is its first credential.
4. **The dashboard rewrites the YAML file.** Rejected: comments are lost, and production's rendered file would be
   overwritten.

## Decision

- `/operator` routes (`GET /operator`, `PUT`/`DELETE /operator/nodes/{name}`, `PUT`/`DELETE
  /operator/services/{id}`, `POST /operator/probe`) need `VRAMSTOKER_OPERATOR_TOKEN` (`operator_token_env`). They are closed
  (403) while it is unset, and the caller token is a 401 there. A standalone broker generates it beside the caller
  token (ADR-0014); `vramstoker token --operator` prints it.
- Operator entries live in `<state_dir>/registrations.json` (mode 600) under `operator`, and count as configured,
  after the file's (`Registry.configured`, `configured_nodes`). The file wins on id and name. Operator entries outrank
  registrations and announcements, as the file does. `GET /config` shows only the file.
- An operator service (`OperatorService`) takes its token as a value, never shown back. `token_env` is refused.
  `base_url` must be http(s) with a host and no credentials.
- `POST /operator/probe` (`broker/probe.py`) resolves the name, opens a TCP connection and sends one GET. It follows no
  redirect and returns no body. For the step that fails, it says what to try: firewall rules for ufw, firewalld,
  Windows and macOS with the broker's own address filled in, a loopback bind (`OLLAMA_HOST=0.0.0.0`), a container's
  loopback or missing `/etc/hosts`, a missing route, a token or a wrong health path. It links the troubleshooting docs.

## Consequences

- Good: services and hosts can be added, tested and removed without editing files or restarting.
- Good: a leaked caller token cannot redirect vramstoker.
- Bad: one more secret. Production needs `VRAMSTOKER_OPERATOR_TOKEN` in its broker file and the Octopus prelude before the
  routes open there; until then they are closed.
- Bad: one shared operator credential, unattributed, until logins land.
- Bad: a node added here gets no container actions (warm by start, evict by stop) until its agent, holding the agent
  token, announces itself from the node's own URL (`VRAMSTOKER_AGENT_NODE` and `VRAMSTOKER_BROKER_URL`). Until then vramstoker sends it
  no agent token, so an entry cannot send that secret to a host of its choosing. For the same reason, an operator
  node may not take a name an agent announced (409), as an announcement may not move a held node (ADR-0012).
  Amended by ADR-0019: when the broker generated the agent token itself, `POST /operator/pairing` returns it to the
  operator token, so the operator token no longer keeps that token from the operator. An operator entry is still sent
  no agent token, and a token from the environment or a broker-only file (ADR-0011) is never returned.

## When to revisit

When the management interface adds logins and per-user API keys.

## Sources

- ADR-0008, ADR-0010, ADR-0011, ADR-0013, ADR-0014.
- `src/vramstoker/broker/registry.py`, `src/vramstoker/broker/probe.py`, `tests/test_operator.py`.
