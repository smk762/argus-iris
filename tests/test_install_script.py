"""deploy/standalone/install.sh, run for real against stand-ins for docker, nvidia-smi and curl."""

from __future__ import annotations

import os
import re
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
    "run -d"*) exit "${STUB_RUN_EXIT:-0}" ;;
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
*/health) echo "{\\"version\\":\\"0.6.0\\",\\"agents\\":{\\"gpu0\\":true,\\"box\\":${STUB_READS:-true}}}" ;;
*/operator/pairing) cat >/dev/null; echo '{"source":"generated","token":"agent-tok"}' ;;
*/nodes) echo "[{\\"name\\":\\"taken\\",\\"agent_url\\":\\"${STUB_TAKEN_URL:-http://192.0.2.7:9110}\\"}]" ;;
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
        environ = {k: v for k, v in os.environ.items() if not k.startswith(("IRIS_", "STUB_"))}
        environ |= {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "IRIS_DIR": str(tmp_path / "iris"),
            "IRIS_BASE_URL": f"file://{STANDALONE}",
            "IRIS_WAIT_TRIES": "1",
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
    assert "IRIS_BIND=127.0.0.1" in (tmp_path / "iris/.env").read_text()
    assert "compose up -d\n" in docker and "agent-tok" not in done.stdout
    assert "services: []" in (tmp_path / "iris/iris.yaml").read_text()


def test_lan_prints_the_command_for_the_next_gpu_machine(run, tmp_path):
    done, _ = run("--lan", "--address", "192.0.2.5", STUB_OLLAMA="1")
    assert done.returncode == 0, done.stderr
    assert "agent --broker http://192.0.2.5:8120 --token agent-tok" in done.stdout
    config = (tmp_path / "iris/iris.yaml").read_text()
    assert "id: ollama," in config and "id: comfyui," not in config


def test_running_again_keeps_the_config_and_the_exposure(run, tmp_path):
    run("--lan", "--address", "192.0.2.5")
    config = tmp_path / "iris/iris.yaml"
    config.write_text("nodes: {}\nservices: []\n# mine\n")
    done, _ = run("--address", "192.0.2.5")
    assert done.returncode == 0, done.stderr
    assert config.read_text().endswith("# mine\n")
    assert "IRIS_BIND=0.0.0.0" in (tmp_path / "iris/.env").read_text()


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


def test_the_agent_starts_like_the_dashboards_command(run):
    done, docker = run(*AGENT)
    assert done.returncode == 0, done.stderr
    started = next(line for line in docker.splitlines() if line.startswith("run -d"))
    pair_js = (ROOT / "src/argus_iris/ui/pair.js").read_text()
    for flags in re.findall(r'^\s+"(-[^"$]+)",$', pair_js, re.M) + ["--name iris-agent --restart unless-stopped"]:
        assert flags in started
    assert "-p 192.0.2.9:9110:9110" in started and "argus-iris:0.6.0 " in started
    assert "agent-tok" not in docker  # passed through the environment, not on docker's command line


def test_an_agent_the_broker_cannot_read_is_removed(run):
    done, docker = run(*AGENT, STUB_READS="false")
    assert done.returncode != 0 and "firewall" in done.stderr
    assert "rm -f iris-agent" in docker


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
    assert "rm -f iris-agent" in docker


@pytest.mark.parametrize(
    ("flag", "value", "said"), [("--broker", "192.0.2.5:8120", "http://"), ("--node", "Box", "--node")]
)
def test_a_bad_broker_or_node_is_refused_before_anything_starts(run, flag, value, said):
    args = list(AGENT)
    args[args.index(flag) + 1] = value
    done, docker = run(*args)
    assert done.returncode != 0 and said in done.stderr and "run -d" not in docker


def test_local_beats_an_exported_bind(run, tmp_path):
    done, _ = run("--local", IRIS_BIND="0.0.0.0")
    assert done.returncode == 0, done.stderr
    assert "IRIS_BIND=127.0.0.1" in (tmp_path / "iris/.env").read_text() and "Only this machine" in done.stdout


def test_broker_only_is_remembered(run):
    run("--broker-only")
    done, docker = run()
    assert done.returncode == 0, done.stderr
    assert "--gpus" not in docker and "compose up -d\n" not in docker


def test_a_machine_with_another_brokers_agent_gets_no_second_one(run):
    done, docker = run(STUB_HAS_AGENT="1")
    assert done.returncode != 0 and "already has an agent" in done.stderr
    assert "compose up" not in docker
