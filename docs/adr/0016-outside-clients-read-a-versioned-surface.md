---
status: accepted
date: 2026-12-14
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [api, compatibility, home-assistant]
---

# 0016. Outside clients read a versioned surface, checked against a committed schema

## Context and problem

Until now the only reader of the broker's own routes (`/nodes`, `/residents`, `/services`, `/leases`, `/queue`,
`/events`) was the dashboard, which ships in the same wheel and changes with the broker. Only the models shared with
argus-cortex (lease, tenant, resident, directory) carried a version in `/health`'s `wire` block.

The Home Assistant integration (smk762/argus-iris#153) lives in its own repo with its own releases and reads those
routes over HTTP. Without a promise, any rename in `models.py` breaks installed integrations with no signal, and the
integration cannot tell a broker it understands from one it does not.

## Decision drivers

- The integration has its own release cadence and must not be broken by a broker update (smk762/argus-iris#153,
  decision 1: a separate repo).
- Nothing may change for people who do not use Home Assistant (smk762/argus-iris#153, "Constraint").
- The suite already versions wire contracts in `/health` and checks committed schemas in CI
  (cortex `tests/test_schema_compat.py`).
- The integration's author asked for a `MAJOR.MINOR` string under `wire.read_surface_version`, a marker for the end
  of the `/events` replay, and a way to check a caller token without side effects (the integration's review of
  smk762/argus-iris#155, 2026-12-14).

## Considered options

1. **A named subset of routes with one version and a committed schema.** `ReadSurface` lists the routes; the version
   is `wire.read_surface_version`.
2. **Version every route separately.** Rejected: a client reads several routes at once and would have to check
   several versions that in practice move together.
3. **Promise the whole OpenAPI document.** Rejected: it would freeze `/config`, `/policy`, `/registry` and
   `/operator`, which mirror the config file and the dashboard's needs and change often.
4. **Move the models to argus-cortex.** Rejected: nothing else in the suite reads them, and cortex's release would
   then gate every new field on a node.

## Decision

`src/argus_iris/read_surface.py` defines the surface: `ReadSurface` has one field per promised `GET` route (`health`,
`nodes`, `residents`, `services`, `leases`, `queue`) typed with what it returns, and `events` for the `/events`
kinds (`node`, `lease`, `ready`). `READ_SURFACE_VERSION` (`MAJOR.MINOR`) is served as `wire.read_surface_version`.
`read-surface-schema.json` at the repo root is its committed schema (`make schema`).

A new optional field, enum value, event kind or route is a minor. A field removed, renamed, retyped or newly
required, or a changed meaning, is a major. Clients ignore what they do not know within a major and refuse a major
they do not know. `docs/read-surface.md` is the client-facing statement.

Three additions make the surface usable from outside, each additive: `/events` sends a `ready` event after its
replay on connect, carrying the version, `mode` and `report_only`; `GET /auth/caller` answers 204, 401 or 403 for a
presented caller token and changes nothing; and `/health` gains the new `wire` key.

`tests/test_read_surface.py` fails when the committed schema is stale, when a promised route's reply does not
validate, or when the stream sends a kind that is not promised. `tests/test_schema_compat.py` (cortex's, copied)
fails when the schema breaks since the last tag without a new major.

Not promised: `/config`, `/policy`, `/registry`, `/operator`, the dashboard's files, and any field a route carries
that the schema does not name.

## Consequences

- Good: an outside client can check one string and know whether it understands the broker; a breaking rename fails
  CI here instead of in someone's Home Assistant.
- Good: no route, token rule or default changed. The dashboard ignores the `ready` event.
- Bad: `NodeState`, `Resident` and `LeaseRecord` are promised whole, so removing any of their fields now needs a
  major. `LeaseRecord` is the broker's working record and has many.
- Bad: `GET /auth/caller` is one more place to guess a token. It gives a guesser nothing the write routes did not:
  they answer 401 to a wrong token too.
- Bad: `tests/test_schema_compat.py` is a copy of cortex's test and will drift from it.

## When to revisit

When a second outside client needs a route that is not promised, when `LeaseRecord` has to lose a field, or when
argus-cortex ships the schema comparison as importable code (then delete the copy).

## Sources

- smk762/argus-iris#153, smk762/argus-iris#155.
- argus-cortex `tests/test_schema_compat.py`, `src/argus_cortex/wire.py`.
- `src/argus_iris/read_surface.py`, `tests/test_read_surface.py`, `docs/read-surface.md`.
