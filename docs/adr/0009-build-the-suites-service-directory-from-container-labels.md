---
status: accepted
date: 2026-11-23
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [directory, discovery, services]
---

# 0009. Build the suite's service directory from `argus.peer` container labels, read-only

## Context and problem

Services in the suite found each other through hand-kept URLs, and monitoring kept its own target list (#48). Since
#47, every vramstoker agent reports every container on its host with its compose labels and published ports, which is a
service directory in all but name (#48). The suite needed one that callers and Prometheus could ask, without vramstoker's GPU
broker being the only thing able to use it (smk762/argus-cortex#212).

## Decision drivers

- The agents already see every container on every GPU host (#47, #48).
- A peer lookup decides where work, such as a moderation check, gets sent, so it must not be open or spoofable
  (smk762/argus-cortex#207, #49).
- A URL must come from what vramstoker observes, as for registered services
  ([ADR-0008](0008-place-a-registered-service-from-the-agents-inventory.md), #48).

## Considered options

1. **List containers labelled `argus.peer`, from the agents' inventories.** Labels are set in each service's own
   compose file (smk762/argus-cortex#210).
2. **A hand-kept list in config.** Kept only for what no agent can see: `peers:` in `vramstoker.yaml`, listed first (#49).

## Decision

Any container whose compose file labels it `argus.peer: <name>` is listed in the directory, GPU or not (#49). The agent
passes on `argus.*` labels only, since other labels can hold anything (#49). The URL is the agent's host plus the
published port, chosen by `argus.port` when there are several; a loopback-only bind is reported with its reason, not
served (#49). Health is read from `argus.health` (default `/health`) every `directory_health_s` (30 s) as argus-cortex's
`ServiceHealth`, keeping only parsed fields and never the body (#49, #53). `GET /directory` lists every entry,
`GET /directory/sd` serves Prometheus `http_sd` targets, and `GET /directory/{peer}` answers cortex's `PeerLookup`, best
first, only when `ARGUS_GPU_BROKER_TOKEN` is set and presented (#49, #50). The directory is read-only: it never starts
or stops a service ([ADR-0004](0004-the-host-decides-which-containers-vramstoker-may-touch.md), #48).

## Consequences

- Good: a service joins the directory by adding four labels to its compose file; nothing changes in vramstoker (#49).
- Good: monitoring needs no hand-kept target list (#49).
- Bad: hosts without an vramstoker agent are not listed except through `peers:` (#48).
- Bad: the directory is only as fresh as the agents' polls and the health interval (#76).

## When to revisit

If a host without a GPU needs listing; an agent with no NVML could cover it (#48).

## Sources

- smk762/vramstoker#47 (inventory), #48 (the plan), #49 (the directory), #50 (`PeerLookup`), #53 (capability names),
  #76 (re-addressed entries).
- smk762/argus-cortex#207, #210, #212.
