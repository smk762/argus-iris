---
status: accepted
date: 2026-11-27
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [deployment, octopus, staging, safety]
---

# 0010. Deploy through Octopus Deploy, staged through a report-only broker that holds no secrets

## Context and problem

vramstoker was deployed by hand-run `docker compose` on each host: a broker on one host and an agent on every GPU node, each
with its own settings. The hosts ran `:latest`, so a release was not pinned to an image, and hand edits had left about
30 backup copies of the live config and policy (#65). A bad config or policy reached the running broker untested, and
nothing stopped a policy change that enforces new rules from going live unreviewed.

## Decision drivers

- Per-host settings across several machines, and a rollout already staged by switches
  ([ADR-0002](0002-every-action-ships-report-only-first.md), #65).
- The agent needs the Docker socket, `pid: host`, `cgroup: host` and NVML on bare GPU hosts, so it is not a Kubernetes
  workload (#65).
- Nothing on the LAN should be exposed to reach the deploy tool (#65).
- The live config lists LAN hosts and this repo is public (#65).
- Leaving tokens out of a staging broker does not make it harmless: enforced rules act through Ollama's `keep_alive` and
  argus-http's evict and warm routes, not the agent token (#65, #66).

## Considered options

1. **Octopus Deploy** (Cloud, polling Tentacles, Config as Code, runbooks, Terraform for the Octopus side).
2. **Compose plus GitHub Actions environments.** The alternative #65 named; the decision after the trial was to keep
   Octopus (#65, closing comment).
3. **Kubernetes.** Out of scope, for the agent's host access (#65).

## Decision

vramstoker deploys through Octopus Deploy (#65, #66). Polling Tentacles connect out, so no inbound ports open (#65). A release
pins the image tag and the deploy files from the same tag (#65). The live `vramstoker.yaml` and `policy.yaml` are sensitive
project variables, never in git (#65). Each release goes to Staging, then Production: Staging is a second broker with
`VRAMSTOKER_REPORT_ONLY=1` (every rule unenforced, `observe` forced, manual warm and evict refused), no tokens, no
`argus.peer` label, and its own container, port and state (#66). `vramstoker check` validates the config and policy with
the release's own code and lists what needs approval; a production deploy that enforces a new or changed rule, or
changes admission, stops for a person to approve (#66). The process, runbooks and non-sensitive variables are Config
as Code under `.octopus/`, and the scripts read plain environment variables so they also run by hand (#66).

## Consequences

- Good: a config or policy that does not load fails in Staging, and the lifecycle refuses Production; a rollback
  restores the earlier policy byte for byte (#65, closing comment).
- Good: manual operations (evict, warm, restart agent) and an hourly health check are runbooks (#71).
- Bad: a release snapshots its variables, so a config change on an existing release needs its variables updated before
  it is redeployed (#65).
- Bad: Staging does not see self-registered services or announced nodes, which go to production only, so it cannot
  check them (#65).

## When to revisit

If the deploy moves off Octopus Cloud, or the agent can run where a container orchestrator manages it.

## Sources

- smk762/vramstoker#65 (the plan, its verification and the decision to keep Octopus, 2026-11-28), #66 (scripts,
  Terraform, `VRAMSTOKER_REPORT_ONLY`, `vramstoker check`, staging compose), #71 (runbooks).
- Write-up: [Moving a GPU broker from hand-run compose to Octopus Deploy](https://dragonhound.dev/updates/2026-11-28-iris-octopus-deploy/).
