#!/bin/sh
# Installs vramstoker from the published image, or joins this GPU machine to a broker you already run.
#
#   sh install.sh                  broker, dashboard and (with an NVIDIA GPU) its agent, in ~/vramstoker
#   VRAMSTOKER_AGENT_TOKEN=TOKEN sh install.sh agent --broker http://HOST:8120        another GPU machine
#
# Options:  --lan / --local   let other machines reach the broker, or not (asked when neither is given)
#           --broker-only     no agent here
#           --dir DIR         where the files go (default ~/vramstoker)
#           --address IP      this machine's address, as other machines reach it
#           --node NAME       agent mode: the node name (default: this machine's host name)
#
# Running it again keeps your vramstoker.yaml, policy.yaml and .env, and updates the containers.
# It installs no drivers and changes nothing outside DIR and Docker.
#
# An install made when this was argus-iris (in ~/iris) is moved over where it is: its settings, config, tokens and
# registrations are kept, and IRIS_* variables are read as VRAMSTOKER_*.
set -eu

for old in $(env | sed -n 's/^\(IRIS_[A-Z0-9_]*\)=.*/\1/p'); do
    new=VRAMSTOKER_${old#IRIS_}
    eval "[ -n \"\${$new:-}\" ] || export $new=\"\$$old\""
done

BASE_URL=${VRAMSTOKER_BASE_URL:-https://raw.githubusercontent.com/smk762/vramstoker/main/deploy/standalone}
IMAGE_REPO=ghcr.io/smk762/vramstoker
TOOLKIT_URL=https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html

say() { printf '%s\n' "$*"; }
die() {
    printf 'install: %s\n' "$*" >&2
    exit 1
}
need() { command -v "$1" >/dev/null 2>&1 || die "$1 is not installed. $2"; }

# The setting from the environment, else from .env, else the default.
setting() { # NAME DEFAULT
    eval "value=\${$1:-}"
    if [ -z "$value" ] && [ -f .env ]; then value=$(sed -n "s/^$1=//p" .env | tail -n 1 | tr -d "\r\"'"); fi
    printf '%s' "${value:-$2}"
}

remember() { # NAME VALUE: set one line of .env, keeping the others
    touch .env
    grep -v "^$1=" .env >.env.new || true
    printf '%s=%s\n' "$1" "$2" >>.env.new
    cat .env.new >.env
    rm .env.new
}

lan_address() { # [TOWARDS]: the address this machine uses to reach TOWARDS
    if command -v ip >/dev/null 2>&1; then
        ip -4 route get "${1:-192.0.2.1}" 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n 1
    elif command -v ipconfig >/dev/null 2>&1; then
        ipconfig getifaddr en0 2>/dev/null || true
    fi
}

check_docker() {
    need docker "Install Docker: https://docs.docker.com/engine/install/"
    docker info >/dev/null 2>&1 ||
        die "cannot talk to Docker. Start it, or add yourself to the docker group (sudo usermod -aG docker \$USER, then log in again)."
}

has_gpu() { command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1; }

listening() { # PORT
    command -v ss >/dev/null 2>&1 && ss -ltnH 2>/dev/null | awk '{print $4}' | grep -q ":$1\$"
}

check_gpu_in_docker() { # IMAGE
    docker image inspect "$1" >/dev/null 2>&1 || docker pull -q "$1" >/dev/null || die "could not pull $1"
    say "Checking that containers can see the GPU..."
    if ! out=$(docker run --rm --gpus all -e NVIDIA_DRIVER_CAPABILITIES=utility "$1" nvidia-smi -L 2>&1); then
        say "$out" >&2
        die "this machine has an NVIDIA GPU, but Docker cannot give it to a container.
Install the NVIDIA Container Toolkit ($TOOLKIT_URL), then:
    sudo nvidia-ctk runtime configure --runtime=docker
    sudo systemctl restart docker
and run this script again."
    fi
}

wait_for() { # URL [TEXT]: until it answers, with TEXT in the answer
    tries=0
    until curl -fsS -m 3 "$1" 2>/dev/null | grep -q "${2:-.}"; do
        tries=$((tries + 1))
        [ "$tries" -lt "${VRAMSTOKER_WAIT_TRIES:-60}" ] || return 1
        sleep 1
    done
}

install_agent() {
    [ -n "$broker" ] && [ -n "$token" ] || die "agent mode needs --broker http://HOST:8120 and the token in VRAMSTOKER_AGENT_TOKEN or --token-file"
    broker=${broker%/}
    case $broker in http://* | https://*) ;; *) die "--broker needs http:// or https://, not $broker" ;; esac
    check_docker
    has_gpu || die "no NVIDIA GPU found here (nvidia-smi -L). The agent needs one."
    curl -fsS -m 5 "$broker/health" >/dev/null 2>&1 ||
        die "cannot reach the broker at $broker. Was it installed with --lan, and does its firewall allow the port?"

    name=${VRAMSTOKER_AGENT_NAME:-vramstoker-agent}
    port=${VRAMSTOKER_AGENT_PORT:-9110}
    for other in "$name" iris-agent; do # iris-agent: one joined before the rename
        if docker container inspect "$other" >/dev/null 2>&1; then
            die "a container called $other already exists here, so this machine has an agent already.
An agent reports to one broker: two brokers would hand out the same VRAM.
To update that agent, or to move this machine to $broker: docker rm -f $other, then run this again."
        fi
    done
    if listening "$port"; then
        die "port $port is in use here: another vramstoker agent? One machine needs only one."
    fi

    if [ -z "$node" ]; then
        node=$(hostname | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9._\n-' '-' | sed 's/^[._-]*//' | cut -c1-63)
    fi
    if [ -z "$address" ]; then
        host=${broker#*://}
        host=${host%%[:/]*}
        address=$(lan_address "$host")
        [ -n "$address" ] || address=$(lan_address)
    fi
    [ -n "$address" ] || die "could not work out this machine's address: pass --address IP"
    case $node in
    "" | [!a-z0-9]* | *[!a-z0-9._-]*) die "a node name has lower-case letters, digits, dots and dashes: pass --node NAME" ;;
    esac
    agent_url=http://$address:$port
    # One object per node, "name" first and "agent_url" next (models.NodeState).
    nodes=$(curl -fsS -m 5 "$broker/nodes") || die "cannot list the broker's nodes"
    nodes=$(printf '%s' "$nodes" | tr -d ' \n')
    case $nodes in
    *"\"name\":\"$node\",\"agent_url\":\"$agent_url\""*) ;; # this machine, joined before
    *"\"name\":\"$node\","*)
        die "the broker already has a node called $node. Pass --node with another name. If it is this machine
at an old address, forget it first on the dashboard's Manage tab."
        ;;
    esac

    # The agent runs the broker's release. `latest` may be another one, so it is never a silent stand-in for a version
    # that could not be read (no reply, or a development build's version).
    tag=${VRAMSTOKER_TAG:-}
    if [ -z "$tag" ]; then
        health=$(curl -fsS -m 5 "$broker/health") || die "cannot read the broker's version from $broker/health.
Set VRAMSTOKER_TAG to the image tag the agent should run (the broker's release)."
        tag=$(printf '%s' "$health" | sed -n 's/.*"version": *"\([0-9]*\.[0-9]*\.[0-9]*\)".*/\1/p')
        [ -n "$tag" ] || die "the broker at $broker does not say which release it runs.
Set VRAMSTOKER_TAG to the image tag the agent should run (the broker's release)."
    fi
    image=$IMAGE_REPO:$tag
    # A release from before the rename was published as argus-iris only, and its agent takes other settings.
    docker image inspect "$image" >/dev/null 2>&1 || docker pull -q "$image" >/dev/null 2>&1 ||
        die "there is no $image. If the broker at $broker still runs argus-iris (a release from before
the rename to vramstoker), update it first: run this installer on the broker's machine. Then run this again."
    check_gpu_in_docker "$image"

    # The token goes in on standard input and stays in a volume, so `docker inspect` does not show it (ADR-0029).
    secrets=$name-token
    status=0
    docker run --rm "$image" vramstoker agent-token --help >/dev/null 2>&1 || status=$?
    case $status in 0 | 2) ;; *) die "could not run $image (docker run exited $status)" ;; esac
    if [ "$status" = 0 ]; then # 2: no such command, a release from before it
        printf '%s\n' "$token" | docker run --rm -i --user root --cap-drop ALL --network none \
            -v "$secrets:/etc/vramstoker-agent" "$image" vramstoker agent-token >/dev/null ||
            die "could not save the agent token in the Docker volume $secrets"
        set -- -v "$secrets:/etc/vramstoker-agent:ro" -e VRAMSTOKER_AGENT_TOKEN_FILE=/etc/vramstoker-agent/token
    else
        say "This broker's release keeps the agent token in the container's environment (docker inspect shows it)."
        say "To change that, update the broker, remove this agent (docker rm -f $name) and run this again."
        set -- -e VRAMSTOKER_AGENT_TOKEN
    fi
    # The same container the dashboard's "Add a GPU host" command starts (ui/pair.js). The port is published on one
    # address only: the agent holds the Docker socket.
    say "Starting the agent as $node, listening on $address:$port only."
    VRAMSTOKER_AGENT_TOKEN=$token docker run -d --name "$name" --restart unless-stopped \
        --user root --gpus all --pid host --cgroupns host \
        --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges \
        -p "$address:$port:9110" \
        -v /var/run/docker.sock:/var/run/docker.sock -v /sys/fs/cgroup:/sys/fs/cgroup:ro \
        -e NVIDIA_DRIVER_CAPABILITIES=utility,compute \
        -e "VRAMSTOKER_AGENT_NODE=$node" \
        "$@" \
        -e "VRAMSTOKER_BROKER_URL=$broker" \
        -e "VRAMSTOKER_AGENT_URL=$agent_url" \
        "$image" vramstoker agent >/dev/null || {
        docker rm -f "$name" >/dev/null 2>&1 || true
        docker volume rm "$secrets" >/dev/null 2>&1 || true
        die "Docker could not start the agent (see above). Is $address one of this machine's addresses?"
    }

    say "Waiting for the broker to see $node..."
    # "node":true in the health reply's agents map: listed, and read.
    wait_for "$broker/health" "\"$(printf '%s' "$node" | sed 's/\./\\./g')\": *true" || {
        docker logs --tail 20 "$name" >&2 || true
        docker rm -f "$name" >/dev/null 2>&1 || true # so that running this again works
        docker volume rm "$secrets" >/dev/null 2>&1 || true
        die "the broker cannot read $node, so the agent was removed again. The log above says why.
announce_failed: a firewall on the broker's machine is blocking port ${broker##*:}. Otherwise check that the broker
can reach $address:$port, and see docs/operating.md, \"Pairing a GPU machine\".
If $address is the wrong address, forget $node on the dashboard's Manage tab before running this with --address."
    }
    say "Done: $node is on the broker's dashboard, $broker/ui/"
}

BROKER_ONLY_CONFIG='nodes: {}
services: []
admission: observe'

# An install made as argus-iris: .env names its settings IRIS_*, the config is iris.yaml, and the compose project was
# "iris", with the broker's tokens and registrations in the volume iris_iris-state.
adopt_old_files() {
    if [ -f .env ] && grep -q '^IRIS_' .env; then
        sed 's/^IRIS_/VRAMSTOKER_/' .env >.env.new
        cat .env.new >.env
        rm .env.new
    fi
    if [ -f iris.yaml ] && [ ! -e vramstoker.yaml ]; then mv iris.yaml vramstoker.yaml; fi
}

adopt_old_state() { # IMAGE: stop the old containers and copy their volume, once. The old volume is kept.
    old_volume=iris_iris-state new_volume=vramstoker_vramstoker-state
    docker volume inspect "$old_volume" >/dev/null 2>&1 || return 0
    if [ -n "$(docker compose -p iris ps -aq 2>/dev/null)" ]; then
        say "Moving this install from argus-iris to vramstoker (its tokens and registrations are kept)..."
        docker compose -p iris down --remove-orphans >/dev/null 2>&1 || die "could not stop the argus-iris containers"
    fi
    docker volume inspect "$new_volume" >/dev/null 2>&1 && return 0
    docker volume create --label com.docker.compose.project=vramstoker \
        --label com.docker.compose.volume=vramstoker-state "$new_volume" >/dev/null &&
        docker run --rm --user root --network none -v "$old_volume:/from:ro" -v "$new_volume:/to" "$1" \
            cp -a /from/. /to/ || {
        docker volume rm "$new_volume" >/dev/null 2>&1 || true
        die "could not copy the old install's state from the Docker volume $old_volume"
    }
}

fetch() { # NAME: to NAME.new, so a download cut short leaves nothing in place
    curl -fsSL "$BASE_URL/$1" -o "$1.new" || die "could not download $1"
}

fresh_config() { # AGENT_PORT: write an vramstoker.yaml that fits this machine
    if [ "$with_agent" = no ]; then
        printf '%s\n' "$BROKER_ONLY_CONFIG" >vramstoker.yaml
        return
    fi
    fetch vramstoker.yaml
    sed "s|http://127.0.0.1:9110|http://127.0.0.1:$1|" vramstoker.yaml.new >vramstoker.yaml.fit
    mv vramstoker.yaml.fit vramstoker.yaml.new
    found=0
    for probe in ollama:11434 comfyui:8188; do
        if curl -s -m 2 -o /dev/null "http://127.0.0.1:${probe#*:}/" 2>/dev/null; then
            say "Found ${probe%:*} on port ${probe#*:}."
            found=$((found + 1))
        else
            sed "/id: ${probe%:*},/d" vramstoker.yaml.new >vramstoker.yaml.tmp
            mv vramstoker.yaml.tmp vramstoker.yaml.new
        fi
    done
    if [ "$found" = 0 ]; then
        sed 's/^services:$/services: []/' vramstoker.yaml.new >vramstoker.yaml.tmp
        mv vramstoker.yaml.tmp vramstoker.yaml.new
        say "No Ollama or ComfyUI is running here. Add services later in the dashboard's Manage tab."
    fi
    mv vramstoker.yaml.new vramstoker.yaml
}

install_broker() {
    check_docker
    docker compose version >/dev/null 2>&1 || die "Docker Compose is missing. Install the docker compose plugin."
    need curl "Install curl."

    mkdir -p "$dir"
    cd "$dir"
    [ ! -e .git ] || die "$dir is a git checkout: pick another directory with --dir"
    adopt_old_files

    [ "$broker_only" = no ] || remember VRAMSTOKER_AGENT off
    with_agent=no
    if [ "$(setting VRAMSTOKER_AGENT on)" != off ]; then
        if has_gpu; then
            with_agent=yes
        else
            say "No NVIDIA GPU here: installing the broker and dashboard only."
        fi
    fi
    # iris-agent: one joined to another broker before the rename.
    for other in "${VRAMSTOKER_AGENT_NAME:-vramstoker-agent}" iris-agent; do
        if [ "$with_agent" = yes ] && docker container inspect "$other" >/dev/null 2>&1; then
            die "this machine already has an agent ($other), which reports to another broker.
Use that broker, or remove it (docker rm -f $other), or add --broker-only."
        fi
    done

    tag=$(setting VRAMSTOKER_TAG latest)
    [ "$with_agent" = no ] || check_gpu_in_docker "$IMAGE_REPO:$tag"
    port=$(setting VRAMSTOKER_PORT 8120)
    agent_port=$(setting VRAMSTOKER_AGENT_PORT 9110)

    fetch compose.yaml
    if [ -f compose.yaml ] && ! cmp -s compose.yaml compose.yaml.new; then
        cp compose.yaml compose.yaml.bak
        say "compose.yaml has changed; the old one is now compose.yaml.bak."
    fi
    mv compose.yaml.new compose.yaml
    if docker volume inspect iris_iris-state >/dev/null 2>&1; then
        docker pull -q "$IMAGE_REPO:$tag" >/dev/null || die "could not pull $IMAGE_REPO:$tag"
        adopt_old_state "$IMAGE_REPO:$tag"
    fi
    ours=$(docker compose ps -q broker 2>/dev/null || true)
    if [ -z "$ours" ] && listening "$port"; then
        die "port $port is already in use: is vramstoker installed here another way? Stop it, or set VRAMSTOKER_PORT."
    fi
    if [ ! -f policy.yaml ]; then
        fetch policy.yaml
        mv policy.yaml.new policy.yaml
    fi
    # A broker-only file this script wrote, on a machine that can now run an agent, is written again.
    if [ "$with_agent" = yes ] && [ -f vramstoker.yaml ] && [ "$(cat vramstoker.yaml)" = "$BROKER_ONLY_CONFIG" ]; then
        rm vramstoker.yaml
    fi
    if [ ! -f vramstoker.yaml ]; then
        fresh_config "$agent_port"
    elif [ "$with_agent" = yes ] && grep -q '^nodes: *{}' vramstoker.yaml; then
        say "Your vramstoker.yaml has no nodes, so no agent is started here. Add gpu0 as deploy/standalone/vramstoker.yaml does."
        with_agent=no
    elif [ "$with_agent" = yes ]; then
        sed "s|\(agent_url: http://127.0.0.1:\)[0-9]*|\1$agent_port|" vramstoker.yaml >vramstoker.yaml.new
        cat vramstoker.yaml.new >vramstoker.yaml
        rm vramstoker.yaml.new
    fi

    bind=$(setting VRAMSTOKER_BIND "")
    chosen=$expose
    if [ "$expose" = yes ]; then
        bind=0.0.0.0
    elif [ "$expose" = no ]; then
        bind=127.0.0.1
    elif [ -z "$bind" ]; then
        bind=127.0.0.1
        # Piped from curl, stdin is this script, so ask the terminal. With none, stay private.
        chosen=default
        if (: </dev/tty) 2>/dev/null; then
            printf '\nWill other machines use this broker (Home Assistant, a wall tablet, more GPU hosts)?\n'
            printf 'Yes lets anyone on your network read the dashboard, and advertises it there; changes still\n'
            printf 'need a token. [y/N] '
            read -r answer </dev/tty || answer=""
            case $answer in [Yy]*) bind=0.0.0.0 ;; esac
        fi
    fi
    remember VRAMSTOKER_BIND "$bind"
    # Advertised, Home Assistant finds the broker itself. A value you set stays until you choose --lan or --local.
    if [ -n "$chosen" ] || ! grep -q '^VRAMSTOKER_ZEROCONF=' .env; then
        [ "$bind" = 127.0.0.1 ] && zeroconf="" || zeroconf=1
        remember VRAMSTOKER_ZEROCONF "$zeroconf"
    else
        zeroconf=$(sed -n 's/^VRAMSTOKER_ZEROCONF=//p' .env | tail -n 1)
    fi
    for name in VRAMSTOKER_PORT VRAMSTOKER_AGENT_PORT VRAMSTOKER_TAG; do
        eval "value=\${$name:-}"
        [ -z "$value" ] || remember "$name" "$value"
    done

    # Compose prefers the shell's variables to .env: hand it what was decided here.
    export VRAMSTOKER_BIND="$bind" VRAMSTOKER_ZEROCONF="$zeroconf"

    say "Starting vramstoker..."
    docker compose pull -q
    if [ "$with_agent" = yes ]; then
        docker compose up -d
    else
        docker compose up -d broker
    fi

    local_host=$bind
    [ "$bind" != 0.0.0.0 ] || local_host=127.0.0.1
    url=http://$local_host:$port
    wait_for "$url/health" || {
        docker compose logs --tail 30 broker >&2 || true
        die "the broker did not answer at $url/health. Its log is above."
    }
    [ -n "$(docker compose ps -q --status running broker)" ] || {
        docker compose logs --tail 30 broker >&2 || true
        die "the broker is not running: something else answered at $url. Its log is above."
    }
    if [ "$with_agent" = yes ]; then
        say "Waiting for the first GPU reading..."
        wait_for "$url/health" '"gpu0": *true' ||
            say "The broker cannot read the GPU yet. See why with: cd $dir && docker compose logs agent"
    fi
    finish
}

finish() {
    shown=$local_host
    if [ "$bind" = 0.0.0.0 ]; then
        [ -n "$address" ] || address=$(lan_address)
        shown=${address:-THIS-MACHINE}
    fi
    public=http://$shown:$port

    say ""
    say "vramstoker is running: $public/ui/"
    ! grep -q '^admission: *observe' vramstoker.yaml ||
        say "It only watches: nothing is queued or unloaded until you turn that on."
    say ""
    say "The dashboard asks for a token when you change something. In $dir:"
    say "    docker compose exec broker vramstoker token              # warm, unload, leases"
    say "    docker compose exec broker vramstoker token --operator   # the Manage and Connect tabs"

    if [ "$bind" = 127.0.0.1 ]; then
        say ""
        say "Only this machine can reach it. For Home Assistant or more GPU machines, run this again with --lan."
        return
    fi

    operator=$(docker compose exec -T broker vramstoker token --operator 2>/dev/null | tr -d '\r\n') || operator=""
    agent_token=""
    if [ -n "$operator" ]; then
        # The token goes to curl on stdin, not on its command line.
        agent_token=$(printf 'header = "Authorization: Bearer %s"\n' "$operator" |
            curl -fsS -m 10 -X POST -K - "$url/operator/pairing" |
            sed -n 's/.*"token": *"\([^"]*\)".*/\1/p') || agent_token=""
    fi
    say ""
    if [ -n "$agent_token" ]; then
        say "Another GPU machine: run this on it. It holds a secret, so treat it like a password."
        say "    curl -fsSL $BASE_URL/install.sh | VRAMSTOKER_AGENT_TOKEN=$agent_token sh -s -- agent --broker $public"
    else
        say "Another GPU machine: the dashboard's Connect tab has the command."
    fi
    say ""
    firewall_hint
    say "Home Assistant:"
    say "    1. Add the integration (HACS): https://my.home-assistant.io/redirect/hacs_repository/?owner=smk762&repository=argus-iris-homeassistant&category=integration"
    say "       Restart, then accept the broker it discovers, or enter $public"
    say "    2. The dashboard on a tablet: Settings > Dashboards > Add dashboard > Webpage, $public/ui/"
}

firewall_hint() { # other machines cannot get in through a firewall, and only root can open it
    command -v systemctl >/dev/null 2>&1 || return 0
    if systemctl is-active --quiet ufw 2>/dev/null; then
        say "This machine runs the ufw firewall. If others cannot connect:  sudo ufw allow $port/tcp"
    elif systemctl is-active --quiet firewalld 2>/dev/null; then
        say "This machine runs firewalld. If others cannot connect:  sudo firewall-cmd --add-port=$port/tcp --permanent && sudo firewall-cmd --reload"
    fi
    say ""
}

main() {
    mode=broker dir=${VRAMSTOKER_DIR:-} expose="" broker_only=no
    broker="" token=${VRAMSTOKER_AGENT_TOKEN:-} node="" address=""
    [ "${1:-}" != agent ] || {
        mode=agent
        shift
    }
    while [ $# -gt 0 ]; do
        case $1 in
        --lan) expose=yes ;;
        --local) expose=no ;;
        --broker-only) broker_only=yes ;;
        --dir | --broker | --node | --address)
            [ $# -ge 2 ] || die "$1 needs a value"
            eval "${1#--}=\$2"
            shift
            ;;
        --token)
            [ $# -ge 2 ] || die "$1 needs a value"
            printf 'install: warning: --token puts the pairing token in argv and shell history; prefer --token-file or VRAMSTOKER_AGENT_TOKEN\n' >&2
            token=$2
            shift
            ;;
        --token-file)
            [ $# -ge 2 ] || die "$1 needs a value"
            if [ "$2" = - ]; then
                token=$(cat)
            else
                [ -r "$2" ] || die "cannot read token file: $2"
                token=$(cat "$2")
            fi
            token=$(printf '%s' "$token" | tr -d '\r\n')
            [ -n "$token" ] || die "token file is empty: $2"
            shift
            ;;
        -h | --help)
            say "install.sh [--lan|--local] [--broker-only] [--dir DIR] [--address IP]"
            say "install.sh agent --broker URL [--token-file FILE | --token TOKEN] [--node NAME] [--address IP]"
            say "  (prefer VRAMSTOKER_AGENT_TOKEN or --token-file FILE so the pairing token stays out of argv)"
            return
            ;;
        *) die "unknown option $1 (see --help)" ;;
        esac
        shift
    done
    if [ -z "$dir" ]; then
        dir=$HOME/vramstoker
        # An install from before the rename stays where it is.
        if [ ! -e "$dir" ] && [ -f "$HOME/iris/compose.yaml" ]; then dir=$HOME/iris; fi
    fi
    if [ "$mode" = agent ]; then
        need curl "Install curl."
        install_agent
    else
        install_broker
    fi
}

# Last line, so a download cut short runs nothing.
main "$@"
