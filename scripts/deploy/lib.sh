# Shared by the deploy and runbook scripts (#65). They read plain environment variables only, so a script runs the same
# by hand as in an Octopus step. Octopus defines get_octopusvariable in the step's own shell, not in a script that
# step starts, so each step's inline script exports what these need first (.octopus/README.md, "Steps").
set -euo pipefail

# The variables these scripts took as argus-iris (ADR-0033): each IRIS_X is read as VRAMSTOKER_X where that one is
# unset, so an Octopus project or a shell set up before the rename runs them unchanged.
adopt_old_names() {
  local old new adopted=()
  for old in $(compgen -v IRIS_ || true); do
    new=VRAMSTOKER_${old#IRIS_}
    if [ -n "${!old}" ] && [ -z "${!new:-}" ]; then export "$new=${!old}"; adopted+=("$old"); fi
  done
  if [ "${#adopted[@]}" -gt 0 ]; then echo "read as VRAMSTOKER_*: ${adopted[*]}"; fi
}
adopt_old_names

IMAGE_REPO=ghcr.io/smk762/vramstoker

# Where the broker and the agent share one compose project (the root compose.yaml starts both as `vramstoker`), each of
# these scripts runs one compose file and compose calls the other's container an orphan, on stderr, which Octopus
# marks as a warning on a healthy step. They are not orphans.
export COMPOSE_IGNORE_ORPHANS=1

# var NAME [DEFAULT]: $NAME, else DEFAULT, else fail.
var() {
  local value=${!1:-}
  if [ -z "$value" ]; then
    if [ $# -ge 2 ]; then value=$2; else echo "missing variable: $1" >&2; exit 2; fi
  fi
  printf '%s' "$value"
}

# trim VALUE: without the space, tab or newline around it. A token that is only those is none.
trim() {
  local value=$1
  value=${value#"${value%%[![:space:]]*}"}
  printf '%s' "${value%"${value##*[![:space:]]}"}"
}

# dotenv NAME: what compose would take for $NAME from the .env beside the compose files, else nothing.
dotenv() {
  [ -f "$repo/deploy/.env" ] || return 0
  local value
  value=$(sed -n "s/^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}$1[[:space:]]*=//p" "$repo/deploy/.env" | tail -n 1)
  value=$(trim "$value")
  case $value in
    \"*)
      value=${value#\"}
      value=${value%%\"*}
      ;;
    \'*)
      value=${value#\'}
      value=${value%%\'*}
      ;;
    *)
      value=$(trim "${value%%[[:space:]]#*}")
      ;;
  esac
  printf '%s' "$value"
}

# output NAME VALUE [sensitive]: an Octopus output variable. set_octopusvariable only prints a service message to
# stdout, which Octopus reads from any process, so this writes that message itself (VRAMSTOKER_IN_OCTOPUS=1, set by
# the step). Pass "sensitive" as the third argument to mask the value in logs and mark it sensitive in Octopus.
output() {
  local enc_name enc_value sensitive_attr=""
  enc_name=$(printf '%s' "$1" | base64 -w0)
  enc_value=$(printf '%s' "$2" | base64 -w0)
  if [ "${3:-}" = "sensitive" ]; then
    echo "output $1=***"
    sensitive_attr=" sensitive='True'"
  else
    echo "output $1=$2"
  fi
  if [ -n "${VRAMSTOKER_IN_OCTOPUS:-}" ]; then
    echo "##octopus[setVariable name='$enc_name' value='$enc_value'$sensitive_attr]"
  fi
}

# deploy_root ENV: where this environment's rendered files live. A host deployed as argus-iris keeps its directory.
deploy_root() {
  local old=/srv/argus-iris/$1 new=/srv/vramstoker/$1
  if [ -z "${VRAMSTOKER_DEPLOY_ROOT:-}" ] && [ -d "$old" ] && [ ! -d "$new" ]; then new=$old; fi
  var VRAMSTOKER_DEPLOY_ROOT "$new"
}

# adopt_old_config ROOT: the config was iris.yaml before the rename. Rename what is there, once.
adopt_old_config() {
  local suffix
  for suffix in "" .prev; do
    if [ -f "$1/iris.yaml$suffix" ] && [ ! -e "$1/vramstoker.yaml$suffix" ]; then
      mv "$1/iris.yaml$suffix" "$1/vramstoker.yaml$suffix"
      echo "$1/iris.yaml$suffix is now vramstoker.yaml$suffix"
    fi
  done
}

# has_container NAME: whether this host has a container of that name, running or not.
has_container() { docker inspect --type container "$1" >/dev/null 2>&1; }

# The repository checkout or extracted source package: the directory holding deploy/.
repo_dir() {
  local here
  here=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
  var REPO_DIR "$here"
}

# local_ip: where to reach a port published on HOST_IP from this host. 0.0.0.0 (every interface) is a bind address,
# not one to call.
local_ip() {
  local ip
  ip=$(var HOST_IP 127.0.0.1)
  if [ "$ip" = 0.0.0.0 ]; then ip=127.0.0.1; fi
  printf '%s' "$ip"
}

# wait_health URL SECONDS: poll URL until it answers 2xx; print the body.
wait_health() {
  local url=$1 deadline=$((SECONDS + $2)) body
  until body=$(curl -fsS --max-time 3 "$url" 2>/dev/null); do
    if [ $SECONDS -ge $deadline ]; then echo "no healthy answer from $url after $2 s" >&2; return 1; fi
    sleep 2
  done
  printf '%s' "$body"
}

# json_get FIELD: a top-level field of the JSON on stdin (python3 is on every host; jq is not).
json_get() {
  python3 -c 'import json,sys; v=json.load(sys.stdin).get(sys.argv[1]); print(json.dumps(v) if isinstance(v,(dict,list,bool)) or v is None else v)' "$1"
}
