#!/usr/bin/env bash
# Deploy vramstoker-agent on this host and wait until it serves this release (#65). Octopus runs it on every `vramstoker-agent`
# target, one at a time.
#   VRAMSTOKER_TAG=0.8.0 VRAMSTOKER_AGENT_NODE=rtx3090 scripts/deploy/deploy-agent.sh
# shellcheck source=lib.sh source-path=SCRIPTDIR
source "$(dirname "$0")/lib.sh"

repo=$(repo_dir)
VRAMSTOKER_TAG=$(var VRAMSTOKER_TAG); export VRAMSTOKER_TAG
VRAMSTOKER_AGENT_NODE=$(var VRAMSTOKER_AGENT_NODE); export VRAMSTOKER_AGENT_NODE
# This script uses these two itself, so it reads deploy/.env for them as compose does. The agent's other settings
# (VRAMSTOKER_AGENT_CONTAINERS, VRAMSTOKER_BROKER_URL, ...) are left to compose: one exported here reaches it, and one
# that is not comes from deploy/.env. Exporting an empty default would override that file.
HOST_IP=$(var HOST_IP "$(dotenv HOST_IP)"); export HOST_IP=${HOST_IP:-127.0.0.1}
# A host deployed as argus-iris keeps its token where it is (ADR-0033).
secrets_default=/etc/vramstoker-agent
if [ -s /etc/argus/iris-agent/token ] && [ ! -e "$secrets_default/token" ]; then secrets_default=/etc/argus/iris-agent; fi
VRAMSTOKER_AGENT_SECRETS_DIR=$(var VRAMSTOKER_AGENT_SECRETS_DIR "$(dotenv VRAMSTOKER_AGENT_SECRETS_DIR)")
export VRAMSTOKER_AGENT_SECRETS_DIR=${VRAMSTOKER_AGENT_SECRETS_DIR:-$secrets_default}
# The token goes to the agent in a file (ADR-0029). Unset here, so no docker or compose call below sees it.
token=${VRAMSTOKER_AGENT_TOKEN:-}; unset VRAMSTOKER_AGENT_TOKEN
token=$(trim "$token")  # a blank one is none
case $token in *[[:space:]]*) echo "VRAMSTOKER_AGENT_TOKEN holds whitespace: it is not one token" >&2; exit 2 ;; esac
# Compose would take a relative path from deploy/, this script from here.
case $VRAMSTOKER_AGENT_SECRETS_DIR in /*) ;; *) echo "VRAMSTOKER_AGENT_SECRETS_DIR must start with /" >&2; exit 2 ;; esac
file=$VRAMSTOKER_AGENT_SECRETS_DIR/token
if [ -d "$VRAMSTOKER_AGENT_SECRETS_DIR" ] && [ ! -x "$VRAMSTOKER_AGENT_SECRETS_DIR" ]; then
  echo "cannot look inside $VRAMSTOKER_AGENT_SECRETS_DIR: run this as root (sudo -E)" >&2; exit 1
fi

# Replace the running agent in place: reuse the compose project that owns the vramstoker-agent container (vramstoker
# where the root compose.yaml runs it, vramstoker-agent on hosts set up by hand), else a second project clashes on
# container_name. An agent deployed as argus-iris is called iris-agent (ADR-0033): it is removed below, once the new
# image and the token file are here, and the new one starts in the vramstoker project.
# A container that compose did not create (docker run) cannot be replaced by any project, and removing it here would
# lose whatever it was started with: stop and say so.
running="" old_agent=""
if has_container vramstoker-agent; then
  running=vramstoker-agent
elif has_container iris-agent; then
  running=iris-agent old_agent=iris-agent
fi
project=vramstoker
if [ -n "$running" ]; then
  owner=$(docker inspect "$running" --format '{{index .Config.Labels "com.docker.compose.project"}}')
  if [ -z "$owner" ]; then
    echo "the $running container on this host was not created by compose, so this deploy cannot replace it." >&2
    echo "Note its settings (docker inspect $running), remove it (docker rm -f $running), then retry." >&2
    exit 1
  fi
  if [ -z "$old_agent" ]; then project=$owner; fi
  # An agent deployed before the token file existed has its token in its environment only: replacing it without one
  # would quietly end its container actions and its announcements.
  if [ -z "$token" ] && [ ! -s "$file" ] &&
    docker inspect "$running" --format '{{range .Config.Env}}{{println .}}{{end}}' |
    grep -E '^(VRAMSTOKER|IRIS)_AGENT_TOKEN=.' >/dev/null; then
    echo "the running agent has a token in its environment and there is none in $file:" >&2
    echo "run this once with VRAMSTOKER_AGENT_TOKEN set to that token (the broker's), to move it there" >&2
    exit 1
  fi
fi
echo "compose project: $project"
docker compose --progress quiet -p "$project" -f "$repo/deploy/agent.compose.yaml" pull vramstoker-agent

image=$IMAGE_REPO:$VRAMSTOKER_TAG
if [ -n "$token" ] || [ -s "$file" ]; then
  status=0
  docker run --rm "$image" vramstoker agent-token --help >/dev/null 2>&1 || status=$?
  if [ "$status" != 0 ]; then
    echo "$image cannot read a token file (exit $status; 2 means a release from before it, 0.6.0 or older)." >&2
    echo "The running agent was left alone." >&2
    exit 1
  fi
fi

# Mode 600 and root's own, the one shape the agent reads. Written beside itself and renamed, so the agent never sees
# half a file. A run without a token leaves the file as it is.
if [ -n "$token" ]; then
  if ! install -d -m 0700 "$VRAMSTOKER_AGENT_SECRETS_DIR" || ! next=$(mktemp "$VRAMSTOKER_AGENT_SECRETS_DIR/.token.XXXXXX"); then
    echo "cannot write $file: run this as root (sudo -E)" >&2; exit 1
  fi
  printf '%s\n' "$token" >"$next"  # mktemp made it mode 600
  # Verify as the agent will (root with no capability) BEFORE replacing the live token file.
  if ! docker run --rm --user root --cap-drop ALL --network none -v "$VRAMSTOKER_AGENT_SECRETS_DIR:/token:ro" "$image" \
    test -r "/token/$(basename "$next")"; then
    rm -f "$next"
    echo "the agent could not read $file: run this as root (sudo -E). The running agent was left alone." >&2; exit 1
  fi
  mv -f "$next" "$file"
  echo "agent token: in $file"
elif [ -s "$file" ]; then
  echo "agent token: none given, $file left as it is"
else
  echo "agent token: none given and none in $file: this agent takes no container actions and does not announce itself"
fi
if [ -n "$old_agent" ]; then
  docker stop "$old_agent" >/dev/null
  echo "stopped the $old_agent container while starting vramstoker-agent"
fi
# Always a new container: the agent reads the file at start only, and compose does not see that it changed.
if ! docker compose --progress quiet -p "$project" -f "$repo/deploy/agent.compose.yaml" up -d --no-build --force-recreate vramstoker-agent; then
  if [ -n "$old_agent" ]; then
    echo "vramstoker-agent failed to start: leaving $old_agent intact and restarting it" >&2
    docker start "$old_agent" >/dev/null || true
  fi
  exit 1
fi

health=$(wait_health "http://$(local_ip):9110/health" 60)
version=$(json_get version <<<"$health")
[ "$version" = "$VRAMSTOKER_TAG" ] || { echo "agent reports $version, expected $VRAMSTOKER_TAG" >&2; exit 1; }
# A token the agent could not use (a file it refuses) leaves it healthy but unable to act or announce itself.
if [ -n "$token" ] && [ "$(json_get actions_enabled <<<"$health")" != true ]; then
  echo "the agent did not take its token from $VRAMSTOKER_AGENT_SECRETS_DIR/token: see docker logs vramstoker-agent" >&2; exit 1
fi
if [ -n "$old_agent" ]; then
  docker rm -f "$old_agent" >/dev/null
  echo "removed the $old_agent container: vramstoker-agent replaces it"
fi
echo "vramstoker-agent $version healthy on $VRAMSTOKER_AGENT_NODE"
