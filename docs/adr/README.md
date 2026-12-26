# Architecture decision records

argus-vramstoker's own decisions, one per file, in the MADR format that
[cortex ADR-0001](https://github.com/smk762/argus-cortex/blob/dev/docs/adr/0001-record-architecture-decisions.md) sets
out. Suite-wide decisions live in [argus-cortex's `docs/adr/`](https://github.com/smk762/argus-cortex/tree/dev/docs/adr);
vramstoker's records build on these:

- [cortex ADR-0002](https://github.com/smk762/argus-cortex/blob/dev/docs/adr/0002-share-code-through-cortex-and-talk-over-http.md):
  share code through argus-cortex; talk across repos over HTTP. The lease and tenant-manifest wire models are cortex's.
- [cortex ADR-0004](https://github.com/smk762/argus-cortex/blob/dev/docs/adr/0004-share-the-gpu-through-one-lease-contract.md):
  share the GPU through one lease contract. vramstoker is the broker behind it.
- [cortex ADR-0005](https://github.com/smk762/argus-cortex/blob/dev/docs/adr/0005-dev-is-the-default-branch-main-only-takes-releases.md):
  `dev` is the default branch; `main` only takes releases.
- [cortex ADR-0009](https://github.com/smk762/argus-cortex/blob/dev/docs/adr/0009-containers-read-a-root-owned-group-readable-suite-file.md):
  containers read the suite file from a root-owned, group-readable directory mount.

Start a new record from [`0000-template.md`](0000-template.md) with the next free number, and add it to this table. An
accepted ADR is never edited: a change of mind is a new ADR that supersedes it, and only the old one's `status` and
`superseded-by` change.

The project was called argus-iris until [ADR-0033](0033-rename-to-vramstoker-and-keep-reading-the-old-names.md).
Records 0001 to 0032 say `iris`, `IRIS_*` and `src/argus_iris/` where the tree now says `vramstoker`, `VRAMSTOKER_*`
and `src/vramstoker/`; they are left as accepted.

The records below were backfilled from `CLAUDE.md`, `DESIGN.md` and merged PRs (#83), and accepted by smk762.

| ADR | Title | Status | Date |
|---|---|---|---|
| [0001](0001-decide-where-gpu-work-runs-never-run-it.md) | Decide whether, where and after what GPU work runs; never run it | accepted | 2026-11-15 |
| [0002](0002-every-action-ships-report-only-first.md) | Every action iris can take ships report-only first, and is switched on per rule | accepted | 2026-11-15 |
| [0003](0003-busy-is-queued-never-a-4xx.md) | A busy GPU is a `queued` lease, never a 4xx | accepted | 2026-11-16 |
| [0004](0004-the-host-decides-which-containers-iris-may-touch.md) | The host decides which containers iris may touch; nothing sent to the broker widens it | accepted | 2026-11-15 |
| [0005](0005-confirm-an-eviction-by-nvml-not-the-services-word.md) | Confirm an eviction by the GPU's free memory, not by the service's word | accepted | 2026-11-16 |
| [0006](0006-a-heartbeat-proves-liveness-not-work.md) | A heartbeat proves the client is alive, not that it is working: flag stalls, ask to yield, reclaim only by opt-in | accepted | 2026-11-18 |
| [0007](0007-judge-room-by-the-most-a-service-was-seen-to-hold.md) | Judge a service's room by the most it was seen to hold, and refuse a warm without it | accepted | 2026-11-16 |
| [0008](0008-place-a-registered-service-from-the-agents-inventory.md) | Place a registered service from the agents' inventory, never from what the caller says | accepted | 2026-11-23 |
| [0009](0009-build-the-suites-service-directory-from-container-labels.md) | Build the suite's service directory from `argus.peer` container labels, read-only (amended by [0028](0028-serve-a-loopback-only-port-only-on-its-own-machine.md)) | accepted | 2026-11-23 |
| [0010](0010-deploy-through-octopus-with-a-report-only-staging-broker.md) | Deploy through Octopus Deploy, staged through a report-only broker that holds no secrets | superseded | 2026-11-27 |
| [0011](0011-the-broker-reads-its-tokens-from-a-broker-only-file.md) | The broker reads its tokens from a broker-only file, never its container environment or the suite file | accepted | 2026-12-07 |
| [0012](0012-an-announced-node-keeps-its-url-until-it-is-forgotten.md) | An announced node keeps its agent URL until an operator forgets it; a lapse does not free the name | accepted | 2026-12-13 |
| [0013](0013-close-every-write-route-while-the-caller-token-is-unset.md) | Close every route that changes something while the caller token is unset | accepted | 2026-12-13 |
| [0014](0014-a-standalone-broker-generates-its-own-caller-token.md) | A standalone broker generates its own caller token, kept in its state volume | accepted | 2026-12-13 |
| [0015](0015-operators-edit-services-and-nodes-with-their-own-token.md) | Operators add services and nodes from the dashboard, with a token callers never hold (amended by [0019](0019-the-operator-pairs-an-agent-with-one-command.md)) | accepted | 2026-12-13 |
| [0016](0016-outside-clients-read-a-versioned-surface.md) | Outside clients read a versioned surface, checked against a committed schema | accepted | 2026-12-14 |
| [0017](0017-ingress-relaxes-the-write-guard-and-grants-nothing.md) | Behind ingress the broker accepts same-host writes and the dashboard stops asking for tokens; nothing is granted | accepted | 2026-12-14 |
| [0018](0018-the-broker-advertises-itself-over-zeroconf-only-when-asked.md) | The broker advertises itself over zeroconf only when asked, never on loopback, and never with a token | accepted | 2026-12-16 |
| [0019](0019-the-operator-pairs-an-agent-with-one-command.md) | An operator pairs an agent with one command, which holds a generated agent token and never one set by hand (amended by [0029](0029-the-agent-reads-its-token-from-a-file.md)) | accepted | 2026-12-16 |
| [0020](0020-forgetting-an-announced-node-takes-the-operator-token.md) | Forgetting an announced node takes the operator token | accepted | 2026-12-16 |
| [0021](0021-an-operator-approves-an-announced-node-before-it-gets-admin-tokens.md) | An operator approves an announced node before it gets any tenant's admin token | accepted | 2026-12-16 |
| [0022](0022-ask-lower-classes-to-yield-and-end-them-after-a-grace.md) | A waiting higher class asks preemptible leases to yield, and ends them after a grace, only when switched on | accepted | 2026-12-20 |
| [0023](0023-answer-only-to-private-host-names.md) | The broker and agent answer only to names nobody outside the network can point at them | accepted | 2026-12-20 |
| [0024](0024-admin-reads-and-agent-snapshots-need-a-token.md) | The routes that describe the install, and the agent's snapshot, need a token | accepted | 2026-12-20 |
| [0025](0025-an-operator-approves-a-tenants-services.md) | A tenant's service gets no request until an operator approves where it is and which paths it uses | superseded | 2026-12-20 |
| [0026](0026-an-approval-covers-the-lease-targets-a-service-claims.md) | An approval covers where a tenant's service is, which paths it uses and which lease targets it claims | accepted | 2026-12-20 |
| [0027](0027-a-token-less-agent-shows-its-inventory-to-its-own-machine.md) | An agent with no token shows its container inventory to callers on its own machine only | accepted | 2026-12-20 |
| [0028](0028-serve-a-loopback-only-port-only-on-its-own-machine.md) | A port published only on loopback is used on a node marked `same_machine`, and given only to callers on that machine | accepted | 2026-12-20 |
| [0029](0029-the-agent-reads-its-token-from-a-file.md) | The agent reads its token from a file, never its container environment | accepted | 2026-12-22 |
| [0030](0030-a-policy-window-never-raises-a-lease-above-its-class-ceiling.md) | A policy window sets a lease's class, never above the ceiling its manifest or `unregistered_priority_ceiling` gives | accepted | 2026-12-22 |
| [0031](0031-put-a-vllm-or-sglang-to-sleep-only-where-asked-and-wake-it-for-a-lease.md) | A vLLM or SGLang is put to sleep only with `evict_by: sleep`, and woken before a lease on it is reported granted | accepted | 2026-12-22 |
| [0032](0032-a-benchmark-is-a-caller-that-takes-a-lease.md) | A benchmark is a caller that takes a lease, and the broker hosts one only when asked | accepted | 2026-12-25 |
| [0033](0033-rename-to-vramstoker-and-keep-reading-the-old-names.md) | The project is vramstoker; the names it had as argus-iris are still read | accepted | 2026-12-25 |
| [0034](0034-deploy-by-hand-and-keep-octopus-optional.md) | Deploy with the scripts in `scripts/deploy/`, run by hand; Octopus is an optional layer on top | accepted | 2026-12-26 |

`0000-template.md` is cortex's template, not a decision; its link to ADR-0001 points at cortex's record.
