---
status: accepted
date: 2026-12-16
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [network, discovery, home-assistant]
---

# 0018. The broker advertises itself over zeroconf only when asked, never on loopback, and never with a token

## Context and problem

Nothing tells a client on the LAN where the broker is. The Home Assistant integration
(smk762/vramstoker-homeassistant) asks for a typed URL, and Home Assistant's usual way to avoid that is zeroconf: an
integration names a service type, and Home Assistant offers any instance it sees (smk762/vramstoker#157, part of
smk762/vramstoker#153).

Until now the broker sent nothing to the network that a caller or an agent had not asked for.

## Decision drivers

- A new thing the broker sends to the network must be something the operator turned on.
- An advertisement no other machine can use is noise, and one that names a token is a leak.
- The base install must not grow a dependency for a feature most installs leave off.
- A GPU host usually runs Docker, with a bridge address per compose project that the LAN cannot reach.

## Considered options

1. **Opt-in by environment variable, `VRAMSTOKER_ZEROCONF=1`,** with `zeroconf` as an optional extra.
2. **A key in the config file.** Rejected: whether to advertise depends on the address the broker listens on, which
   is `serve`'s `--host` and the compose file's business, not the config file's. `VRAMSTOKER_INGRESS` and
   `VRAMSTOKER_REPORT_ONLY` are switches of the same kind.
3. **On by default when the broker listens on a LAN address.** Rejected: an upgrade would start multicasting on
   networks whose operators never asked for it.
4. **Advertise every address of the machine.** Rejected: measured on a GPU host on 2026-12-16, that was twenty
   addresses, nineteen of them Docker bridges. A client picks one, and Home Assistant picks the first.

## Decision

`vramstoker.broker.advertise`, started and stopped by the app's lifespan when `serve` passes it a plan:

- Off unless `VRAMSTOKER_ZEROCONF` is set. With it set, still nothing when `--host` is a loopback address.
- The service is `_vramstoker._tcp` at the broker's port. The TXT records are `version`, `read_surface_version` and
  `name`, built by `txt_records` from those three values and nothing else.
- A broker on `0.0.0.0` advertises the address of its default route. A broker on one address advertises that one.
- The instance name is `VRAMSTOKER_ZEROCONF_NAME`, else the host name. A second broker with the same name takes a
  numbered one.
- `zeroconf` is the `[zeroconf]` extra, in the image. Missing, or failing, it is logged
  (`zeroconf_not_advertised`) and the broker runs unadvertised.
- On shutdown the broker waits for the goodbye to be sent, so clients drop it at once.

A client must treat an advertisement as a hint. Anyone on the LAN can advertise this service type, so a client
confirms what it found with `GET /health` and never sends a token to an address it only learned this way. The Home
Assistant integration sets a found broker up read-only, after the user confirms.

## Consequences

- Good: a broker on the LAN can be found without a typed URL, and nothing changes for one that does not opt in.
- Bad: a host with two LANs advertises only the default route's address unless the broker listens on the other.
- Bad: in a container it works only on the host's network. The standalone compose file uses that; the fleet's
  `deploy/broker.compose.yaml` publishes a port from a bridge network and cannot advertise.
- Bad: the advertisement tells the LAN that a broker is there and its version. That is what `GET /health` already
  tells anyone who can reach the port.

## When to revisit

When a client needs more than the address (a second TXT record is a minor change for clients that ignore unknown
keys), or when IPv6-only networks need an address advertised.

## Sources

- smk762/vramstoker#157, smk762/vramstoker#153.
- `src/vramstoker/broker/advertise.py`, `tests/test_advertise.py`.
- Measured on 2026-12-16 on one GPU host: `zeroconf.get_all_addresses()` returned twenty addresses; a browser on the
  same LAN saw the service added and, after the broker stopped, removed.
