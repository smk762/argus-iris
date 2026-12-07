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

ROOT = Path(__file__).resolve().parent.parent
TOKENS = ("ARGUS_GPU_BROKER_TOKEN", "IRIS_AGENT_TOKEN", "ARGUS_ADMIN_TOKEN", "RAG_CHAT_API_KEY")
SECRET_WORDS = ("TOKEN", "KEY", "SECRET", "PASSWORD")


def _broker() -> dict:
    return yaml.safe_load((ROOT / "deploy" / "broker.compose.yaml").read_text())["services"]["argus-iris"]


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
    assert not [v for v in env.values() if "${" in str(v)], "the broker environment interpolates host variables"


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
    stub.write_text(f'#!/usr/bin/env bash\n{{ echo "ARGS $*"; env; }} >>"{log}"\n')
    stub.chmod(0o755)

    def run(**tokens: str) -> str:
        for name in ("iris.yaml", "policy.yaml"):
            (root / f"{name}.next").write_text(f"# {name}\n")
        log.write_text("")
        env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "IRIS_ENV": "production",
            "IRIS_TAG": "0.0.0",
            "IRIS_DEPLOY_ROOT": str(root),
            "IRIS_SECRETS_GID": str(GID),
            "REPO_DIR": str(ROOT),
            **tokens,
        }
        subprocess.run(["bash", str(ROOT / ".octopus/scripts/deploy-broker.sh")], env=env, check=True)
        return log.read_text()

    return run, root / "secrets" / "broker.env"


def test_deploy_writes_the_tokens_to_a_group_readable_file_not_compose(deploy) -> None:
    run, env_file = deploy
    calls = run(ARGUS_GPU_BROKER_TOKEN="caller-secret", IRIS_AGENT_TOKEN="agent-secret")

    assert env_file.read_text() == "ARGUS_GPU_BROKER_TOKEN=caller-secret\nIRIS_AGENT_TOKEN=agent-secret\n"
    st = env_file.stat()
    assert stat.S_IMODE(st.st_mode) == 0o640
    assert st.st_gid == GID
    assert stat.S_IMODE(env_file.parent.stat().st_mode) == 0o750
    assert not list(env_file.parent.glob(".broker.env.*")), "a temporary file was left behind"
    # compose gets the directory, never a token: the Octopus step exports them, deploy-broker.sh must not pass them on.
    assert f"IRIS_SECRETS_DIR={env_file.parent}" in calls
    assert "caller-secret" not in calls and "agent-secret" not in calls


def test_a_changed_token_recreates_the_broker_and_an_unchanged_one_does_not(deploy) -> None:
    run, env_file = deploy
    run(ARGUS_GPU_BROKER_TOKEN="one")
    # Same config, policy and token: compose decides (no forced restart).
    assert "--force-recreate" not in run(ARGUS_GPU_BROKER_TOKEN="one")
    # Only the token changed: the broker read the old one at start, so it must restart.
    assert "--force-recreate" in run(ARGUS_GPU_BROKER_TOKEN="two")
    assert env_file.read_text() == "ARGUS_GPU_BROKER_TOKEN=two\n"
