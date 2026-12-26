---
status: accepted
date: 2026-12-26
deciders: [smk762]
supersedes: [10]
superseded-by: []
tags: [deployment, octopus, staging, safety]
---

# 0034. Deploy with the scripts in `scripts/deploy/`, run by hand; Octopus is an optional layer on top

## Context and problem

[ADR-0010](0010-deploy-through-octopus-with-a-report-only-staging-broker.md) made Octopus Deploy the way iris is
deployed. Since then the scripts its steps call have been made to run from plain environment variables (#150), a CI
check keeps them free of Octopus (#159), and they moved out of `.octopus/` (#234). The docs already present Octopus as
optional, but the decision on record, and the maintainer's own production broker, still depended on it. A two-line
config change on that broker meant updating sensitive variables in the Octopus UI and running a release through it.

## Decision drivers

- A config change should need only the files, a shell on the broker host and `sudo`.
- vramstoker must never need Octopus, so the default path should be the one every user has.
- What ADR-0010 was right about must survive: a pinned release, a config checked by that release's own code before
  anything restarts, and a person reading a change to an enforced rule before it goes live.

## Considered options

1. **The scripts, run by hand, are the default; Octopus stays supported as an option.** Chosen.
2. **Keep Octopus as the default** (ADR-0010). Rejected: it makes a hosted tool part of every small change.
3. **Remove `.octopus/`.** Rejected: it works, is tested, and calls the same scripts, so keeping it costs little.

## Decision

vramstoker is deployed by running `scripts/deploy/render-config.sh`, reading the diff and the `approval` list it prints,
then running `scripts/deploy/deploy-broker.sh`, and `deploy-agent.sh` on each GPU host
([Deploying a fleet by hand](../operating.md#deploying-a-fleet-by-hand)). New deployment features go in those scripts
first, and `.octopus/` only calls them.

These parts of ADR-0010 still hold, whichever way the scripts are run: a release pins the image tag and the deploy files
from the same tag; the live config and policy never go in git; the staging broker is report-only and shares no state
with production.

One host has one deployer. While Octopus still deploys a host, a change made by hand there lasts only until its next
deployment, which renders the config it holds.

## Consequences

- Good: the default path has no account, agent or hosted service to keep working.
- Good: the diff and approval list are read in the same shell that deploys.
- Bad: nothing enforces staging before production, or stops a person from ignoring the approval list. Octopus did both.
- Bad: the live config's history is only the `.prev` files on the broker host, unless the operator keeps their own.
- Bad: there is no scheduled health check without Octopus's runbook. Monitor `/health` another way.

## When to revisit

If several people deploy the same fleet, so the approval has to be enforced and recorded.

## Sources

- #150 (the scripts run by hand), #159 (the CI check), #230 (the docs), #234 (the move to `scripts/deploy/`).
- [ADR-0010](0010-deploy-through-octopus-with-a-report-only-staging-broker.md), smk762/argus-iris#65.
