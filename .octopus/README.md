# Deploying iris with Octopus Deploy

> iris is now **vramstoker** ([ADR-0033](../docs/adr/0033-rename-to-vramstoker-and-keep-reading-the-old-names.md)).
> This Octopus project keeps the names it was created with, because they are state in an Octopus instance: the
> `argus-iris` project and package, the `iris-broker` and `iris-agent` target tags, and the `IRIS_*` variables its
> steps export. `scripts/deploy/` reads those variables as `VRAMSTOKER_*` and moves each host to the new container
> and volume names on its next deployment. "iris" below means vramstoker.

Optional. iris needs no Octopus: these scripts read plain environment variables and run the same by hand
([docs/operating.md](../docs/operating.md#deploying-a-fleet-by-hand)). Octopus adds a staging gate, approvals and
runbooks on top.

Issue [#65](https://github.com/smk762/argus-iris/issues/65). Octopus Cloud deploys the broker and the agents through
polling Tentacles: Staging (a report-only broker on `:8121`), then Production (the broker on `:8120` and every agent).

Why it was done, what was tested against production and what it cost:
[Moving a GPU broker from hand-run compose to Octopus Deploy](https://dragonhound.dev/updates/2026-11-28-iris-octopus-deploy/).

| Path | What | Managed by |
|---|---|---|
| `terraform/` | Space, environments, lifecycle, GHCR and GitHub feeds, Git credential, project, release trigger | Terraform |
| `project/` | Deployment process, runbooks, non-sensitive variables (OCL) | Octopus Config as Code: edit in the UI, it commits to a branch, PR to `dev` |
| [`../scripts/deploy/`](../scripts/deploy/) | What each deployment step does; they need no Octopus | This repo |
| `runbooks/` | What each runbook does | This repo |

The scripts read environment variables only, so each one runs the same by hand as in a step. Each step's inline
script exports the variables and calls one of them (see [Steps](#steps)).

## Setup, in order

1. **Instance.** Create an Octopus Cloud instance. Skip the signup's *Add New Project*: Terraform creates the project
   in its own space, with Git storage. Make an API key (Profile → My API keys) with *Full access*: Terraform creates
   a space, a system-level permission, and a custom scope can only name spaces that already exist. Give it an expiry.
   After the first `terraform apply`, replace that key with one scoped to the iris space and rotate the bootstrap key.
2. **Terraform.** Create a fine-grained GitHub token for this repository only, with *Contents: read and write*.
   ```bash
   cd .octopus/terraform
   cp .env.example .env                    # instance URL, API key, your user id, GitHub token
   set -a; . ./.env; set +a
   terraform init && terraform apply
   ```
   `.env` and the state hold both secrets; they stay local and out of git.
3. **Tentacles.** On each host: Infrastructure → Deployment Targets → Add → Linux → *Polling Tentacle*, and run the
   script it generates. Name the target after the node, as the broker config does. Only outbound connections, so no
   inbound ports.

   | Target | Environments | Target tags |
   |---|---|---|
   | the broker host | Staging, Production | `iris-broker`, `iris-agent` |
   | every other GPU host | Production | `iris-agent` |

4. **Variables.** With Config as Code, every non-sensitive variable is committed to this public repo
   ([project/variables.ocl](project/variables.ocl): `IRIS_ENV`, `IRIS_TAG`, `IRIS_PORT`, `IRIS_AGENT_NODE`). Anything
   private goes in as **sensitive** (project → Variables), which Octopus keeps in its database:

   | Name | Value | Scope |
   |---|---|---|
   | `IRIS_CONFIG_B64` | `base64 -w0 deploy/iris.yaml` (it lists LAN hosts; a sensitive value is one line) | |
   | `IRIS_POLICY_B64` | `base64 -w0 deploy/policy.yaml` | |
   | `HOST_IP` | the LAN address services bind to | per target |
   | `IRIS_BROKER_URL` | the production broker's URL | Production |
   | `IRIS_AGENT_CONTAINERS` | e.g. `comfyui` | per target |
   | `IRIS_AGENT_TOKEN`, `ARGUS_GPU_BROKER_TOKEN`, `IRIS_OPERATOR_TOKEN`, `ARGUS_ADMIN_TOKEN`, `RAG_CHAT_API_KEY` | | Production only |
   | `IRIS_AGENT_READ_TOKEN` | the read token derived from `IRIS_AGENT_TOKEN` (below) | Staging only |
   | `IRIS_ALLOWED_HOSTS` | DNS names iris is reached by, if not private ones ([SECURITY.md](../SECURITY.md)) | |

   The deploy step writes the production tokens to `$IRIS_DEPLOY_ROOT/secrets/broker.env` (root, group 8120, mode
   640) and the broker reads them from there, not from its container environment
   ([ADR-0011](../docs/adr/0011-the-broker-reads-its-tokens-from-a-broker-only-file.md)); a changed token restarts it.
   The agent's deploy step does the same with `IRIS_AGENT_TOKEN`, in `/etc/argus/iris-agent/token` (root, mode 600) on each
   GPU host ([ADR-0029](../docs/adr/0029-the-agent-reads-its-token-from-a-file.md)), so its Tentacle must run as root.
   Clearing a variable here does not remove its token: the step keeps what it is not given, so delete the line there.
   Staging gets no secret that changes anything: the broker runs with `IRIS_REPORT_ONLY=1`, and its one token reads
   agents' `/snapshot` and can do nothing else ([ADR-0024](../docs/adr/0024-admin-reads-and-agent-snapshots-need-a-token.md)).
   Without it, staging cannot read an agent that has a token, and Verify fails. To make it, with `IRIS_AGENT_TOKEN` set:

   ```sh
   python3 -c 'import hashlib, hmac, os; print(hmac.new(os.environ["IRIS_AGENT_TOKEN"].encode(), b"argus-iris:agent-read:v1", hashlib.sha256).hexdigest())'
   ```

   Edit the process and the non-sensitive variables as OCL in this repo, not in the Octopus UI: a UI save commits
   with the signed-in user's name and email (the login), and pushes at once.

5. **Process.** It is [project/deployment_process.ocl](project/deployment_process.ocl) (see [Steps](#steps)). Then set `TF_VAR_release_trigger=true` in `.env` and apply again.

## Steps

Every script step is *Run a Script* (bash, inline), references the **GitHub releases** feed package
`smk762/argus-iris` (extracted, reference name `iris-src`), and starts with a prelude: Octopus defines
`get_octopusvariable` only in the step's own shell, so it exports what the script needs, then finds the extracted
source (`Octopus.Action.Package[iris-src].ExtractedPath`, or the one folder inside it) as `REPO_DIR`.
Scripts run through `bash`: Octopus repackages the tag's source archive for the GitHub feed (no top-level folder,
every file mode 0644), so nothing in the package is executable, although GitHub's own zip keeps the execute bits.

| # | Step | Runs on | Environments | Then |
|---|---|---|---|---|
| 1 | Render broker config | tag `iris-broker` | both | `bash "$REPO_DIR/scripts/deploy/render-config.sh"` |
| 2 | Approve policy change | Manual intervention; run condition `#{Octopus.Action[Render broker config].Output.NeedsApproval}`; instructions show `#{Octopus.Action[Render broker config].Output.ApprovalReasons}` | Production | |
| 3 | Deploy broker | tag `iris-broker` | both | `bash "$REPO_DIR/scripts/deploy/deploy-broker.sh"` |
| 4 | Deploy agents | tag `iris-agent`, rolling, window 1 | Production | `bash "$REPO_DIR/scripts/deploy/deploy-agent.sh"` |
| 5 | Verify | tag `iris-broker` | both | `bash "$REPO_DIR/scripts/deploy/verify.sh"` |

Step 1 also references the **GHCR** feed package `smk762/argus-iris` as `argus-iris` (not acquired). Its version becomes
`IRIS_TAG` and the release trigger watches it.

The broker goes before the agents: an agent with a token answers `/snapshot` only to a broker that sends one
([ADR-0024](../docs/adr/0024-admin-reads-and-agent-snapshots-need-a-token.md)).

Nothing on a host changes before the approval: step 1 only writes `.next` files beside the deployed ones. A rejected
change therefore leaves the agents and the broker on the release they were running.

`deploy-broker.sh` swaps the files in and recreates the broker. When both files are byte for byte the deployed ones it
leaves the container to compose, so a release that changes neither the image nor the config does not restart it.

`render-config.sh` validates the new files with `argus-iris check`, run from the release's own image. A file that
does not load fails the deployment before the running broker restarts. Approval is needed when the config or policy
differs at all from the deployed one as the broker reads it, when the deployed files no longer load, or when there is
no previous config (the first deployment).

## Runbooks

They are OCL too, one file each in [project/runbooks/](project/runbooks/), and run on Production only. Same prelude;
each runs on tag `iris-broker` unless noted. The prompted variables are in `variables.ocl`, scoped to their runbook, so
a deployment never asks for them.

| Runbook | Prompted variables | Calls |
|---|---|---|
| Evict resident | `RESIDENT_ID`, `EVICT_MODE` (auto, evict, unload) | `RUNBOOK=evict bash "$REPO_DIR/.octopus/runbooks/broker-call.sh"` |
| Warm service | `SERVICE_ID`, `WARM_FORCE` | `RUNBOOK=warm bash "$REPO_DIR/.octopus/runbooks/broker-call.sh"` |
| Restart agent | none; pick the targets when running it (tag `iris-agent`, one at a time) | `bash "$REPO_DIR/.octopus/runbooks/restart-agent.sh"` |
| Health check | none; scheduled hourly | `IRIS_SKIP_VERSION=1 bash "$REPO_DIR/scripts/deploy/verify.sh"` |

Guided failure is off for all four, whatever the environment says: Production has it on, and a failed hourly health
check would otherwise wait for a person and hold up the next one.

A runbook has no release. It takes the newest `iris-src` package, and its own OCL from the branch it is run on (any
branch by hand; a schedule always uses the default branch). The hourly schedule is Terraform's: once the runbook is on
`dev`, set `TF_VAR_health_check_trigger=true` in `.env` and apply.

A runbook run by hand from a branch runs that branch's steps with Production's variables, the sensitive ones
included, and no PR stands in between: protecting `dev` and `main` keeps what is merged reviewed, not what a branch
runs. Whoever may run a runbook on Production can therefore read its tokens, so give that permission only to people
who may.

## By hand

The same scripts without Octopus, from a checkout on the broker host:

```bash
IRIS_ENV=production IRIS_TAG=0.2.3 IRIS_CONFIG_BODY="$(cat deploy/iris.yaml)" IRIS_POLICY_BODY="$(cat deploy/policy.yaml)" \
  scripts/deploy/render-config.sh
IRIS_ENV=production HOST_IP=0.0.0.0 .octopus/runbooks/health-check.sh
```
