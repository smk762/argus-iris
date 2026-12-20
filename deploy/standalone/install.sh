#!/bin/sh
# Installs iris from the published image, or joins this GPU machine to a broker you already run.
#
#   sh install.sh                  broker, dashboard and (with an NVIDIA GPU) its agent, in ~/iris
#   sh install.sh agent --broker http://HOST:8120 --token TOKEN        another GPU machine
#
# Options:  --lan / --local   let other machines reach the broker, or not (asked when neither is given)
#           --broker-only     no agent here
#           --dir DIR         where the files go (default ~/iris)
#           --address IP      this machine's address, as other machines reach it
#           --node NAME       agent mode: the node name (default: this machine's host name)
#
# Running it again keeps your iris.yaml, policy.yaml and .env, and updates the containers.
# It installs no drivers and changes nothing outside DIR and Docker.
set -eu

BASE_URL=${IRIS_BASE_URL:-https://raw.githubusercontent.com/smk762/argus-iris/main/deploy/standalone}
IMAGE_REPO=ghcr.io/smk762/argus-iris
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
    if [ -z "$value" ] && [ -f .env ]; then value=$(sed -n "s/^$1=//p" .env | tail -n 1); fi
    printf '%s' "${value:-$2}"
}

remember() { # NAME VALUE: set one line of .env, keeping the others
    touch .env
    grep -v "^$1=" .env >.env.new || true
    printf '%s=%s\n' "$1" "$2" >>.env.new
    mv .env.new .env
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

check_gpu_in_docker() { # IMAGE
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
        [ "$tries" -lt "${IRIS_WAIT_TRIES:-60}" ] || return 1
        sleep 1
    done
}

install_agent() {
    [ -n "$broker" ] && [ -n "$token" ] || die "agent mode needs --broker http://HOST:8120 and --token TOKEN"
    broker=${broker%/}
    check_docker
    has_gpu || die "no NVIDIA GPU found here (nvidia-smi -L). The agent needs one."
    curl -fsS -m 5 "$broker/health" >/dev/null 2>&1 ||
        die "cannot reach the broker at $broker. Was it installed with --lan, and does its firewall allow the port?"

    name=${IRIS_AGENT_NAME:-iris-agent}
    port=${IRIS_AGENT_PORT:-9110}
    if docker inspect "$name" >/dev/null 2>&1; then
        die "a container called $name already exists here, so this machine has an agent already.
An agent reports to one broker: two brokers would hand out the same VRAM.
To move this machine to $broker, remove it first (docker rm -f $name) and run this again."
    fi
    if command -v ss >/dev/null 2>&1 && ss -ltnH 2>/dev/null | awk '{print $4}' | grep -q ":$port\$"; then
        die "port $port is in use here: another iris agent? One machine needs only one."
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

    version=$(curl -fsS -m 5 "$broker/health" | sed -n 's/.*"version": *"\([0-9]*\.[0-9]*\.[0-9]*\)".*/\1/p')
    image=$IMAGE_REPO:${IRIS_TAG:-${version:-latest}}
    check_gpu_in_docker "$image"

    # The same container the dashboard's "Add a GPU host" command starts (ui/pair.js). The port is published on one
    # address only: the agent holds the Docker socket.
    IRIS_AGENT_TOKEN=$token docker run -d --name "$name" --restart unless-stopped \
        --user root --gpus all --pid host --cgroupns host \
        --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges \
        -p "$address:$port:9110" \
        -v /var/run/docker.sock:/var/run/docker.sock -v /sys/fs/cgroup:/sys/fs/cgroup:ro \
        -e NVIDIA_DRIVER_CAPABILITIES=utility,compute \
        -e "IRIS_AGENT_NODE=$node" \
        -e IRIS_AGENT_TOKEN \
        -e "IRIS_BROKER_URL=$broker" \
        -e "IRIS_AGENT_URL=http://$address:$port" \
        "$image" argus-iris agent >/dev/null

    say "Waiting for the broker to see $node..."
    # "node":true in the health reply's agents map: listed, and read.
    wait_for "$broker/health" "\"$(printf '%s' "$node" | sed 's/\./\\./g')\": *true" || {
        docker logs --tail 20 "$name" >&2 || true
        docker rm -f "$name" >/dev/null 2>&1 || true # so that running this again works
        die "the broker cannot read $node, so the agent was removed again. The log above says why.
announce_failed: a firewall on the broker's machine is blocking port ${broker##*:}. Otherwise check that the broker
can reach $address:$port, and see docs/operating.md, \"Pairing a GPU machine\"."
    }
    say "Done: $node is on the broker's dashboard, $broker/ui/"
}

fresh_config() { # AGENT_PORT: fit the downloaded iris.yaml to this machine
    if [ "$with_agent" = no ]; then
        printf 'nodes: {}\nservices: []\nadmission: observe\n' >iris.yaml
        return
    fi
    sed "s|http://127.0.0.1:9110|http://127.0.0.1:$1|" iris.yaml >iris.yaml.new
    found=0
    for probe in ollama:11434 comfyui:8188; do
        if curl -s -m 2 -o /dev/null "http://127.0.0.1:${probe#*:}/" 2>/dev/null; then
            say "Found ${probe%:*} on port ${probe#*:}."
            found=$((found + 1))
        else
            sed "/id: ${probe%:*},/d" iris.yaml.new >iris.yaml.tmp
            mv iris.yaml.tmp iris.yaml.new
        fi
    done
    if [ "$found" = 0 ]; then
        sed 's/^services:$/services: []/' iris.yaml.new >iris.yaml.tmp
        mv iris.yaml.tmp iris.yaml.new
        say "No Ollama or ComfyUI is running here. Add services later in the dashboard's Manage tab."
    fi
    mv iris.yaml.new iris.yaml
}

install_broker() {
    check_docker
    docker compose version >/dev/null 2>&1 || die "Docker Compose is missing. Install the docker compose plugin."
    need curl "Install curl."

    with_agent=no
    if [ "$broker_only" = no ]; then
        if has_gpu; then
            with_agent=yes
        else
            say "No NVIDIA GPU here: installing the broker and dashboard only."
        fi
    fi

    mkdir -p "$dir"
    cd "$dir"
    tag=$(setting IRIS_TAG latest)
    [ "$with_agent" = no ] || check_gpu_in_docker "$IMAGE_REPO:$tag"

    curl -fsSL "$BASE_URL/compose.yaml" -o compose.yaml || die "could not download compose.yaml"
    [ -f policy.yaml ] || curl -fsSL "$BASE_URL/policy.yaml" -o policy.yaml || die "could not download policy.yaml"
    port=$(setting IRIS_PORT 8120)
    agent_port=$(setting IRIS_AGENT_PORT 9110)
    if [ ! -f iris.yaml ]; then
        curl -fsSL "$BASE_URL/iris.yaml" -o iris.yaml || die "could not download iris.yaml"
        fresh_config "$agent_port"
    fi

    bind=$(setting IRIS_BIND "")
    if [ "$expose" = yes ]; then
        bind=0.0.0.0
    elif [ "$expose" = no ]; then
        bind=127.0.0.1
    elif [ -z "$bind" ]; then
        bind=127.0.0.1
        # Piped from curl, stdin is this script, so ask the terminal. With none, stay private.
        if (: </dev/tty) 2>/dev/null; then
            printf '\nWill other machines use this broker (Home Assistant, a wall tablet, more GPU hosts)?\n'
            printf 'Yes lets anyone on your network read the dashboard; changes still need a token. [y/N] '
            read -r answer </dev/tty || answer=""
            case $answer in [Yy]*) bind=0.0.0.0 ;; esac
        fi
    fi
    remember IRIS_BIND "$bind"
    [ "$bind" = 127.0.0.1 ] && zeroconf="" || zeroconf=1 # Home Assistant then finds the broker itself
    remember IRIS_ZEROCONF "$zeroconf"
    for name in IRIS_PORT IRIS_AGENT_PORT IRIS_TAG; do
        eval "value=\${$name:-}"
        [ -z "$value" ] || remember "$name" "$value"
    done

    say "Starting iris..."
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
    elif [ "$bind" != 127.0.0.1 ]; then
        shown=$bind
    fi
    public=http://$shown:$port

    say ""
    say "iris is running: $public/ui/"
    say "It only watches: nothing is queued or unloaded until you turn that on."
    say ""
    say "The dashboard asks for a token when you change something. In $dir:"
    say "    docker compose exec broker argus-iris token              # warm, unload, leases"
    say "    docker compose exec broker argus-iris token --operator   # the Manage and Connect tabs"

    if [ "$bind" = 127.0.0.1 ]; then
        say ""
        say "Only this machine can reach it. For Home Assistant or more GPU machines, run this again with --lan."
        return
    fi

    operator=$(docker compose exec -T broker argus-iris token --operator 2>/dev/null | tr -d '\r\n') || operator=""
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
        say "    curl -fsSL $BASE_URL/install.sh | sh -s -- agent --broker $public --token $agent_token"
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
    mode=broker dir=${IRIS_DIR:-$HOME/iris} expose="" broker_only=no
    broker="" token=${IRIS_AGENT_TOKEN:-} node="" address=""
    [ "${1:-}" != agent ] || {
        mode=agent
        shift
    }
    while [ $# -gt 0 ]; do
        case $1 in
        --lan) expose=yes ;;
        --local) expose=no ;;
        --broker-only) broker_only=yes ;;
        --dir | --broker | --token | --node | --address)
            [ $# -ge 2 ] || die "$1 needs a value"
            eval "${1#--}=\$2"
            shift
            ;;
        -h | --help)
            say "install.sh [--lan|--local] [--broker-only] [--dir DIR] [--address IP]"
            say "install.sh agent --broker URL --token TOKEN [--node NAME] [--address IP]"
            return
            ;;
        *) die "unknown option $1 (see --help)" ;;
        esac
        shift
    done
    if [ "$mode" = agent ]; then
        need curl "Install curl."
        install_agent
    else
        install_broker
    fi
}

# Last line, so a download cut short runs nothing.
main "$@"
