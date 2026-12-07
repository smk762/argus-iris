#!/usr/bin/env bash
# Swap in the config render-config.sh wrote and (re)start the broker for this environment (#65). Production is the
# real broker (deploy/broker.compose.yaml, project argus-iris, :8120); staging the report-only one
# (deploy/broker.staging.compose.yaml, project argus-iris-staging, :8121).
# shellcheck source=lib.sh source-path=SCRIPTDIR
source "$(dirname "$0")/lib.sh"

repo=$(repo_dir)
env_name=$(var IRIS_ENV)
root=$(var IRIS_DEPLOY_ROOT "/srv/argus-iris/$env_name")
IRIS_TAG=$(var IRIS_TAG); export IRIS_TAG
HOST_IP=$(var HOST_IP 127.0.0.1); export HOST_IP

if [ ! -f "$root/iris.yaml.next" ] && [ ! -f "$root/iris.yaml" ]; then
  echo "nothing rendered in $root: run render-config.sh first" >&2; exit 1
fi
export IRIS_CONFIG_FILE="$root/iris.yaml" IRIS_POLICY_FILE="$root/policy.yaml"

case "$env_name" in
  production)
    project=argus-iris file=broker.compose.yaml service=argus-iris
    # Only production gets tokens, in a file of its own that the broker reads at start (ADR-0011): never compose's
    # environment, which `docker inspect` shows, and never the suite file, which holds every service's secrets.
    secrets=$(var IRIS_SECRETS_DIR "$root/secrets"); export IRIS_SECRETS_DIR=$secrets
    ;;
  staging)
    project=argus-iris-staging file=broker.staging.compose.yaml service=argus-iris-staging
    IRIS_STAGING_PORT=$(var IRIS_PORT 8121); export IRIS_STAGING_PORT
    ;;
  *) echo "unknown environment: $env_name" >&2; exit 2 ;;
esac

# The Octopus step exports the tokens to this script; production keeps them for broker.env, and no environment gets
# them past here, so no docker or compose call sees one.
declare -A token=()
for t in ARGUS_GPU_BROKER_TOKEN IRIS_AGENT_TOKEN ARGUS_ADMIN_TOKEN RAG_CHAT_API_KEY; do
  if [ -n "${secrets:-}" ] && [ -n "${!t:-}" ]; then token[$t]=${!t}; fi
  unset "$t"
done

docker compose --progress quiet -p "$project" -f "$repo/deploy/$file" pull "$service"

# broker.env: root-owned, group argus (gid 8120, the image user's group), mode 640, the one shape argus_cortex.settings
# reads from a group-readable file. Written beside itself and renamed, so the broker never sees half a file. Only the
# names are printed. The broker copies its tokens in at start, so a changed file counts as a change below.
tokens_changed=0
if [ -n "${secrets:-}" ]; then
  install -d -m 0750 -g "$(var IRIS_SECRETS_GID 8120)" "$secrets"
  next=$(mktemp "$secrets/.broker.env.XXXXXX")
  chmod 0640 "$next"; chgrp "$(var IRIS_SECRETS_GID 8120)" "$next"
  names=()
  for t in ARGUS_GPU_BROKER_TOKEN IRIS_AGENT_TOKEN ARGUS_ADMIN_TOKEN RAG_CHAT_API_KEY; do
    if [ -n "${token[$t]:-}" ]; then printf '%s=%s\n' "$t" "${token[$t]}" >>"$next"; names+=("$t"); fi
  done
  if [ -f "$secrets/broker.env" ] && cmp -s "$secrets/broker.env" "$next"; then
    rm -f "$next"
  else
    mv -f "$next" "$secrets/broker.env"; tokens_changed=1
  fi
  echo "broker.env: ${names[*]:-no tokens}"
fi

# Swap only once the image is here, and file by file, so a retry of this step (a failed pull or up) picks up where it
# stopped: a file with no .next was already swapped in. `changed` stays 0 only when both files were rendered and are
# byte for byte the deployed ones; a retry cannot tell, so it counts as changed.
changed=$tokens_changed
for f in iris.yaml policy.yaml; do
  if [ -f "$root/$f.next" ]; then
    if [ -f "$root/$f" ] && cmp -s "$root/$f" "$root/$f.next"; then
      rm -f "$root/$f.next"
      continue
    fi
    changed=1
    if [ -f "$root/$f" ]; then cp -p "$root/$f" "$root/$f.prev"; fi
    mv "$root/$f.next" "$root/$f"
  else
    changed=1
    echo "$root/$f.next is gone: $f was already swapped in"
  fi
done

# Each file is bind-mounted by inode, so the mv above leaves a running container on the old one, and compose sees
# nothing to change when only the files did (the same image, a config-only release): recreate. With both files
# unchanged, leave it to compose, which recreates only for a new image or environment, so a release that changes
# nothing does not restart the broker.
recreate=()
if [ "$changed" = 1 ]; then recreate=(--force-recreate); else echo "config, policy and tokens unchanged: no forced restart"; fi
docker compose --progress quiet -p "$project" -f "$repo/deploy/$file" up -d "${recreate[@]}" "$service"
