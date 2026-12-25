---
status: accepted
date: 2026-11-15
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [rollout, safety, policy, admission]
---

# 0002. Every action vramstoker can take ships report-only first, and is switched on per rule

## Context and problem

vramstoker acts on real models other services depend on: it queues and refuses leases, unloads models, restarts and stops
containers. Each GPU service also had its own idle timer, so vramstoker taking over meant switching those off (#6). An action
switched on before its numbers were seen on real traffic could starve a lease or evict a model mid-use, and a timer
switched off before vramstoker could evict that resident would leave it loaded for ever.

## Decision drivers

- Real footprints and idle times had to be seen before vramstoker acted on them (`DESIGN.md` "Rollout", step 2).
- Leases were already arriving from live callers before admission existed (#8).
- A handover must happen one resident at a time, and only after vramstoker has evicted that resident correctly once (#6).
- A second broker used for staging must not move production models, even with the production policy (#65).

## Considered options

1. **Report first, enforce per switch.** Every action is computed and shown as "would …" until its switch is on.
2. **Switch each feature on when it merges.** Not recorded as considered; the rollout was staged from the design on
   (`DESIGN.md` "Rollout").

## Decision

- The rollout is staged: observe only (#2), then leases (#10, #13), then residency (#14), each step on live data
  before the next (`DESIGN.md` "Rollout").
- `admission: observe` (the default) grants every lease and records whether it would have fit (`fits`,
  `admissible_mb`); only `enforce` queues, spills and evicts (#10, #13).
- A residency rule acts only with `enforce: true`; the default is false, and every matched resident still gets a
  `policy` view with what would happen next (#14). The shipped example policy enforces nothing
  (`tests/test_policy.py::test_example_policy_loads_and_enforces_nothing`).
- An external service is stopped for a lease only while a policy rule matching it is enforced (#30).
- A resident's own timer is switched off in the same change that enforces vramstoker's rule for it, one resident at a time
  (#6, #14).
- `VRAMSTOKER_REPORT_ONLY=1` unenforces every rule and forces `observe` whatever the files say, and refuses manual warm and
  evict with 403; the staging broker runs with it (#66, `CLAUDE.md` "Layout"). `vramstoker check` lists any newly enforced rule or admission change,
  and a production deploy stops for approval on it (#66).

## Consequences

- Good: the dashboard showed, on live data, what each rule would do before it did it, for example the restarts #14
  reported before any was enforced.
- Good: a policy change that enforces something cannot reach production without a person approving it (#65).
- Bad: two settings must agree during a handover (the service's timer and vramstoker's rule); getting the order wrong leaves a
  resident unmanaged (#6).
- Bad: in `observe`, a lease that does not fit is still granted; only the `vramstoker_leases_over_admissible` metric shows it
  (#13).

## When to revisit

When every resident is handed over and production runs `enforce`, the default could flip; nothing in the sources sets a
date for that.

## Sources

- `DESIGN.md` "Rollout" (2026-11-15).
- smk762/vramstoker#2, #6, #8, #10, #13, #14, #30, #65, #66.
