# Security

Report a vulnerability privately through GitHub's "Report a vulnerability" on this repository's Security tab.

## Trust model

vramstoker is for a trusted private network. Do not expose either port to the internet.

**Traffic is plain HTTP.** Tokens cross the network unencrypted, so anyone who can watch it can take them. Use a
network you trust, or put TLS in front (a reverse proxy, or a VPN such as WireGuard).

**The agent (:9110) is root-equivalent on its host.** It has the Docker socket and the host PID namespace. Publish its
port on the monitoring network or behind a loopback proxy, not on the open LAN. `/health` and `/metrics` need no token
so Prometheus can scrape the metric series; `/metrics` names containers and GPU processes. `/snapshot` is not a scrape
target. It lists every container only for a request that holds the broker→agent token (the read token derived from
`VRAMSTOKER_AGENT_TOKEN`, or that token); with no token set, inventory and published ports go only to a caller on the agent's own machine that asks over loopback
(ADR-0027). Container
start, stop and restart need the agent token and are off while there is none. In a container the agent reads it from a
file, so `docker inspect` does not show it (ADR-0029). These actions apply only to
containers in the agent's own `VRAMSTOKER_AGENT_CONTAINERS`, or, where the host opts in with `VRAMSTOKER_AGENT_MANAGE_LABEL`, to
containers labelled `vramstoker.manage=true`. Neither the broker's config nor a registered manifest can widen that.

**The broker (:8120).** `/health`, `/nodes`, `/residents`, `/services`, `/leases`, `/queue`, `/events`, `/directory`,
`/metrics` and the dashboard's files are open to anyone who reaches the port. `/config`, `/policy`, `/registry` and
`/tenants` need the caller or the operator token (ADR-0024). Every route that changes something (leases, tenant
registration, warm, evict) and the peer lookup need `ARGUS_GPU_BROKER_TOKEN`, and are refused (403)
while it is unset (ADR-0013). The `/operator` routes, which change vramstoker's own services and nodes, approve tenants and
probe addresses from the broker, need a separate token, `VRAMSTOKER_OPERATOR_TOKEN`, that callers never hold, and are closed
while it is unset (ADR-0015). So does forgetting an announced node: its name is then free for another address, and the
node's services and their admin tokens follow it (ADR-0020). Browser writes from other origins are refused.

**Host names (ADR-0023).** Both answer only to IP addresses, `localhost`, single-label names and names under `.local`,
`.lan`, `.internal`, `.home.arpa` or `.localhost`, so a web page cannot read them by rebinding its own name. List other
names in `VRAMSTOKER_ALLOWED_HOSTS`. Behind Home Assistant ingress (`VRAMSTOKER_INGRESS`) the check runs only when that is set.

**Two tokens.** Callers' and agents' tokens are separate, so a caller cannot act on containers directly. Announcing a
node needs the agent token.

**Registered services.** The broker never contacts a host a caller named: a service's address comes from the agent's
inventory. It sends a registered service nothing until an operator approves its address, paths and lease targets (ADR-0025, ADR-0026). A registered tenant's admin token goes only to that tenant's services and is stored in
`$VRAMSTOKER_STATE_DIR/registrations.json` with mode 0600. Callers share one token, so one can register under another
tenant's name, but a manifest with other residents does not inherit the tokens sent before it. Agents share one too,
so a node that announces itself gets no admin token until an operator approves it (ADR-0021).

**Mounting the Docker socket `:ro` is not a restriction.** It protects the socket file, not the API behind it. The
standalone agent is kept to `127.0.0.1` whatever `VRAMSTOKER_BIND` says, and has no token, so it takes no container action.

**Ports bind to localhost by default.** In compose, `HOST_IP` overrides it (a private address; the broker needs to
reach the agents). Outside Docker, use `VRAMSTOKER_HOST` and `VRAMSTOKER_AGENT_HOST`, or `--host`. The image listens on all
interfaces inside its container, so `docker run -p` needs an address too.
