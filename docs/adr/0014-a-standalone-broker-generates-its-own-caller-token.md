---
status: accepted
date: 2026-12-13
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [security, auth, standalone, deployment]
---

# 0014. A standalone broker generates its own caller token, kept in its state volume

## Context and problem

Every route that changes something needs the caller token, and is closed while it is unset (ADR-0013). A production
broker reads the token from a broker-only file that must be root-owned, group 8120, mode 640 (ADR-0011). A standalone
install (one machine, `docker compose up`, nothing cloned) has no such file. Making one needs `sudo` and a particular
owner and mode, and cortex refuses a user's own file that anyone else could read. Without the token, a standalone broker
can show its dashboard but can take no lease, accept no registration, and warm or evict nothing.

## Decision drivers

- A standalone install should work after `docker compose up`, with no `sudo` step (smk762, 2026-12-13: "standalone
  needs to be able to configure env").
- The routes stay closed without a token (ADR-0013): generating one must not open anything to a caller that lacks it.
- Production keeps its explicit token file (ADR-0011), and the staging broker stays tokenless on purpose (ADR-0010).

## Considered options

1. **Generate on first start, opt-in, into the state volume.** With `VRAMSTOKER_GENERATE_CALLER_TOKEN=1` and no token set,
   the broker writes a random token to `<state_dir>/caller-token` (mode 600) and uses it. `vramstoker token` prints it.
   An optional `vramstoker.env` beside the compose file sets everything else.
2. **`vramstoker.env` only**, with the user writing the token in. Rejected as the default: a token the user must invent and
   paste is the step most likely to be skipped, leaving the routes closed.
3. **The ADR-0011 file with `sudo`** in the quickstart. Rejected: one more privileged step for a single-user machine,
   where anyone with Docker access is root anyway.

## Decision

`src/vramstoker/broker/caller_token.py` (`ensure_caller_token`, called by `create_app`) generates the token only when
`VRAMSTOKER_GENERATE_CALLER_TOKEN` is exactly `1`, the token's variable is unset or blank, and a state directory is set. A
token from the environment or an env file always wins and is never written. The file is created with `O_EXCL` and mode
600. A file that is not this user's, that others may read, that is a symlink, or that does not hold one token is
refused: the broker logs why and starts with the routes closed. The log names the file, never the value. `vramstoker
token` prints it. `/health` reports `caller_token: true|false`, never the value, so the dashboard can tell whether its
write buttons can work. ADR-0011 still governs the production compose, which does not set the opt-in.

## Consequences

- Good: a standalone broker accepts leases, registrations and manual actions from anyone given its token, with no
  privileged setup.
- Bad: the token sits in a Docker volume, readable by anyone with Docker access on that host (who is root anyway).
- Bad: rotating it means deleting the file and restarting, and giving callers the new value.

## When to revisit

When the management interface adds logins and per-caller API keys: the generated token becomes the first admin
credential, or is replaced by one.

## Sources

- ADR-0010, ADR-0011, ADR-0013.
- argus-cortex `src/argus_cortex/settings/__init__.py` (an env file must be root's or the process's own, not readable
  by others).
- `tests/test_caller_token.py`.
