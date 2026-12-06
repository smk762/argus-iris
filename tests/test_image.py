"""The image runs unprivileged; only the agent, which holds the Docker socket, opts back into root."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _compose(name: str) -> dict:
    return yaml.safe_load((ROOT / "deploy" / name).read_text())["services"]


def _instructions(keyword: str) -> list[str]:
    """The arguments of every *keyword* instruction in the Dockerfile. Docker reads keywords in any case."""
    text = (ROOT / "Dockerfile").read_text()
    return re.findall(rf"^\s*{keyword}\s+(.+?)\s*$", text, flags=re.MULTILINE | re.IGNORECASE)


def test_the_image_ends_on_a_non_root_user() -> None:
    text = (ROOT / "Dockerfile").read_text()
    users = [u.split()[0] for u in _instructions("USER")]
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


def _root(spec: dict) -> bool:
    return str(spec.get("user", "")).split(":")[0] in ("root", "0")


def _docker_socket(spec: dict) -> bool:
    return any(
        "docker.sock" in (v if isinstance(v, str) else str(v.get("source", ""))) for v in spec.get("volumes", [])
    )


def test_only_the_agent_runs_as_root_and_it_holds_the_docker_socket() -> None:
    spec = _compose("agent.compose.yaml")["iris-agent"]
    assert spec["user"] == "root"
    assert _docker_socket(spec)
    for path in sorted((ROOT / "deploy").glob("*compose*.y*ml")):
        for name, other in _compose(path.name).items():
            if (path.name, name) == ("agent.compose.yaml", "iris-agent"):
                continue
            assert not _root(other), f"{path.name}: {name} runs as root"
            assert not _docker_socket(other), f"{path.name}: {name} mounts the Docker socket"


def test_base_images_and_uv_are_pinned_by_digest() -> None:
    args = dict(a.split("=", 1) for a in _instructions("ARG") if "=" in a)
    stages: set[str] = set()
    for line in _instructions("FROM"):
        ref, *rest = line.split()
        ref = re.sub(r"\$\{(\w+)\}", lambda m: args.get(m.group(1), m.group(0)), ref)
        assert ref in stages or "@sha256:" in ref, f"FROM {ref} is not pinned by digest"
        if len(rest) == 2 and rest[0].lower() == "as":
            stages.add(rest[1])
    for line in _instructions("COPY"):
        if m := re.match(r"--from=(\S+)", line):
            assert m.group(1) in stages or "@sha256:" in m.group(1), f"COPY --from={m.group(1)} is not pinned"
