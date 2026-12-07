# Architecture decision records

argus-iris's own decisions, one per file, in the MADR format that
[cortex ADR-0001](https://github.com/smk762/argus-cortex/blob/dev/docs/adr/0001-record-architecture-decisions.md) sets
out. Suite-wide decisions live in [argus-cortex's `docs/adr/`](https://github.com/smk762/argus-cortex/tree/dev/docs/adr);
iris's records build on these:

- [cortex ADR-0002](https://github.com/smk762/argus-cortex/blob/dev/docs/adr/0002-share-code-through-cortex-and-talk-over-http.md):
  share code through argus-cortex; talk across repos over HTTP. The lease and tenant-manifest wire models are cortex's.
- [cortex ADR-0004](https://github.com/smk762/argus-cortex/blob/dev/docs/adr/0004-share-the-gpu-through-one-lease-contract.md):
  share the GPU through one lease contract. iris is the broker behind it.
- [cortex ADR-0005](https://github.com/smk762/argus-cortex/blob/dev/docs/adr/0005-dev-is-the-default-branch-main-only-takes-releases.md):
  `dev` is the default branch; `main` only takes releases.
- [cortex ADR-0009](https://github.com/smk762/argus-cortex/blob/dev/docs/adr/0009-containers-read-a-root-owned-group-readable-suite-file.md):
  containers read the suite file from a root-owned, group-readable directory mount.

Start a new record from [`0000-template.md`](0000-template.md) with the next free number, and add it to this table. An
accepted ADR is never edited: a change of mind is a new ADR that supersedes it, and only the old one's `status` and
`superseded-by` change.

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
| [0009](0009-build-the-suites-service-directory-from-container-labels.md) | Build the suite's service directory from `argus.peer` container labels, read-only | accepted | 2026-11-23 |
| [0010](0010-deploy-through-octopus-with-a-report-only-staging-broker.md) | Deploy through Octopus Deploy, staged through a report-only broker that holds no secrets | accepted | 2026-11-27 |
| [0011](0011-the-broker-reads-its-tokens-from-a-broker-only-file.md) | The broker reads its tokens from a broker-only file, never its container environment or the suite file | proposed | 2026-12-07 |

`0000-template.md` is cortex's template, not a decision; its link to ADR-0001 points at cortex's record.
