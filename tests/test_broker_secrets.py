"""The broker's tokens reach it in a broker-only file, never in its container environment or the whole suite file
(ADR-0011)."""

from __future__ import annotations

import os
import posixpath
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml
from argus_cortex.settings import parse_env

ROOT = Path(__file__).resolve().parent.parent
TOKENS = (
    "ARGUS_GPU_BROKER_TOKEN",
    "VRAMSTOKER_OPERATOR_TOKEN",
    "VRAMSTOKER_AGENT_TOKEN",
    "ARGUS_ADMIN_TOKEN",
    "RAG_CHAT_API_KEY",
)
SECRET_WORDS = ("TOKEN", "KEY", "SECRET", "PASSWORD")


def _broker() -> dict:
    return yaml.safe_load((ROOT / "deploy" / "broker.compose.yaml").read_text())["services"]["vramstoker"]


def _mounts(spec: dict) -> list[tuple[str, str]]:
    out = []
    for volume in spec.get("volumes") or []:
        if isinstance(volume, dict):
            out.append((str(volume.get("source") or ""), str(volume.get("target") or "")))
        else:
            m = re.match(r"(\$\{[^}]*\}[^:]*|[^:]+):([^:]+)", volume)
            assert m, volume
            out.append((m.group(1), m.group(2)))
    return out


def _host_path(source: str) -> str:
    """A compose source with its ``${VAR:-default}`` expanded to the default."""
    if source.startswith("${") and ":-" in source:
        name_default, _, rest = source[2:].partition("}")
        source = name_default.partition(":-")[2] + rest
    return posixpath.normpath(source) if source.startswith("/") else source


def test_no_secret_is_passed_through_the_broker_environment() -> None:
    env = _broker()["environment"]
    leaked = [name for name in env if any(word in name.upper() for word in SECRET_WORDS)]
    assert not leaked, f"broker.compose.yaml puts {leaked} in the container environment (docker inspect shows it)"
    # VRAMSTOKER_ALLOWED_HOSTS is a list of DNS names, not a secret: that exact expression, under that name, and no other.
    interpolated = {k: v for k, v in env.items() if re.search(r"\$(?:\{|[A-Za-z_])", str(v))}
    if interpolated.get("VRAMSTOKER_ALLOWED_HOSTS") == "${VRAMSTOKER_ALLOWED_HOSTS:-}":
        del interpolated["VRAMSTOKER_ALLOWED_HOSTS"]
    assert not interpolated, "the broker environment interpolates host variables"


# Variables whose names look secret but hold a switch: their value must be one, never a token.
SWITCHES = {"VRAMSTOKER_GENERATE_CALLER_TOKEN": {"0", "1"}}


def _environment(spec: dict) -> dict[str, str]:
    """A service's ``environment`` as a mapping: compose also takes a list of ``KEY=VALUE`` (or bare ``KEY``)."""
    env = spec.get("environment") or {}
    if isinstance(env, list):
        return {key: value for key, _, value in (str(item).partition("=") for item in env)}
    return env


def _leaked(spec: dict) -> list[str]:
    env = _environment(spec)
    return [
        k for k in env if any(word in k.upper() for word in SECRET_WORDS) and str(env[k]) not in SWITCHES.get(k, set())
    ]


def test_the_secret_check_reads_a_list_form_environment() -> None:
    spec = {
        "environment": ["ARGUS_API_TOKEN=abc", "VRAMSTOKER_GENERATE_CALLER_TOKEN=1", "HF_TOKEN", "VRAMSTOKER_PORT=8120"]
    }
    assert _leaked(spec) == ["ARGUS_API_TOKEN", "HF_TOKEN"]


def test_the_standalone_broker_passes_no_secret_either() -> None:
    compose = yaml.safe_load((ROOT / "deploy" / "standalone" / "compose.yaml").read_text())["services"]
    for name, spec in compose.items():
        leaked = _leaked(spec)
        assert not leaked, f"standalone {name} puts {leaked} in the container environment"
        assert "env_file" not in spec, f"standalone {name} reads an env_file into its environment"


def test_the_standalone_broker_generates_its_tokens_in_its_state_volume() -> None:
    """ADR-0014: no broker.env on a standalone install, so the broker makes its tokens in the vramstoker-state volume."""
    broker = yaml.safe_load((ROOT / "deploy" / "standalone" / "compose.yaml").read_text())["services"]["broker"]
    env = broker["environment"]
    assert env["VRAMSTOKER_GENERATE_CALLER_TOKEN"] == "1"
    assert env["ARGUS_ENV_FILE"] == "off"
    assert f"vramstoker-state:{env['VRAMSTOKER_STATE_DIR']}" in broker["volumes"]


def test_the_broker_mounts_only_its_own_secrets_file() -> None:
    spec = _broker()
    env_file = spec["environment"]["ARGUS_ENV_FILE"]
    sources = [(_host_path(s), t) for s, t in _mounts(spec)]
    for source, _ in sources:
        # Neither the suite directory nor anything above it: the suite file holds every service's secrets.
        assert not ("/etc/argus/suite.env" + "/").startswith(source.rstrip("/") + "/"), f"mounts {source}"
    targets = [t for _, t in sources]
    assert posixpath.dirname(env_file) in targets, f"{env_file} is not in a mounted directory"
    assert "8120" in [str(g) for g in spec["group_add"]]


GID = os.getgid() if hasattr(os, "getgid") else 0


@pytest.fixture
def deploy(tmp_path: Path):
    """deploy-broker.sh for production against a stub ``docker`` that records each call and its environment."""
    if shutil.which("bash") is None or os.name != "posix":
        pytest.skip("needs bash")
    bin_dir, root = tmp_path / "bin", tmp_path / "root"
    bin_dir.mkdir()
    root.mkdir()
    log = tmp_path / "docker.log"
    stub = bin_dir / "docker"
    stub.write_text(
        f'#!/usr/bin/env bash\n{{ echo "ARGS $*"; env | grep -v ^STUB_; }} >>"{log}"\n'
        # No container or volume exists unless a test says so: STUB_OLD names the argus-iris broker's state volume.
        'case "$*" in\n'
        '  "inspect --type container argus-iris --format"*) echo "$STUB_OLD" ;;\n'
        '  "inspect --type container argus-iris") [ -n "${STUB_OLD:-}" ] ;;\n'
        "  inspect*) exit 1 ;;\n"
        '  "volume inspect"*) [ -n "${STUB_NEW_VOLUME:-}" ] ;;\n'
        '  run*"cp -a"*) [ -z "${STUB_COPY_FAIL:-}" ] ;;\n'
        "esac\n"
    )
    stub.chmod(0o755)

    def run(**tokens: str) -> str:
        for name in ("vramstoker.yaml", "policy.yaml"):
            (root / f"{name}.next").write_text(f"# {name}\n")
        log.write_text("")
        env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "VRAMSTOKER_ENV": "production",
            "VRAMSTOKER_TAG": "0.0.0",
            "VRAMSTOKER_DEPLOY_ROOT": str(root),
            "VRAMSTOKER_SECRETS_GID": str(GID),
            "REPO_DIR": str(ROOT),
            **tokens,
        }
        subprocess.run(["bash", str(ROOT / "scripts/deploy/deploy-broker.sh")], env=env, check=True)
        return log.read_text()

    return run, root / "secrets" / "broker.env"


def test_deploy_writes_the_tokens_to_a_group_readable_file_not_compose(deploy) -> None:
    run, env_file = deploy
    calls = run(ARGUS_GPU_BROKER_TOKEN="caller-secret", VRAMSTOKER_AGENT_TOKEN="agent-secret")

    assert env_file.read_text() == "ARGUS_GPU_BROKER_TOKEN=caller-secret\nVRAMSTOKER_AGENT_TOKEN=agent-secret\n"
    st = env_file.stat()
    assert stat.S_IMODE(st.st_mode) == 0o640
    assert st.st_gid == GID
    assert stat.S_IMODE(env_file.parent.stat().st_mode) == 0o750
    assert not list(env_file.parent.glob(".broker.env.*")), "a temporary file was left behind"
    # compose gets the directory, never a token: the Octopus step exports them, deploy-broker.sh must not pass them on.
    assert f"VRAMSTOKER_SECRETS_DIR={env_file.parent}" in calls
    assert "caller-secret" not in calls and "agent-secret" not in calls


def test_a_changed_token_recreates_the_broker_and_an_unchanged_one_does_not(deploy) -> None:
    run, env_file = deploy
    run(ARGUS_GPU_BROKER_TOKEN="one")
    # Same config, policy and token: compose decides (no forced restart).
    assert "--force-recreate" not in run(ARGUS_GPU_BROKER_TOKEN="one")
    # Only the token changed: the broker read the old one at start, so it must restart.
    assert "--force-recreate" in run(ARGUS_GPU_BROKER_TOKEN="two")
    assert env_file.read_text() == "ARGUS_GPU_BROKER_TOKEN=two\n"


def test_deploy_writes_the_operator_token_too(deploy) -> None:
    run, env_file = deploy
    calls = run(ARGUS_GPU_BROKER_TOKEN="caller-secret", VRAMSTOKER_OPERATOR_TOKEN="operator-secret")

    assert env_file.read_text() == "ARGUS_GPU_BROKER_TOKEN=caller-secret\nVRAMSTOKER_OPERATOR_TOKEN=operator-secret\n"
    assert "operator-secret" not in calls


def test_a_deploy_given_no_token_leaves_broker_env_alone(deploy) -> None:
    """By hand, without Octopus, the tokens may already be in the file: running without them must not empty it."""
    run, env_file = deploy
    run(ARGUS_GPU_BROKER_TOKEN="one")
    calls = run()

    assert env_file.read_text() == "ARGUS_GPU_BROKER_TOKEN=one\n"
    assert "--force-recreate" not in calls


def test_a_blank_token_does_not_replace_the_one_in_the_file(deploy) -> None:
    run, env_file = deploy
    run(ARGUS_GPU_BROKER_TOKEN="one")
    assert "--force-recreate" not in run(ARGUS_GPU_BROKER_TOKEN=" \t")
    assert env_file.read_text() == "ARGUS_GPU_BROKER_TOKEN=one\n"
    run(ARGUS_GPU_BROKER_TOKEN=" two\n")  # pasted with the space around it
    assert env_file.read_text() == "ARGUS_GPU_BROKER_TOKEN=two\n"


def test_a_deploy_given_some_tokens_keeps_the_others(deploy) -> None:
    """A step that exports one token must not take the others from the broker, nor a line someone added by hand."""
    run, env_file = deploy
    run(ARGUS_GPU_BROKER_TOKEN="caller", VRAMSTOKER_OPERATOR_TOKEN="operator", VRAMSTOKER_AGENT_TOKEN="agent")
    env_file.write_text(env_file.read_text() + "# the workshop's ComfyUI\nCOMFY_TOKEN=comfy\n")

    calls = run(VRAMSTOKER_AGENT_TOKEN="agent-2")
    kept = "ARGUS_GPU_BROKER_TOKEN=caller\nVRAMSTOKER_OPERATOR_TOKEN=operator\n# the workshop's ComfyUI\nCOMFY_TOKEN=comfy\n"
    assert env_file.read_text() == kept + "VRAMSTOKER_AGENT_TOKEN=agent-2\n"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o640
    assert "--force-recreate" in calls
    assert not any(secret in calls for secret in ("agent-2", "operator", "caller", "comfy"))
    # The same run again changes nothing, so the broker is not restarted.
    assert "--force-recreate" not in run(VRAMSTOKER_AGENT_TOKEN="agent-2")


def test_a_rotated_token_replaces_a_line_written_by_hand(deploy) -> None:
    """The broker takes the last line that sets a name, spaces and all: the old token must not outlive the new one."""
    run, env_file = deploy
    run(VRAMSTOKER_AGENT_TOKEN="old")
    env_file.write_text(
        "VRAMSTOKER_AGENT_TOKEN = old\n  export  VRAMSTOKER_AGENT_TOKEN=older\n VRAMSTOKER_OPERATOR_TOKEN = operator\n"
    )

    run(VRAMSTOKER_AGENT_TOKEN="new")
    assert parse_env(env_file.read_text()) == (
        {"VRAMSTOKER_AGENT_TOKEN": "new", "VRAMSTOKER_OPERATOR_TOKEN": "operator"},
        [],
    )
    assert "old" not in env_file.read_text()


@pytest.mark.parametrize(
    "line",
    ["\u00a0VRAMSTOKER_AGENT_TOKEN=old", "export\u00a0VRAMSTOKER_AGENT_TOKEN=old", "\x1cVRAMSTOKER_AGENT_TOKEN=old"],
)
def test_a_rotated_token_outlives_a_line_the_pattern_misses(deploy, line: str) -> None:
    """A line the script cannot recognise stays in the file, but before the new token, so the new one is what counts."""
    run, env_file = deploy
    run(VRAMSTOKER_AGENT_TOKEN="old")
    env_file.write_text(line + "\n")

    run(VRAMSTOKER_AGENT_TOKEN="new")
    assert parse_env(env_file.read_text())[0].get("VRAMSTOKER_AGENT_TOKEN") == "new"


def test_a_bom_on_the_first_line_stays_on_the_first_line(deploy) -> None:
    """A file saved with a BOM: its first token keeps its place, where the parser reads it, when another is rotated."""
    run, env_file = deploy
    run(VRAMSTOKER_AGENT_TOKEN="agent")
    env_file.write_text("\ufeffARGUS_GPU_BROKER_TOKEN=caller\nVRAMSTOKER_AGENT_TOKEN=agent\n")

    run(VRAMSTOKER_AGENT_TOKEN="agent-2")
    text = env_file.read_bytes().decode("utf-8-sig")  # as argus_cortex.settings reads it
    assert parse_env(text)[0] == {"ARGUS_GPU_BROKER_TOKEN": "caller", "VRAMSTOKER_AGENT_TOKEN": "agent-2"}


def test_a_broker_deployed_as_argus_iris_keeps_its_state(deploy) -> None:
    """Another container name, project and volume (ADR-0033): the state is copied, then the old container removed."""
    run, _ = deploy
    lines = [line for line in run(STUB_OLD="argus-iris_iris-state").splitlines() if line.startswith("ARGS ")]
    created = next(i for i, line in enumerate(lines) if line.startswith("ARGS volume create"))
    copied = next(i for i, line in enumerate(lines) if " cp -a /from/. /to/" in line)
    removed = lines.index("ARGS rm -f argus-iris")
    up = next(i for i, line in enumerate(lines) if " up -d" in line)
    assert created < copied < removed < up
    assert lines[created].endswith(" vramstoker_vramstoker-state")
    assert "-v argus-iris_iris-state:/from:ro -v vramstoker_vramstoker-state:/to" in lines[copied]
    assert "--network none" in lines[copied]
    assert not [line for line in lines if "volume rm" in line]  # the old volume stays


def test_a_retried_deploy_does_not_copy_over_the_new_state(deploy) -> None:
    run, _ = deploy
    calls = run(STUB_OLD="argus-iris_iris-state", STUB_NEW_VOLUME="1")
    assert "cp -a" not in calls and "volume create" not in calls and "ARGS rm -f argus-iris" in calls


def test_a_host_never_deployed_as_argus_iris_removes_and_copies_nothing(deploy) -> None:
    run, _ = deploy
    calls = run()
    assert "ARGS rm" not in calls and "cp -a" not in calls and "volume create" not in calls


def test_a_failed_state_copy_removes_the_partial_volume_and_keeps_the_old_container(deploy, tmp_path: Path) -> None:
    """If copying state from the old volume fails, remove the partial new volume so a retry copies cleanly."""
    run, _ = deploy
    with pytest.raises(subprocess.CalledProcessError):
        run(STUB_OLD="argus-iris_iris-state", STUB_COPY_FAIL="1")
    lines = [line for line in (tmp_path / "docker.log").read_text().splitlines() if line.startswith("ARGS ")]
    assert "ARGS volume rm -f vramstoker_vramstoker-state" in lines
    assert "ARGS rm -f argus-iris" not in lines
