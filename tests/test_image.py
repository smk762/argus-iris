"""The image runs unprivileged; only the agent, which holds the Docker socket, opts back into root."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _compose(name: str) -> dict:
    return yaml.safe_load((ROOT / "deploy" / name).read_text())["services"]


def test_the_image_ends_on_a_non_root_user() -> None:
    text = (ROOT / "Dockerfile").read_text()
    users = re.findall(r"^USER\s+(\S+)", text, flags=re.MULTILINE)
    assert users, "the Dockerfile sets no USER, so the image runs as root"
    assert users[-1].split(":")[0] not in ("root", "0"), f"the image ends on USER {users[-1]}"
    assert users[-1] == "iris"
    # uid 8120 in the suite file's group (gid 8120), owning the state directory a new iris-state volume copies.
    assert re.search(r"groupadd --system --gid 8120 argus", text)
    assert re.search(r"useradd --uid 8120 --gid argus ", text)
    assert "chown iris:argus /var/lib/argus-iris" in text


def test_brokers_do_not_override_the_image_user() -> None:
    for name, service in (
        ("broker.compose.yaml", "argus-iris"),
        ("broker.staging.compose.yaml", "argus-iris-staging"),
    ):
        spec = _compose(name)[service]
        assert "user" not in spec, f"{name} runs {service} as {spec.get('user')}"
        assert spec["environment"]["IRIS_STATE_DIR"] == "/var/lib/argus-iris"


def test_only_the_agent_runs_as_root_and_it_holds_the_docker_socket() -> None:
    spec = _compose("agent.compose.yaml")["iris-agent"]
    assert spec["user"] == "root"
    assert any(v.startswith("/var/run/docker.sock:") for v in spec["volumes"])
