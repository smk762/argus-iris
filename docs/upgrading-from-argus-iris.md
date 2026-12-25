# Upgrading from argus-iris

argus-iris is now **vramstoker**. It is the same broker: the routes, the config format, the lease contract and the
ports (8120, agent 9110) have not changed. Only names have.

An install you do not touch keeps working. The old names are still read, and a release is still published under the
old image name, so you can move over when it suits you. The old names will be removed in a later release, which the
changelog will announce one release ahead.

## What was renamed

| | argus-iris | vramstoker |
|---|---|---|
| Image | `ghcr.io/smk762/argus-iris` | `ghcr.io/smk762/vramstoker` |
| Python package | `pip install argus-iris` | `pip install vramstoker` |
| Command | `argus-iris serve` | `vramstoker serve` |
| Environment variables | `IRIS_*` | `VRAMSTOKER_*` |
| Config file | `iris.yaml` | `vramstoker.yaml` |
| Paths in the container | `/etc/argus-iris/`, `/var/lib/argus-iris` | `/etc/vramstoker/`, `/var/lib/vramstoker` |
| Broker token file on the host | `/etc/argus/iris/broker.env` | `/etc/vramstoker/secrets/broker.env` |
| Agent token file | `/etc/argus/iris-agent/token` | `/etc/vramstoker-agent/token` |
| Containers | `argus-iris`, `iris-agent` | `vramstoker`, `vramstoker-agent` |
| Compose project and state volume | `argus-iris`, `argus-iris_iris-state` | `vramstoker`, `vramstoker_vramstoker-state` |
| Metrics | `iris_*` | `vramstoker_*` |
| Container label | `argus.iris.manage` | `vramstoker.manage` |
| Zeroconf service | `_argus-iris._tcp` | `_vramstoker._tcp` |
| Service directory names (`argus.peer`) | `iris`, `iris-agent` | `vramstoker`, `vramstoker-agent` |

`ARGUS_GPU_BROKER_TOKEN`, `ARGUS_GPU_BROKER_URL`, `ARGUS_ADMIN_TOKEN` and `ARGUS_ENV_FILE` belong to argus-cortex and
keep their names. So does everything a lease client sends or receives.

## What keeps working unchanged

- **Your compose file, with the old image name.** Each release is also pushed as `ghcr.io/smk762/argus-iris`. Inside
  it the `argus-iris` command still exists, every `IRIS_*` variable is read as its `VRAMSTOKER_*` twin, and
  `/var/lib/argus-iris` is still writable by the broker. The broker and agent each say at start which old names
  they were given.
- **`broker.env`.** A token line named `IRIS_AGENT_TOKEN` or `IRIS_OPERATOR_TOKEN` is still read.
- **Containers labelled `argus.iris.manage=true`.** The agent still treats them as opted in.
- **Dashboards and alerts on `iris_*` metrics.** Each metric is served under both names. Once nothing reads the old
  ones, set `VRAMSTOKER_LEGACY_METRICS=0` on the broker and agents to halve the scrape.
- **Home Assistant.** The integration still finds and accepts the broker: it is advertised under both zeroconf types,
  and `/health` still reports `"service": "argus-iris"`, which the integration checks.
- **An agent and a broker on different releases.** The read token an agent derives from the agent token is computed
  exactly as before.

When both an old and a new name are set, the new one wins.

## What does not carry over

- **`import argus_iris`.** The Python module is `vramstoker`; there is no alias. Lease clients use
  `argus_cortex.gpu`, which is unaffected.
- **The `argus-iris` package on PyPI** gets no further releases. Install `vramstoker`.
- **Joining a new agent to an older broker with the new installer.** Releases from before the rename exist only as
  `ghcr.io/smk762/argus-iris`. Update the broker first.

## Moving over

Pick the section that matches how you installed. Each keeps your config, tokens and registrations.

### The one-line installer (`~/iris`)

Run the installer again:

```bash
curl -fsSL https://raw.githubusercontent.com/smk762/vramstoker/main/deploy/standalone/install.sh | sh
```

This host holds your broker tokens. To read the script first and run a fixed release, follow
[a release you have looked at](install.md#a-release-you-have-looked-at) instead.

It finds `~/iris`, renames `iris.yaml` to `vramstoker.yaml` and the `IRIS_*` lines in `.env`, stops the old
containers, copies the state volume `iris_iris-state` to `vramstoker_vramstoker-state`, and starts the new ones. The
old volume is left in place. Remove it once you are satisfied: `docker volume rm iris_iris-state`.

An agent joined to that broker from another machine keeps running. To move it to the new names, remove it
(`docker rm -f iris-agent`) and join it again with the command on the dashboard's Connect tab.

### Compose from a checkout

On the broker host, from the checkout:

```bash
docker compose down                                   # before pulling: the old project stops here
git pull
sed -i 's/^IRIS_/VRAMSTOKER_/' deploy/.env
mv deploy/iris.yaml deploy/vramstoker.yaml
sudo mkdir -p /etc/vramstoker
sudo mv /etc/argus/iris /etc/vramstoker/secrets       # broker.env
sudo mv /etc/argus/iris-agent /etc/vramstoker-agent   # the agent's token, on every GPU host
docker compose pull
docker compose create                                 # makes the new state volume
docker run --rm --user root --network none \
  -v argus-iris_iris-state:/from:ro -v vramstoker_vramstoker-state:/to \
  ghcr.io/smk762/vramstoker:latest cp -a /from/. /to/
docker compose up -d
```

On a host that runs only the agent, skip the config, `broker.env` and volume steps, and start it with
`docker compose up -d vramstoker-agent`.

If you would sooner leave the token directories where they are, set `VRAMSTOKER_SECRETS_DIR=/etc/argus/iris` and
`VRAMSTOKER_AGENT_SECRETS_DIR=/etc/argus/iris-agent` in `deploy/.env` instead of moving them.

### The deploy scripts, with or without Octopus

Deploy the new release as you deployed the last one. `scripts/deploy/` does the move itself:

- `IRIS_*` variables are read as `VRAMSTOKER_*`, so an Octopus project needs no change. The project in `.octopus/`
  keeps its names (the `argus-iris` project, the `iris-broker` and `iris-agent` target tags, its `IRIS_*` variables).
- A host with `/srv/argus-iris/<environment>` keeps using it, and `iris.yaml` there is renamed.
- `deploy-broker.sh` copies the old broker's state volume to the new one, then replaces the `argus-iris` container
  with `vramstoker`. The old volume is kept.
- `deploy-agent.sh` keeps a token in `/etc/argus/iris-agent`, and replaces `iris-agent` with `vramstoker-agent`.

### pip

```bash
pip uninstall argus-iris
pip install 'vramstoker[server]'    # or [agent]
```

Then rename the variables in your unit file or shell when convenient.

### Prometheus, Grafana, labels and peers

- Replace `iris_` with `vramstoker_` in queries, then set `VRAMSTOKER_LEGACY_METRICS=0`.
- Relabel managed containers `vramstoker.manage: "true"`.
- If anything looks the broker up in the service directory by name, it is now `vramstoker` (was `iris`), and each
  agent `vramstoker-agent`.
