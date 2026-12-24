---
status: accepted
date: 2026-12-22
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [security, auth, policy]
---

# 0030. A policy window never raises a lease above its class ceiling

## Context and problem

A lease's class is held to a ceiling: the class its kind declares in the tenant's manifest (`interactive` for a kind
it does not declare), or `unregistered_priority_ceiling` for a tenant with no manifest. An open policy window then
replaced the class outright, so `class: realtime` in a window gave `realtime` to a tenant the ceiling withholds it
from. `DESIGN.md` called that deliberate, but the wording came from reading the code (#270, #278), not from a recorded
decision (#282).

A window matches on the tenant name in the request. Callers share one token, so any of them can send the name of a
tenant that has a raising window and get its class while the window is open.

## Decision drivers

- The ceiling exists so that the class a caller sends is a request, never a grant (#270).
- Tenants have no credential of their own yet (`DESIGN.md`, "What stays open until tenants have a credential each").

## Considered options

1. **Clamp the window's class to the ceiling.** Chosen.
2. **Keep it: the operator wrote the policy file, so a window may raise a class.** Rejected: the operator decides
   which name gets the class, but not who sends that name.

## Decision

A window sets a lease's class to the lower of its own class and the lease's ceiling. `_ceiling` in
`broker/leases.py` gives the ceiling for both the request and the window, and
`tests/test_policy.py::test_a_window_never_raises_a_lease_above_its_class_ceiling` checks it. A window may still name
any class, so a policy file written before this loads unchanged.

An operator who wants a higher class for a tenant declares it on the kind in the tenant's manifest, or raises
`unregistered_priority_ceiling`.

## Consequences

- Good: no path gives a caller a class above its ceiling by naming another tenant.
- Good: a window still lowers a class (`batch` for an overnight run), which is what the example policy uses it for.
- Bad: a window that raised a class stops doing so on upgrade, silently. The changelog says so; `argus-iris check`
  does not flag it.
