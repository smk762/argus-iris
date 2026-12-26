"""The agent's token reaches it in a file, never in its container environment (ADR-0029)."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from vramstoker.agent.app import AgentSettings, create_app
from vramstoker.cli import app as cli
from vramstoker.token_file import read_token

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "agent-secret"  # noqa: S105

pytestmark = pytest.mark.skipif(os.name != "posix", reason="file modes")


@pytest.fixture
def token_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "token"
    monkeypatch.delenv("VRAMSTOKER_AGENT_TOKEN", raising=False)
    monkeypatch.setenv("VRAMSTOKER_AGENT_TOKEN_FILE", str(path))
    return path


def _write(path: Path, text: str = TOKEN + "\n", mode: int = 0o600) -> None:
    path.write_text(text)
    path.chmod(mode)


def test_the_agent_takes_its_token_from_the_file(token_file: Path) -> None:
    _write(token_file)
    with TestClient(create_app(poll=False), base_url="http://127.0.0.1") as client:
        assert client.get("/health").json()["actions_enabled"] is True
        # Past the token check with the file's token, and only with it: "x" is not on the (empty) allowlist.
        wrong = client.post("/containers/x/stop", headers={"Authorization": "Bearer other"})
        right = client.post("/containers/x/stop", headers={"Authorization": f"Bearer {TOKEN}"})
    assert wrong.status_code == 401
    assert right.status_code == 403 and "disabled" not in right.json()["detail"]


def test_the_environment_wins_over_the_file(token_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(token_file)
    monkeypatch.setenv("VRAMSTOKER_AGENT_TOKEN", "from-env")
    assert AgentSettings.from_env().token == "from-env"
    monkeypatch.setenv("VRAMSTOKER_AGENT_TOKEN", " ")  # blank is unset
    assert AgentSettings.from_env().token == TOKEN


@pytest.mark.parametrize(("text", "mode"), [(TOKEN, 0o640), (TOKEN, 0o604), ("two words", 0o600), ("", 0o600)])
def test_a_file_the_agent_may_not_trust_gives_no_token(token_file: Path, capsys, text: str, mode: int) -> None:
    _write(token_file, text, mode)
    assert AgentSettings.from_env().token is None
    out = capsys.readouterr().out
    assert "agent_token_file_refused" in out and TOKEN not in out


def test_a_missing_file_gives_no_token_and_says_so(token_file: Path, capsys) -> None:
    assert AgentSettings.from_env().token is None
    assert "agent_token_file_missing" in capsys.readouterr().out


def test_a_directory_in_the_files_place_gives_no_token(token_file: Path) -> None:
    token_file.mkdir()  # what Docker makes of a bind mount whose file is missing
    assert AgentSettings.from_env().token is None


def test_the_command_takes_a_token_that_starts_with_a_dash(token_file: Path) -> None:
    done = CliRunner().invoke(cli, ["agent-token", "--", "-abc_TOK"])  # token_urlsafe makes these
    assert done.exit_code == 0 and read_token(token_file) == "-abc_TOK"


def test_the_command_refuses_the_pairing_placeholder(token_file: Path) -> None:
    placeholder = re.search(r'agent-token -- \$\{[^}]*?"([A-Z-]+)"\}', (ROOT / "src/vramstoker/ui/pair.js").read_text())
    assert placeholder
    result = CliRunner().invoke(cli, ["agent-token", "--", placeholder[1]])
    assert result.exit_code == 1
    assert "put the broker's agent token in place of" in result.output
    assert not token_file.exists()


@pytest.mark.parametrize("args", [["agent-token", TOKEN], ["agent-token"]])
def test_the_command_saves_what_the_agent_reads(token_file: Path, args: list[str]) -> None:
    _write(token_file, "old")
    done = CliRunner().invoke(cli, args, input=TOKEN + "\n")
    assert done.exit_code == 0 and TOKEN not in done.output
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert AgentSettings.from_env().token == TOKEN


def test_the_command_keeps_the_old_file_when_given_no_token(token_file: Path) -> None:
    _write(token_file)
    assert CliRunner().invoke(cli, ["agent-token"], input="\n").exit_code == 1
    assert read_token(token_file) == TOKEN and list(token_file.parent.iterdir()) == [token_file]


def test_the_agent_compose_file_passes_a_path_not_the_token() -> None:
    spec = yaml.safe_load((ROOT / "deploy/agent.compose.yaml").read_text())["services"]["vramstoker-agent"]
    env = spec["environment"]
    assert "VRAMSTOKER_AGENT_TOKEN" not in env and "env_file" not in spec
    assert not [k for k, v in env.items() if "VRAMSTOKER_AGENT_TOKEN" in str(v)]
    folder, name = env["VRAMSTOKER_AGENT_TOKEN_FILE"].rsplit("/", 1)
    assert name == "token"
    assert f"${{VRAMSTOKER_AGENT_SECRETS_DIR:-/etc/vramstoker-agent}}:{folder}:ro" in spec["volumes"]


@pytest.fixture
def deploy(tmp_path: Path):
    """deploy-agent.sh against stand-ins for docker, which records its calls and environment, and curl (/health)."""
    if shutil.which("bash") is None:
        pytest.skip("needs bash")
    bin_dir, log = tmp_path / "bin", tmp_path / "docker.log"
    bin_dir.mkdir()
    docker = f"""#!/usr/bin/env bash
{{ echo "ARGS $*"; env | grep -v ^STUB_; }} >>"{log}"
case "$*" in
  *Config.Env*) echo "$STUB_AGENT_ENV" ;;
  *Config.Labels*) echo "${{STUB_PROJECT-vramstoker-agent}}" ;;
  inspect*) [ -n "${{STUB_AGENT_ENV:-}}" ] && [ "$4" = "${{STUB_AGENT_NAME:-vramstoker-agent}}" ] ;;
  *"agent-token --help") exit "${{STUB_PROBE_EXIT:-0}}" ;;
  *"test -r"*) exit "${{STUB_READ_EXIT:-0}}" ;;
  *" up "*) exit "${{STUB_UP_EXIT:-0}}" ;;
esac
"""
    curl = '#!/usr/bin/env bash\necho "{\\"version\\": \\"0.0.0\\", \\"actions_enabled\\": $STUB_ACTIONS}"\n'
    for name, body in {"docker": docker, "curl": curl}.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)

    def run(actions: str = "true", **env: str) -> tuple[subprocess.CompletedProcess[str], str]:
        log.write_text("")
        environ = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "VRAMSTOKER_TAG": "0.0.0",
            "VRAMSTOKER_AGENT_NODE": "gpu0",
            "VRAMSTOKER_AGENT_SECRETS_DIR": str(tmp_path / "secrets"),
            "REPO_DIR": str(ROOT),
            "STUB_ACTIONS": actions,
            **env,
        }
        script = str(ROOT / "scripts/deploy/deploy-agent.sh")
        done = subprocess.run(["bash", script], env=environ, capture_output=True, text=True, check=False)
        return done, log.read_text()

    return run, tmp_path / "secrets" / "token"


def test_deploy_puts_the_token_in_the_file_and_nowhere_else(deploy) -> None:
    run, path = deploy
    done, calls = run(VRAMSTOKER_AGENT_TOKEN=TOKEN)
    assert done.returncode == 0, done.stderr
    assert read_token(path) == TOKEN and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert "ARGS compose" in calls and TOKEN not in calls + done.stdout + done.stderr
    assert "--force-recreate" in calls

    path.chmod(0o644)  # a mode the agent refuses is repaired, and the agent started again to read it
    assert "--force-recreate" in run(VRAMSTOKER_AGENT_TOKEN=TOKEN)[1] and read_token(path) == TOKEN
    assert "--force-recreate" in run()[1] and read_token(path) == TOKEN  # none given: the file stays
    assert run(VRAMSTOKER_AGENT_TOKEN="rotated")[0].returncode == 0 and read_token(path) == "rotated"
    assert list(path.parent.iterdir()) == [path]


def test_deploy_fails_when_the_agent_did_not_take_the_token(deploy) -> None:
    run, _ = deploy
    done, _ = run(actions="false", VRAMSTOKER_AGENT_TOKEN=TOKEN)
    assert done.returncode == 1 and "did not take its token" in done.stderr
    assert run(actions="false")[0].returncode == 0  # an agent meant to have none is fine


@pytest.mark.skipif(getattr(os, "geteuid", lambda: 0)() == 0, reason="root looks inside every directory")
def test_deploy_stops_when_it_cannot_look_for_the_file(deploy) -> None:
    run, path = deploy
    run(VRAMSTOKER_AGENT_TOKEN=TOKEN)
    path.parent.chmod(0o600)
    try:
        done, calls = run()
    finally:
        path.parent.chmod(0o700)
    assert done.returncode == 1 and "run this as root" in done.stderr and " up -d" not in calls


def test_an_empty_file_does_not_count_as_a_token(deploy) -> None:
    run, path = deploy
    path.parent.mkdir()
    path.touch()
    done, calls = run(STUB_AGENT_ENV="VRAMSTOKER_AGENT_TOKEN=old")
    assert done.returncode == 1 and "has a token in its environment" in done.stderr and " up -d" not in calls


@pytest.mark.parametrize(
    ("env", "said"),
    [
        (
            {"VRAMSTOKER_AGENT_TOKEN": "", "STUB_AGENT_ENV": "VRAMSTOKER_AGENT_TOKEN=old"},
            "has a token in its environment",
        ),
        ({"VRAMSTOKER_AGENT_TOKEN": TOKEN, "STUB_PROBE_EXIT": "2"}, "cannot read a token file"),
        ({"VRAMSTOKER_AGENT_TOKEN": TOKEN, "STUB_READ_EXIT": "1"}, "run this as root"),
        ({"VRAMSTOKER_AGENT_TOKEN": "two words"}, "whitespace"),
        ({"VRAMSTOKER_AGENT_TOKEN": TOKEN, "VRAMSTOKER_AGENT_SECRETS_DIR": "secrets"}, "must start with /"),
    ],
)
def test_deploy_stops_before_it_replaces_an_agent_that_would_lose_its_token(deploy, env, said) -> None:
    done, calls = deploy[0](**env)
    assert done.returncode != 0 and said in done.stderr
    assert " up -d" not in calls and "=old" not in done.stdout + done.stderr


def test_a_blank_token_is_none_and_keeps_the_file(deploy) -> None:
    run, path = deploy
    run(VRAMSTOKER_AGENT_TOKEN=TOKEN)
    assert run(VRAMSTOKER_AGENT_TOKEN=" \n")[0].returncode == 0 and read_token(path) == TOKEN
    assert (
        run(VRAMSTOKER_AGENT_TOKEN="", STUB_AGENT_ENV="VRAMSTOKER_AGENT_TOKEN=old")[0].returncode == 0
    )  # the file has it


def test_an_agent_deployed_as_argus_iris_is_replaced_in_the_new_project(deploy) -> None:
    """Its container is iris-agent, in another compose project (ADR-0033): stopped before up, removed once healthy."""
    run, path = deploy
    done, calls = run(VRAMSTOKER_AGENT_TOKEN=TOKEN, STUB_AGENT_ENV="IRIS_AGENT_NODE=gpu0", STUB_AGENT_NAME="iris-agent")
    assert done.returncode == 0, done.stderr
    assert read_token(path) == TOKEN
    lines = [line for line in calls.splitlines() if line.startswith("ARGS ")]
    stopped = lines.index("ARGS stop iris-agent")
    up = next(i for i, line in enumerate(lines) if " up -d" in line)
    removed = lines.index("ARGS rm -f iris-agent")
    assert stopped < up < removed and "-p vramstoker " in lines[up]
    assert "removed the iris-agent container" in done.stdout


def test_an_argus_iris_agent_is_not_removed_when_replacement_fails_to_start(deploy) -> None:
    """If compose up fails, iris-agent must be kept intact and restarted rather than deleted."""
    run, _ = deploy
    done, calls = run(
        VRAMSTOKER_AGENT_TOKEN=TOKEN,
        STUB_AGENT_ENV="IRIS_AGENT_NODE=gpu0",
        STUB_AGENT_NAME="iris-agent",
        STUB_UP_EXIT="1",
    )
    assert done.returncode == 1
    lines = [line for line in calls.splitlines() if line.startswith("ARGS ")]
    assert "ARGS stop iris-agent" in lines
    assert "ARGS start iris-agent" in lines
    assert "ARGS rm -f iris-agent" not in lines


def test_an_argus_iris_agent_with_its_token_in_its_environment_is_left_running(deploy) -> None:
    run, _ = deploy
    done, calls = run(STUB_AGENT_ENV="IRIS_AGENT_TOKEN=old", STUB_AGENT_NAME="iris-agent")
    assert done.returncode == 1 and "has a token in its environment" in done.stderr
    assert "rm -f" not in calls and " up -d" not in calls


def test_an_argus_iris_agent_started_with_docker_run_is_left_running(deploy) -> None:
    run, _ = deploy
    done, calls = run(STUB_AGENT_ENV="IRIS_AGENT_NODE=gpu0", STUB_AGENT_NAME="iris-agent", STUB_PROJECT="")
    assert done.returncode == 1 and "docker rm -f iris-agent" in done.stderr
    assert "ARGS rm -f" not in calls and " up -d" not in calls


def test_the_scripts_read_the_variables_argus_iris_used(deploy, tmp_path: Path) -> None:
    run, _ = deploy
    done, calls = run(VRAMSTOKER_TAG="", VRAMSTOKER_AGENT_NODE="", IRIS_TAG="0.0.0", IRIS_AGENT_NODE="gpu0")
    assert done.returncode == 0, done.stderr
    assert "read as VRAMSTOKER_*: IRIS_AGENT_NODE IRIS_TAG" in done.stdout
    assert "VRAMSTOKER_AGENT_NODE=gpu0" in calls


def test_a_deploy_by_hand_leaves_the_settings_in_deploy_env_to_compose(deploy, tmp_path: Path) -> None:
    """A variable exported empty overrides deploy/.env, so the agent would come back with no container allowlist."""
    run, _ = deploy
    repo, secrets = tmp_path / "repo", tmp_path / "from-env-file"
    (repo / "deploy").mkdir(parents=True)
    (repo / "deploy/.env").write_text(
        f"# HOST_IP=192.0.2.1\nHOST_IP=192.0.2.7  # the LAN side\nVRAMSTOKER_AGENT_SECRETS_DIR='{secrets}'\n"
        "VRAMSTOKER_AGENT_CONTAINERS=comfyui\n"
    )
    env = {"REPO_DIR": str(repo), "VRAMSTOKER_AGENT_SECRETS_DIR": "", "VRAMSTOKER_AGENT_TOKEN": TOKEN}
    done, calls = run(**env)
    assert done.returncode == 0, done.stderr
    names = "ALLOWED_HOSTS AGENT_CONTAINERS AGENT_MANAGE_LABEL BROKER_URL AGENT_URL AGENT_POLL_S"
    assert not [n for n in names.split() if f"VRAMSTOKER_{n}=" in calls]
    assert "HOST_IP=192.0.2.7\n" in calls and f"VRAMSTOKER_AGENT_SECRETS_DIR={secrets}\n" in calls
    assert read_token(secrets / "token") == TOKEN
    # What the caller does export still wins, as Octopus's step relies on.
    done, calls = run(**env, HOST_IP="192.0.2.8", VRAMSTOKER_AGENT_CONTAINERS="echo")
    assert "HOST_IP=192.0.2.8\n" in calls and "VRAMSTOKER_AGENT_CONTAINERS=echo\n" in calls
