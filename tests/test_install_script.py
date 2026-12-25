"""deploy/standalone/install.sh, run for real against stand-ins for docker, nvidia-smi and curl."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy/standalone/install.sh"
STANDALONE = ROOT / "deploy/standalone"

pytestmark = pytest.mark.skipif(os.name != "posix" or not shutil.which("sh"), reason="needs a POSIX shell")

DOCKER = """#!/bin/sh
echo "$@" >>"$STUB_LOG"
case "$*" in
    "container inspect"*) [ -n "${STUB_HAS_AGENT:-}" ] || exit 1 ;;
    "image inspect"*) [ -z "${STUB_NO_IMAGE:-}" ] || exit 1 ;;
    "pull"*) [ -z "${STUB_NO_IMAGE:-}" ] || exit 1 ;;
    "volume inspect iris_iris-state") [ -n "${STUB_OLD_INSTALL:-}" ] || exit 1 ;;
    "volume inspect"*) exit 1 ;;
    *"-p iris ps -aq") [ -z "${STUB_OLD_INSTALL:-}" ] || echo old ;;
    "run -d"*) exit "${STUB_RUN_EXIT:-0}" ;;
    *"agent-token --help") exit "${STUB_PROBE_EXIT:-0}" ;;
    "run --rm -i"*) echo "stdin: $(cat)" >>"$STUB_LOG.stdin" ;;
    *"ps -q"*) echo abc ;;
    *"exec -T broker"*) echo op-tok ;;
esac
"""
# Downloads come from the checkout; the broker answers; nothing listens on the Ollama and ComfyUI ports unless said.
CURL = """#!/bin/sh
out="" url=""
while [ $# -gt 0 ]; do
    case $1 in
    -o) out=$2; shift 2 ;;
    -m | -X | -K) shift 2 ;;
    -*) shift ;;
    *) url=$1; shift ;;
    esac
done
case $url in
file://*) cp "${url#file://}" "$out" ;;
*:11434/*) [ -n "${STUB_OLLAMA:-}" ] ;;
*:8188/*) exit 7 ;;
*/health) echo "{\\"version\\":\\"${STUB_VERSION:-0.6.0}\\",\\"agents\\":{\\"gpu0\\":true,\\"box\\":${STUB_READS:-true}}}" ;;
*/operator/pairing) cat >/dev/null; echo '{"source":"generated","token":"agent-tok"}' ;;
*/nodes) [ -n "${STUB_NODES_EXIT:-}" ] && exit "$STUB_NODES_EXIT"; echo "[{\\"name\\":\\"taken\\",\\"agent_url\\":\\"${STUB_TAKEN_URL:-http://192.0.2.7:9110}\\"}]" ;;
esac
"""


@pytest.fixture
def run(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in {"docker": DOCKER, "curl": CURL, "nvidia-smi": "#!/bin/sh\n", "ss": "#!/bin/sh\n"}.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    log = tmp_path / "docker.log"
    log.touch()

    def _run(*args, **env):
        environ = {k: v for k, v in os.environ.items() if not k.startswith(("VRAMSTOKER_", "IRIS_", "STUB_"))}
        environ |= {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "VRAMSTOKER_DIR": str(tmp_path / "vramstoker"),
            "VRAMSTOKER_BASE_URL": f"file://{STANDALONE}",
            "VRAMSTOKER_WAIT_TRIES": "1",
            "STUB_LOG": str(log),
        } | env
        # A new session has no /dev/tty, as in an unattended install.
        done = subprocess.run(
            ["sh", str(SCRIPT), *args], env=environ, capture_output=True, text=True,
            stdin=subprocess.DEVNULL, start_new_session=True, timeout=60,
        )  # fmt: skip
        return done, log.read_text()

    return _run


def test_an_unattended_install_stays_private(run, tmp_path):
    done, docker = run()
    assert done.returncode == 0, done.stderr
    env_text = (tmp_path / "vramstoker/.env").read_text()
    assert re.search(r"^VRAMSTOKER_BIND=127\.0\.0\.1$", env_text, re.M)
    assert "compose up -d\n" in docker
    leaked = [done.stdout, done.stderr, env_text, (tmp_path / "vramstoker/vramstoker.yaml").read_text()]
    leaked += [p.read_text(errors="replace") for p in (tmp_path / "vramstoker").rglob("*") if p.is_file()]
    assert all("agent-tok" not in text for text in leaked)
    assert "services: []" in (tmp_path / "vramstoker/vramstoker.yaml").read_text()


def test_lan_prints_the_command_for_the_next_gpu_machine(run, tmp_path):
    done, _ = run("--lan", "--address", "192.0.2.5", STUB_OLLAMA="1")
    assert done.returncode == 0, done.stderr
    assert "VRAMSTOKER_AGENT_TOKEN=agent-tok sh -s -- agent --broker http://192.0.2.5:8120" in done.stdout
    assert "--token agent-tok" not in done.stdout
    config = (tmp_path / "vramstoker/vramstoker.yaml").read_text()
    assert "id: ollama," in config and "id: comfyui," not in config


def test_running_again_keeps_the_config_and_the_exposure(run, tmp_path):
    run("--lan", "--address", "192.0.2.5")
    config = tmp_path / "vramstoker/vramstoker.yaml"
    config.write_text("nodes: {}\nservices: []\n# mine\n")
    done, _ = run("--address", "192.0.2.5")
    assert done.returncode == 0, done.stderr
    assert config.read_text().endswith("# mine\n")
    assert "VRAMSTOKER_BIND=0.0.0.0" in (tmp_path / "vramstoker/.env").read_text()


def test_broker_only_starts_no_agent(run):
    done, docker = run("--broker-only")
    assert done.returncode == 0, done.stderr
    assert "compose up -d broker" in docker and "--gpus" not in docker


AGENT = (
    "agent",
    "--broker",
    "http://192.0.2.5:8120",
    "--token",
    "agent-tok",
    "--node",
    "box",
    "--address",
    "192.0.2.9",
)


def test_a_machine_with_an_agent_is_left_alone(run):
    done, docker = run(*AGENT, STUB_HAS_AGENT="1")
    assert done.returncode != 0 and "has an agent already" in done.stderr
    assert "run -d" not in docker and "rm -f" not in docker


def _flags_are_arguments(command: str, flags: str) -> bool:
    """True when every shell word of flags is its own argument of command.

    `flags in command` is not enough: "-e" is a substring of "--env", and "-v" of another flag's value.
    """
    tokens = shlex.split(command)
    want = shlex.split(flags)
    return bool(want) and all(flag in tokens for flag in want)


# `$` is not excluded. The old class stopped at a shell variable, so that whole flag line was never checked.
_PAIR_FLAGS = re.compile(r'^\s+"(-[^"]+)",$', re.M)


def test_the_agent_starts_like_the_dashboards_command(run, tmp_path):
    done, docker = run(*AGENT)
    assert done.returncode == 0, done.stderr
    # "-d" has to be its own argument: startswith("run -d") also matches "run -detach".
    started = next((line for line in docker.splitlines() if shlex.split(line)[:2] == ["run", "-d"]), None)
    assert started, docker
    matched = _PAIR_FLAGS.findall((ROOT / "src/vramstoker/ui/pair.js").read_text())
    assert matched, "pair.js flag lines were not extracted"
    for flags in matched + ["--name vramstoker-agent --restart unless-stopped"]:
        assert _flags_are_arguments(started, flags), flags
    tokens = shlex.split(started)
    assert "-p" in tokens and "192.0.2.9:9110:9110" in tokens and "ghcr.io/smk762/vramstoker:0.6.0" in tokens
    # The token goes in on standard input, to the volume the agent reads (ADR-0029): on no command line, in no variable.
    assert "agent-tok" not in docker.replace("agent-token", "")
    assert (tmp_path / "docker.log.stdin").read_text() == "stdin: agent-tok\n"
    assert "VRAMSTOKER_AGENT_TOKEN" not in tokens
    assert not any(t.startswith("VRAMSTOKER_AGENT_TOKEN=") for t in tokens)
    assert not any(
        tokens[i] in ("-e", "--env") and tokens[i + 1].split("=", 1)[0] == "VRAMSTOKER_AGENT_TOKEN"
        for i in range(len(tokens) - 1)
    )
    assert "vramstoker-agent-token:/etc/vramstoker-agent:ro" in tokens


def test_an_older_brokers_agent_still_gets_its_token(run):
    done, docker = run(*AGENT, STUB_PROBE_EXIT="2")
    assert done.returncode == 0, done.stderr
    started = next(shlex.split(line) for line in docker.splitlines() if line.startswith("run -d"))
    assert "VRAMSTOKER_AGENT_TOKEN" in started and "VRAMSTOKER_AGENT_TOKEN_FILE" not in " ".join(started)
    assert "docker inspect shows it" in done.stdout and "agent-tok" not in done.stdout


def test_a_broker_that_cannot_list_nodes_stops_the_join(run):
    done, docker = run(*AGENT, STUB_NODES_EXIT="7")
    assert done.returncode != 0 and "cannot list the broker's nodes" in done.stderr
    assert "run -d" not in docker


def test_a_docker_error_is_not_taken_for_an_older_release(run):
    done, docker = run(*AGENT, STUB_PROBE_EXIT="125")
    assert done.returncode != 0 and "exited 125" in done.stderr and "run -d" not in docker


def test_a_bare_flag_is_not_satisfied_by_a_substring():
    # The characters of a missing flag can still sit inside another argument, which used to pass `flags in started`.
    started = "run -detach --env KEEP=1 --volume /tmp/-v"
    assert "-e" in started and "-v" in started and started.startswith("run -d")
    assert not _flags_are_arguments(started, "-e")
    assert not _flags_are_arguments(started, "-v")
    assert shlex.split(started)[:2] != ["run", "-d"]
    present = "run -d -e NVIDIA_DRIVER_CAPABILITIES=utility,compute --name vramstoker-agent"
    assert _flags_are_arguments(present, "-e NVIDIA_DRIVER_CAPABILITIES=utility,compute")
    assert not _flags_are_arguments(present, "--restart unless-stopped")


def test_a_shell_variable_does_not_drop_the_flag_line():
    sample = '    "-e VRAMSTOKER_AGENT_NODE=$node",\n    "-v /var/run/docker.sock:/var/run/docker.sock",\n'
    assert _PAIR_FLAGS.findall(sample) == [
        "-e VRAMSTOKER_AGENT_NODE=$node",
        "-v /var/run/docker.sock:/var/run/docker.sock",
    ]


def test_an_agent_the_broker_cannot_read_is_removed(run):
    done, docker = run(*AGENT, STUB_READS="false")
    assert done.returncode != 0 and "firewall" in done.stderr
    lines = docker.splitlines()
    assert "rm -f vramstoker-agent" in lines and "volume rm vramstoker-agent-token" in lines


def test_an_unreadable_broker_version_is_not_taken_for_latest(run):
    dev_build = {"STUB_VERSION": "0.6.1.dev3+g0c7a2e6"}
    done, docker = run(*AGENT, **dev_build)
    assert done.returncode != 0 and "VRAMSTOKER_TAG" in done.stderr
    assert ":latest" not in docker and "run -d" not in docker
    done, docker = run(*AGENT, **dev_build, VRAMSTOKER_TAG="0.6.0")  # said outright: used
    assert "run -d" in docker and "vramstoker:0.6.0" in docker and ":latest" not in docker


def test_a_taken_node_name_is_refused(run):
    args = [a if a != "box" else "taken" for a in AGENT]
    done, docker = run(*args)
    assert done.returncode != 0 and "already has a node called taken" in done.stderr
    assert "run -d" not in docker


def test_a_machine_can_rejoin_under_its_own_name(run):
    args = [a if a != "box" else "taken" for a in AGENT]
    done, docker = run(*args, STUB_TAKEN_URL="http://192.0.2.9:9110", STUB_READS="true")
    assert "already has a node" not in done.stderr and "run -d" in docker


def test_a_container_docker_could_not_start_is_removed(run):
    done, docker = run(*AGENT, STUB_RUN_EXIT="125")
    assert done.returncode != 0 and "could not start" in done.stderr
    assert "rm -f vramstoker-agent" in docker.splitlines()


def test_agent_refuses_to_start_when_nodes_call_fails(run):
    done, docker = run(*AGENT, STUB_NODES_EXIT="22")
    assert done.returncode != 0 and "cannot list the broker's nodes" in done.stderr
    assert "run -d" not in docker


def test_agent_accepts_token_from_the_environment_without_argv_secret(run, tmp_path):
    done, docker = run(
        "agent",
        "--broker",
        "http://192.0.2.5:8120",
        "--node",
        "box",
        "--address",
        "192.0.2.9",
        VRAMSTOKER_AGENT_TOKEN="env-agent-tok",
    )
    assert done.returncode == 0, done.stderr
    assert "env-agent-tok" not in docker.replace("agent-token", "")
    assert "stdin: env-agent-tok" in (tmp_path / "docker.log.stdin").read_text()


def test_agent_accepts_token_file_without_argv_secret(run, tmp_path):
    token_file = tmp_path / "pairing.token"
    token_file.write_text("file-agent-tok\n")
    done, docker = run(
        "agent",
        "--broker",
        "http://192.0.2.5:8120",
        "--token-file",
        str(token_file),
        "--node",
        "box",
        "--address",
        "192.0.2.9",
    )
    assert done.returncode == 0, done.stderr
    assert "file-agent-tok" not in docker.replace("agent-token", "")
    assert "stdin: file-agent-tok" in (tmp_path / "docker.log.stdin").read_text()


@pytest.mark.parametrize(
    ("flag", "value", "said"), [("--broker", "192.0.2.5:8120", "http://"), ("--node", "Box", "--node")]
)
def test_a_bad_broker_or_node_is_refused_before_anything_starts(run, flag, value, said):
    args = list(AGENT)
    args[args.index(flag) + 1] = value
    done, docker = run(*args)
    assert done.returncode != 0 and said in done.stderr and "run -d" not in docker


def test_local_beats_an_exported_bind(run, tmp_path):
    done, _ = run("--local", VRAMSTOKER_BIND="0.0.0.0")
    assert done.returncode == 0, done.stderr
    assert (
        "VRAMSTOKER_BIND=127.0.0.1" in (tmp_path / "vramstoker/.env").read_text() and "Only this machine" in done.stdout
    )


def test_broker_only_is_remembered(run):
    run("--broker-only")
    done, docker = run()
    assert done.returncode == 0, done.stderr
    assert "--gpus" not in docker and "compose up -d\n" not in docker


def test_a_machine_with_another_brokers_agent_gets_no_second_one(run):
    done, docker = run(STUB_HAS_AGENT="1")
    assert done.returncode != 0 and "already has an agent" in done.stderr
    assert "compose up" not in docker


def test_an_install_made_as_argus_iris_is_moved_over_where_it_is(run, tmp_path):
    """Its directory, settings and config are kept, and its tokens and registrations copied (ADR-0033)."""
    old = tmp_path / "home/iris"
    old.mkdir(parents=True)
    (old / "compose.yaml").write_text("name: iris\n")
    (old / ".env").write_text("IRIS_BIND=0.0.0.0\nIRIS_ZEROCONF=1\nIRIS_PORT=8130\n")
    (old / "iris.yaml").write_text("nodes: {}\nservices: []\n# mine\n")
    (old / "policy.yaml").write_text("residents: []\n")
    done, docker = run("--address", "192.0.2.5", HOME=str(tmp_path / "home"), VRAMSTOKER_DIR="", STUB_OLD_INSTALL="1")
    assert done.returncode == 0, done.stderr
    assert not (tmp_path / "home/vramstoker").exists()
    env_text = (old / ".env").read_text()
    assert "IRIS_" not in env_text
    for line in ("VRAMSTOKER_BIND=0.0.0.0", "VRAMSTOKER_ZEROCONF=1", "VRAMSTOKER_PORT=8130"):
        assert re.search(rf"^{re.escape(line)}$", env_text, re.M)
    assert (old / "vramstoker.yaml").read_text().endswith("# mine\n") and not (old / "iris.yaml").exists()
    assert (old / "compose.yaml").read_text() == (STANDALONE / "compose.yaml").read_text()
    calls = docker.splitlines()
    down = calls.index("compose -p iris down --remove-orphans")
    copy = next(i for i, c in enumerate(calls) if c.endswith("cp -a /from/. /to/"))
    up = next(i for i, c in enumerate(calls) if c.startswith("compose up -d"))
    assert down < copy < up
    assert "-v iris_iris-state:/from:ro -v vramstoker_vramstoker-state:/to" in calls[copy]
    assert "volume rm" not in docker
    assert "http://192.0.2.5:8130/ui/" in done.stdout


def test_a_new_install_copies_and_stops_nothing(run):
    done, docker = run()
    assert done.returncode == 0, done.stderr
    assert "down" not in docker and "cp -a" not in docker and "volume create" not in docker


def test_the_old_variables_still_configure_the_installer(run, tmp_path):
    done, _ = run(VRAMSTOKER_DIR="", IRIS_DIR=str(tmp_path / "elsewhere"), IRIS_PORT="8140")
    assert done.returncode == 0, done.stderr
    assert "VRAMSTOKER_PORT=8140" in (tmp_path / "elsewhere/.env").read_text()


def test_an_agent_is_not_joined_to_a_broker_from_before_the_rename(run):
    done, docker = run(*AGENT, STUB_NO_IMAGE="1")
    assert done.returncode == 1 and "still runs argus-iris" in done.stderr
    assert "run -d" not in docker
