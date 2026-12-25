# The read surface: what a client outside vramstoker may rely on

A dashboard, a Home Assistant integration or a script can read the broker over plain HTTP. This page lists the routes
and fields that are a promise, how the promise is versioned, and what a client should do when the broker is newer
than it knows. [ADR-0016](adr/0016-outside-clients-read-a-versioned-surface.md) records why.

The machine-readable form is [`read-surface-schema.json`](../read-surface-schema.json) (JSON Schema). Its
`ReadSurface` model has one field per route below, typed with what the route returns.

Reading needs no token. Memory is MiB (`*_mb`), durations are seconds (`*_s`), and times are ISO 8601 in UTC.

## The version

`GET /health` carries the version of this surface in its `wire` block:

```json
{"service": "argus-iris", "version": "0.4.0", "wire": {"read_surface_version": "1.2", "lease_version": "1.1"}}
```

`read_surface_version` is `MAJOR.MINOR`. It is not the package version: it moves only when this surface does.

| Change | Bumps |
|---|---|
| A new optional field, a new value of an enum (a new adapter, a new lease state), a new event kind, a new route | minor |
| A field removed, renamed, retyped or newly required; a value removed from an enum; a route or event kind removed; a field whose meaning or unit changes | major |

A broker with no `read_surface_version` in `wire` is older than this promise (0.3.0 or earlier). Its routes have the same
shapes, but nothing checked them.

### What a client does with it

- **Same major, same or higher minor:** carry on. Ignore fields, enum values and event kinds you do not know: never
  fail on one. A value you do not know in `adapter`, `source` or a lease `state` is a string to show, not an error.
- **Higher major than you know:** stop reading and tell the user the client needs an update. Fields you depend on may
  be gone or mean something else.
- **Lower minor than you need:** the field you want may be missing; treat it as absent.
- **No `read_surface_version`:** say the broker is too old, or read it at your own risk.

## Routes

| Route | Returns | Notes |
|---|---|---|
| `GET /health` | `BrokerHealth` | Always 200 while the broker runs. `status` is `degraded` while an agent is unreachable. |
| `GET /nodes` | list of `NodeState` | One per GPU. |
| `GET /nodes/{name}` | `NodeState` | 404 for an unknown name. |
| `GET /residents` | list of `Resident` | Every node's residents; `?node=` filters. |
| `GET /services` | list of `ServiceEntry` | What is configured. Whether a service is up is on its node. |
| `GET /leases` | list of `LeaseRecord` | Queued or granted now. `?all=true` adds recently ended ones; `?node=`, `?tenant=` filter. |
| `GET /queue` | list of `LeaseRecord` | Queued leases, listed oldest first. That is not always the serving order, which priority and aging decide: it is `position`, so sort by that. |
| `GET /events` | Server-Sent Events | See below. |
| `GET /auth/caller` | nothing (204) | Checks a caller token. See below. |

Not promised: `/config`, `/policy`, `/registry` (all three need a token, ADR-0024), `/operator` and the dashboard's own files. `/tenants`, `/directory`
and the lease write routes follow argus-cortex's `tenant_version`, `directory_version` and `lease_version`.
`/metrics` is listed in [operating.md](operating.md).

### The fields most clients want

- **`/health`:** `version`, `status`, `wire`, `mode` (`observe-only` or `admission`), `report_only`, `caller_token`
  and `operator_token` (whether each is set, never the value), `leases.active`, and `agents` (node name to whether
  its agent answered the last poll).
- **`NodeState`:** `name`, `reachable`, `last_seen`, `error`; `gpu` (`name`, `total_mb`, `free_mb`, `used_mb`,
  `util_pct`, and since 1.2 `power_w`: the card's draw in watts, `null` where the card or driver reports none);
  `host` (`total_mb`, `available_mb`); `ledger` (`admissible_mb`: what a new lease could get without evicting
  anything); `residents`; `services` (each with `id`, `up`, `error`, `need_mb`, `crowded_out`, `queue_running`). `gpu`, `host`
  and `ledger` are `null` until the agent has answered once.
- **`Resident`:** `id` (what `POST /residents/{id}/evict` takes), `node`, `service`, `source`, `model`, `vram_mb`,
  `idle_s`, `busy`, and `policy` (`pinned`, `idle_s`, `due_in_s`, `next`) when a policy rule matches it.
- **`ServiceEntry`:** `id` (what `POST /services/{id}/warm` takes), `node`, `adapter`, `base_url`, `container`,
  `origin`.
- **`LeaseRecord`:** `lease_id`, `tenant`, `kind`, `target`, `state` (`queued`, `granted`, `refused`, `expired`,
  `released`), `reason`, `node`, `vram_mb`, `priority`, `created_at`, `granted_at`, `ended_at`, and `position` (since
  1.1): a queued lease's place in the whole queue, 0 served next, else `null`. Sort by it rather than ranking leases
  yourself.

### Joining residents to services

Within one node, a resident belongs to the service whose `id` equals the resident's `service`. That join is part of
the promise. A service can hold several residents (Ollama has one per loaded model), so per service: VRAM held is the
sum of `vram_mb`, it is busy when any resident is `busy` or the service's `queue_running` is above 0, and it is
pinned when any resident's `policy.pinned` is true. A service that is down has `up: false` and holds no resident. A
resident whose `source` is `process` is a GPU process no service claims, and joins to nothing.

`Resident.idle_s` is how long the GPU process has been idle, as the agent saw it: show this one. `policy.idle_s` is
what idle-kill counts from (the resident's last lease, when that is more recent), and is there only when a rule
matches.

## `/events`

`GET /events` is a Server-Sent Events stream. Each event has a name and a JSON body:

| Event | Body | Sent when |
|---|---|---|
| `node` | `NodeState` | The node changed: a resident came or went, its memory moved, a service went up or down, its agent became reachable or not. A poll that changed nothing sends nothing, and `last_seen`, `idle_s`, `util_pct`, `power_w` and `host.available_mb` moving on their own do not count: read `/nodes` for those. |
| `lease` | `LeaseRecord` | The lease was queued, granted, moved in the queue (its `position` or what it waits for changed), heartbeat with new figures, or ended. |
| `ready` | `StreamReady` | Once, after the replay on connect. |

- **On connect** the stream replays the current state: one `node` per node and one `lease` per active lease, then
  one `ready`. A client needs no separate first fetch. After a reconnect, any node or lease you held that was not
  replayed before `ready` is gone: drop it.
- **`ready` carries what cannot change while the broker runs:** `read_surface_version`, `mode` and `report_only`.
  They change only with a restart, which drops the stream, so a client that reads them here need not poll `/health`
  for them.
- **A lease's last event** has `state` `refused`, `expired` or `released`. Drop it from your list then. Only `queued`
  and `granted` are active; read a state you do not know as not active.
- **A node removed while you are connected sends nothing.** A node an operator forgets disappears from `GET /nodes`
  without an event. Read `/nodes` every few minutes to notice.
- **Derive the rest.** There is no "resident evicted" or "agent unreachable" event: compare each `node` body with the
  last one you held.
- **Keepalive:** a comment line (`: keepalive`) every 15 seconds. Treat 45 seconds of silence as a dead connection
  and reconnect.
- **A slow reader loses the oldest events,** never the newest, once 100 are waiting. Each `node` body is the node's
  whole state, so the next one puts you right. A lost `lease` event is not sent again, and when it was the lease's
  last, nothing later says the lease ended. Read `GET /leases` every few minutes and replace the leases you hold with
  what it returns, or reconnect: the replay does the same.
- **Behind a proxy,** turn off response buffering for this route.

## Checking a caller token

`GET /auth/caller` with `Authorization: Bearer <token>` says whether the token is the broker's caller token, and
changes nothing: 204 when it is, 401 when it is not (or none was sent), 403 while the broker has no caller token. Use
it to check a token a user typed before offering warm and evict.

## Writes

Warm (`POST /services/{id}/warm`) and evict (`POST /residents/{id}/evict`) need the caller token as
`Authorization: Bearer`, and are not part of the read surface. Their status codes are stable: 401 for a bad token, 403
while the broker has no caller token or is report-only, 404 for an unknown id, 409 when the broker refuses (busy,
pinned, no room), each with the reason in `detail`. Taking a lease without the argus-cortex client is in
[compatibility.md](compatibility.md).
