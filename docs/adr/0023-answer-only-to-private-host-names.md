---
status: accepted
date: 2026-12-20
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [security, network]
---

# 0023. The broker and agent answer only to names nobody outside the network can point at them

## Context and problem

Reads need no token. A web page can rebind its own DNS name to `127.0.0.1` or a LAN address and then read iris as
same-origin, even on an install that listens on loopback only. Iris accepted any `Host`.

## Decision drivers

- An IP address, `localhost`, a compose service name or an mDNS name must keep working with no configuration.
- The fix must be on by default: an opt-in check protects only installs that already know the risk.

## Considered options

1. **Check by default, against private names plus a list.** Chosen.
2. **Check only when `IRIS_ALLOWED_HOSTS` is set.** Nothing breaks, and default installs stay exposed.
3. **Token on every read.** Closes this too, and breaks every client of the read surface (ADR-0016).

## Decision

`guards.RequestGuard` answers 421 unless `Host` is an IP address, a single-label name, a name under `.local`, `.lan`,
`.internal`, `.home.arpa` or `.localhost`, or one in `IRIS_ALLOWED_HOSTS` (`*.suffix` and `*` allowed). The same
middleware caps a request body at 1 MiB, and validation errors no longer echo the input. Behind ingress (ADR-0017) the
host is whatever the user calls Home Assistant, so the check runs there only when `IRIS_ALLOWED_HOSTS` is set.

## Consequences

- Good: a rebound page gets nothing, wherever the check runs: every install except one with `IRIS_INGRESS=1` and no
  `IRIS_ALLOWED_HOSTS`.
- Bad: an install reached by another DNS name (a tailnet or public-style name) gets 421 until the name is listed.
- Bad: with `IRIS_INGRESS=1` and no list, the direct port has no `Host` check, so the default does not protect it: a
  rebound page that can reach that port reads iris. Keep the port reachable only through the proxy, or set the list
  (`docs/operating.md`).
