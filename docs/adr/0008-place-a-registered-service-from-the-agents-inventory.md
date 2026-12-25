---
status: accepted
date: 2026-11-23
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [registration, security, services]
---

# 0008. Place a registered service from the agents' inventory, never from what the caller says

## Context and problem

Every GPU service had to be written into the broker's `vramstoker.yaml` by hand, with its host, port and token variable, and
the broker restarted (#47). Self-registration lets a service send its tenant manifest at startup instead
(smk762/argus-cortex#204). A registration arrives over the network, and with `ARGUS_GPU_BROKER_TOKEN` unset anyone on
the LAN can send one (#47). If vramstoker took the URL from the registration, a caller could point vramstoker, and the admin token
vramstoker sends with its calls, at any host.

## Decision drivers

- Adding or removing a GPU service should need settings only on the service, and no broker restart (#47).
- A registration must not be able to direct vramstoker, or a token, anywhere but a node vramstoker already polls (#47).
- An operator's configured service must not be displaced by a registration (#47).

## Considered options

1. **Place from the agents' inventory.** The node is the one whose agent reports the resident's container; the URL is
   that agent's host plus the container's published port.
2. **Use the URL the caller sends.** Rejected for the reason above (#47).

## Decision

Agents report every container on their host (`inventory`) (#47). A registered resident lands on the node whose agent
reports its container, matched by name or else by compose service, at that agent's host and the published port (`port`
picks one when there are several); the caller's host is never used (#47). An `admin_auth` resident uses only the token
sent with its registration (`X-Argus-Admin-Token`), and an operator's `token_env` never goes to a registered host (#47).
Config wins: a container a configured service already reads stays with it, and a registered id never takes a configured
one (#47). A sign-off (`DELETE /tenants/{t}`, sent by cortex on every shutdown) only lapses the registration, so its
services stay while their containers exist and can still be warmed; `?purge=true` forgets them (#47). Registrations
persist in `$VRAMSTOKER_STATE_DIR/registrations.json`, mode 0600 (#47). Agents announce their nodes with `POST /nodes`,
authenticated by the agent token, and configured nodes win on name (#47).

## Consequences

- Good: argus-lens and argus-echo register themselves, and their admin tokens and config entries left the broker's
  deployment (#80).
- Good: a registration gets nothing beyond polling a real container on a node, with its own token (#47).
- Bad: a container that publishes no LAN port, or several without `port`, is reported and not placed (#47).
- Bad: a leftover config entry silently shadows a registration, so moving a service to registration means removing
  its entry (#80).

## When to revisit

If services must be placed on hosts without an vramstoker agent, which have no inventory (#48, "Not in scope").

## Sources

- smk762/vramstoker#47 (self-registration of services and nodes), #48, #80 (lens and echo moved to registration).
- smk762/argus-cortex#204 (the client's startup registration).
