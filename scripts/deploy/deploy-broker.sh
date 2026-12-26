#!/usr/bin/env bash
# Swap in the config render-config.sh wrote and (re)start the broker for this environment (#65). Production is the
# real broker (deploy/broker.compose.yaml, project vramstoker, :8120); staging the report-only one
# (deploy/broker.staging.compose.yaml, project vramstoker-staging, :8121).
# shellcheck source=lib.sh source-path=SCRIPTDIR
source "$(dirname "$0")/lib.sh"

repo=$(repo_dir)
env_name=$(var VRAMSTOKER_ENV)
root=$(deploy_root "$env_name")
adopt_old_config "$root"
VRAMSTOKER_TAG=$(var VRAMSTOKER_TAG); export VRAMSTOKER_TAG
HOST_IP=$(var HOST_IP 127.0.0.1); export HOST_IP
VRAMSTOKER_ALLOWED_HOSTS=$(var VRAMSTOKER_ALLOWED_HOSTS ""); export VRAMSTOKER_ALLOWED_HOSTS

if [ ! -f "$root/vramstoker.yaml.next" ] && [ ! -f "$root/vramstoker.yaml" ]; then
  echo "nothing rendered in $root: run render-config.sh first" >&2; exit 1
fi
export VRAMSTOKER_CONFIG_FILE="$root/vramstoker.yaml" VRAMSTOKER_POLICY_FILE="$root/policy.yaml"

case "$env_name" in
  production)
    project=vramstoker file=broker.compose.yaml service=vramstoker old_container=argus-iris state=vramstoker-state
    # Only production gets tokens, in a file of its own that the broker reads at start (ADR-0011): never compose's
    # environment, which `docker inspect` shows, and never the suite file, which holds every service's secrets.
    secrets=$(var VRAMSTOKER_SECRETS_DIR "$root/secrets"); export VRAMSTOKER_SECRETS_DIR=$secrets
    ;;
  staging)
    project=vramstoker-staging file=broker.staging.compose.yaml service=vramstoker-staging
    old_container=argus-iris-staging state=vramstoker-staging-state
    VRAMSTOKER_STAGING_PORT=$(var VRAMSTOKER_PORT 8121); export VRAMSTOKER_STAGING_PORT
    # Agents with a token want one on /snapshot (ADR-0024). Staging gets the read token derived from it, which reads and
    # can do nothing else, never the agent token itself (vramstoker/agent_read.py).
    VRAMSTOKER_AGENT_TOKEN=$(trim "${VRAMSTOKER_AGENT_TOKEN:-}")  # as the agent's own file has it, or the two differ
    if [ -n "$VRAMSTOKER_AGENT_TOKEN" ]; then
      export VRAMSTOKER_AGENT_TOKEN
      VRAMSTOKER_AGENT_READ_TOKEN=$(python3 -c 'import hashlib, hmac, os; print(hmac.new(os.environ["VRAMSTOKER_AGENT_TOKEN"].encode(), b"argus-iris:agent-read:v1", hashlib.sha256).hexdigest())')
      export VRAMSTOKER_AGENT_READ_TOKEN
    fi
    ;;
  *) echo "unknown environment: $env_name" >&2; exit 2 ;;
esac

# Whoever runs this (an Octopus step, or you by hand) exports the tokens to it; production keeps them for broker.env,
# and no environment gets them past here, so no docker or compose call sees one.
TOKEN_NAMES=(ARGUS_GPU_BROKER_TOKEN VRAMSTOKER_OPERATOR_TOKEN VRAMSTOKER_AGENT_TOKEN ARGUS_ADMIN_TOKEN RAG_CHAT_API_KEY)
declare -A token=()
for t in "${TOKEN_NAMES[@]}"; do
  value=$(trim "${!t:-}")  # a blank one is none, so it never replaces the one in the file
  if [ -n "${secrets:-}" ] && [ -n "$value" ]; then token[$t]=$value; fi
  unset "$t"
done

docker compose --progress quiet -p "$project" -f "$repo/deploy/$file" pull "$service"

# broker.env: root-owned, group argus (gid 8120, the image user's group), mode 640, the one shape argus_cortex.settings
# reads from a group-readable file. Written beside itself and renamed, so the broker never sees half a file. Only the
# names are printed. The broker copies its tokens in at start, so a changed file counts as a change below. A run
# replaces only the tokens it is given: whatever else the file holds stays, so a run without them, or with some, never
# takes one away. Remove a token by editing the file.
tokens_changed=0
if [ -n "${secrets:-}" ] && [ "${#token[@]}" -eq 0 ]; then
  echo "broker.env: no tokens given, left as it is"
elif [ -n "${secrets:-}" ]; then
  install -d -m 0750 -g "$(var VRAMSTOKER_SECRETS_GID 8120)" "$secrets"
  old=""
  if [ -f "$secrets/broker.env" ]; then old=$(cat "$secrets/broker.env"); fi  # unreadable: stop here, replace nothing
  next=$(mktemp "$secrets/.broker.env.XXXXXX")
  chmod 0640 "$next"; chgrp "$(var VRAMSTOKER_SECRETS_GID 8120)" "$next"
  names=() kept=()
  # A line that sets $1, however argus_cortex.settings lets it be written (indented, `export`, spaces around the `=`).
  sets() { printf '^[[:space:]]*(export[[:space:]]+)?(%s)[[:space:]]*=' "$1"; }
  for t in "${TOKEN_NAMES[@]}"; do
    if [ -n "${token[$t]:-}" ]; then names+=("$t"); elif grep -qE "$(sets "$t")" <<<"$old"; then kept+=("$t"); fi
  done
  # The old file first, in its own order, less the lines that set a given token; the given tokens last. The broker
  # takes a name's last line, so a line the pattern misses (a no-break space, a lone CR) cannot outlive the new token,
  # and a first line keeps its place (a BOM stays where the parser accepts it).
  given=$(IFS='|'; printf '%s' "${names[*]}")
  if [ -n "$old" ]; then grep -vE "$(sets "$given")" <<<"$old" >>"$next" || true; fi
  for t in "${names[@]}"; do printf '%s=%s\n' "$t" "${token[$t]}" >>"$next"; done
  if [ -f "$secrets/broker.env" ] && cmp -s "$secrets/broker.env" "$next"; then
    rm -f "$next"
  else
    mv -f "$next" "$secrets/broker.env"; tokens_changed=1
  fi
  echo "broker.env: ${names[*]}${kept[*]:+ (kept from the file: ${kept[*]})}"
fi

# Swap only once the image is here, and file by file, so a retry of this step (a failed pull or up) picks up where it
# stopped: a file with no .next was already swapped in. `changed` stays 0 only when both files were rendered and are
# byte for byte the deployed ones; a retry cannot tell, so it counts as changed.
changed=$tokens_changed
for f in vramstoker.yaml policy.yaml; do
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
# A broker deployed as argus-iris (ADR-0033): another container name, compose project and state volume. Copy its
# state (registrations, announced nodes, generated tokens) into the new volume, then remove it, so the new one takes
# its port. The old volume is left where it is. Only when the new volume does not exist yet: a retry copies nothing.
if has_container "$old_container"; then
  old_volume=$(docker inspect --type container "$old_container" --format '{{range .Mounts}}{{if eq .Type "volume"}}{{.Name}}{{end}}{{end}}')
  new_volume=${project}_$state
  if ! docker volume inspect "$new_volume" >/dev/null 2>&1; then
    if [ -z "$old_volume" ]; then
      echo "$old_container has no named state volume to migrate into $new_volume: leaving $old_container intact so its state is not discarded" >&2
      exit 1
    fi
    docker stop "$old_container" >/dev/null
    docker volume create --label "com.docker.compose.project=$project" --label "com.docker.compose.volume=$state" \
      "$new_volume" >/dev/null
    if ! docker run --rm --user root --network none -v "$old_volume:/from:ro" -v "$new_volume:/to" \
      "$IMAGE_REPO:$VRAMSTOKER_TAG" cp -a /from/. /to/; then
      docker volume rm -f "$new_volume" >/dev/null 2>&1 || true
      docker start "$old_container" >/dev/null || true
      exit 1
    fi
    echo "state copied from $old_volume to $new_volume ($old_volume is kept)"
  fi
  docker rm -f "$old_container" >/dev/null
  echo "removed the $old_container container: $service replaces it"
fi

recreate=()
if [ "$changed" = 1 ]; then recreate=(--force-recreate); else echo "config, policy and tokens unchanged: no forced restart"; fi
docker compose --progress quiet -p "$project" -f "$repo/deploy/$file" up -d "${recreate[@]}" "$service"
