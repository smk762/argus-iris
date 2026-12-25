---
status: accepted
date: 2026-12-14
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [security, auth, home-assistant, dashboard]
---

# 0017. Behind ingress the broker accepts same-host writes and the dashboard stops asking for tokens; nothing is granted

## Context and problem

The Home Assistant add-on puts the dashboard in Home Assistant's sidebar through the Supervisor's ingress proxy, under
a path prefix (`/api/hassio_ingress/<token>/`). It was decided on 2026-12-13 that the add-on runs a small proxy that
accepts only the Supervisor and adds the broker's bearer tokens, so the broker's token rules do not change
(smk762/vramstoker#153, decision 4).

Read from the Supervisor's and Home Assistant core's ingress sources on 2026-12-14: both proxies pass `Host`, `Origin`
and `Authorization` through unchanged, add `X-Ingress-Path` and `X-Forwarded-Host`, and stream a `text/event-stream`
reply chunk by chunk without compressing it. So `/events` and the bearer header work as they are. Three things did
not:

- `GET /` redirected to the absolute `/ui/`, which leaves the prefix.
- The write guard (cortex's `cross_site_refuse`) accepts a browser write whose `Origin` equals `Host` only when the
  host is an IP literal or `localhost`. Under ingress the host is whatever the user calls Home Assistant
  (`homeassistant.local`, a remote-access domain), so warm, evict and Manage were refused with a 403.
- The dashboard asks for the caller and operator tokens, which the user of an add-on never sees.

## Decision drivers

- Warm, evict and Manage must work under ingress without the user editing `trusted_origins`, and without opening the
  guard to every origin (smk762/vramstoker#156).
- Nothing changes for a broker that does not opt in (smk762/vramstoker#153, "Constraint").
- The flag must grant nothing: a write without a valid token is still a 401 (smk762/vramstoker#156).
- The host name cannot be listed ahead of time: the add-on does not know what the user calls Home Assistant.

## Considered options

1. **One opt-in, `VRAMSTOKER_INGRESS=1`, set only by the add-on.** Same-host writes pass the guard under any host name, and
   `/health` says `ingress: true` so the dashboard does not prompt.
2. **The add-on's proxy strips `Origin`.** The broker would need no change, but it would then see every ingress write
   as a non-browser one, and a write from another site would pass too. Rejected: it removes the check instead of
   narrowing it.
3. **The add-on writes Home Assistant's address into `trusted_origins`.** Rejected: the add-on cannot know every name
   and port a user reaches Home Assistant by (LAN name, IP, remote access), and they change.
4. **Treat an ingress request as authenticated**, with no token. Rejected on 2026-12-13 (smk762/vramstoker#153,
   decision 4): it would move the boundary from the token to a header anyone reaching port 8120 can send.

## Decision

`VRAMSTOKER_INGRESS` (`config.ingress()`), off by default, does two things in `server/app.py`:

- `same_host_allowed` wraps the write guard: a write whose `Origin` host and port equal `Host` or `X-Forwarded-Host`
  passes, whatever the name. Every other origin is refused as before.
- `/health` carries `ingress: true`. The dashboard (`ui/token.js`, `setProxied`) then asks for no token, sends none,
  and hides its token button. A 401 is still shown as one, and a token typed after it is sent.

`GET /` redirects to the relative `ui/` for everyone: from `/` that is the same place as before.

The DNS-rebinding case the stricter guard exists for gains nothing here. A rebound page is same-host and now passes
the guard, but every write route needs a bearer token (ADR-0013, ADR-0015), the page has none, and only the add-on's
proxy adds one, to requests from the Supervisor. `tests/test_ingress.py` serves the app under a prefix and checks the
dashboard's files and routes stay under it, that a same-host write gets a 401 without a token, that another origin is
refused, and that without the flag a same-host write under a name is still refused.

The add-on should set `ingress_entry: /ui/`: `/ui` without the slash is redirected by the static-file mount to an
absolute URL.

## Consequences

- Good: the dashboard works in the sidebar with no config edit, and the broker's token rules are untouched.
- Bad: with the flag on, the write guard no longer stops a DNS-rebinding page by itself; the token does. A broker
  with the flag on and its tokens unset has its write routes closed (403), so there is no state where the flag opens
  a route.
- Bad: someone could set `VRAMSTOKER_INGRESS=1` on a broker with no proxy in front. The dashboard then never asks for a
  token and its buttons answer 401 until one is typed after the first failure.
- Bad: what the proxies forward was read from source, not measured on a running Home Assistant OS. The add-on's own
  tests (smk762/vramstoker-homeassistant#3) are where that is confirmed.

## When to revisit

When the add-on is tested on a real Home Assistant OS and a header turns out to be rewritten, or when the broker gains
logins of its own (ADR-0014 "When to revisit").

## Sources

- smk762/vramstoker#153, smk762/vramstoker#156.
- home-assistant/supervisor `supervisor/api/ingress.py`, home-assistant/core
  `homeassistant/components/hassio/ingress.py` and `http.py` (`should_compress`), read 2026-12-14.
- argus-cortex `src/argus_cortex/server.py` (`cross_site_refuse`).
- `src/vramstoker/server/app.py`, `src/vramstoker/ui/token.js`, `tests/test_ingress.py`.
