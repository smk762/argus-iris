"""The image runs unprivileged; only the agent, which holds the Docker socket, opts back into root."""

from __future__ import annotations

import posixpath
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent


def _compose(name: str) -> dict:
    return yaml.safe_load((ROOT / "deploy" / name).read_text())["services"]


def _instructions(keyword: str, text: str | None = None) -> list[str]:
    """The arguments of every *keyword* instruction in the Dockerfile. Docker reads keywords in any case, and a
    trailing backslash continues an instruction: joined first, so a continued line is never read as its own."""
    text = (ROOT / "Dockerfile").read_text() if text is None else text
    text = re.sub(r"[ \t]*\\[ \t]*\n[ \t]*", " ", text)
    return re.findall(rf"^\s*{keyword}\s+(.+?)\s*$", text, flags=re.MULTILINE | re.IGNORECASE)


def _flags(line: str) -> tuple[dict[str, str], list[str]]:
    """An instruction's leading ``--flag[=value]`` options, and the words after them."""
    words = line.split()
    flags: dict[str, str] = {}
    while words and words[0].startswith("--"):
        name, _, value = words.pop(0)[2:].partition("=")
        flags[name.lower()] = value
    return flags, words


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


IRIS_IMAGE = "ghcr.io/smk762/argus-iris:"
SOCKETS = ("/var/run/docker.sock", "/run/docker.sock")  # /var/run is a link to /run


def _root(spec: dict) -> bool:
    """The service runs as root. With no ``user`` it runs as its image's USER: the Dockerfile's last for iris's own
    image, and root for any other, since that is Docker's default."""
    user = str(spec.get("user") or "").strip()
    if not user:
        ours = spec.get("build") or str(spec.get("image") or "").startswith(IRIS_IMAGE)
        user = _instructions("USER")[-1].split()[0] if ours else "root"
    return user.split(":")[0] in ("root", "0")


def _mount(volume: str | dict) -> tuple[str, str]:
    if isinstance(volume, dict):
        return str(volume.get("source") or ""), str(volume.get("target") or "")
    source, _, rest = volume.partition(":")
    return source, rest.split(":")[0]


def _exposes(path: str) -> bool:
    """*path* is the Docker socket or a directory holding it (``/var/run``, ``/run``, ``/``)."""
    if not path.startswith("/"):
        return "docker.sock" in path  # a named volume or a relative path: only by name
    path = posixpath.normpath(path)
    return any(sock == path or sock.startswith(path.rstrip("/") + "/") for sock in SOCKETS)


def _docker_socket(spec: dict) -> bool:
    return any(_exposes(src) or _exposes(dst) for src, dst in map(_mount, spec.get("volumes") or []))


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


def _unpinned(text: str | None = None) -> list[str]:
    """Every FROM and COPY --from in the Dockerfile that names an image without a digest (stages are fine)."""
    args = dict(a.split("=", 1) for a in _instructions("ARG", text) if "=" in a)

    def expand(ref: str) -> str:
        return re.sub(r"\$(?:\{(\w+)\}|(\w+))", lambda m: args.get(m.group(1) or m.group(2), m.group(0)), ref)

    stages: set[str] = set()
    bad = []
    for line in _instructions("FROM", text):
        _, words = _flags(line)  # --platform=$BUILDPLATFORM is not the image
        ref = expand(words[0])
        if ref not in stages and "@sha256:" not in ref:
            bad.append(f"FROM {ref}")
        if len(words) == 3 and words[1].lower() == "as":
            stages.add(words[2])
    for line in _instructions("COPY", text):
        src = expand(_flags(line)[0].get("from", ""))  # --chown or --link may come first
        if src and src not in stages and "@sha256:" not in src:
            bad.append(f"COPY --from={src}")
    return bad


def test_base_images_and_uv_are_pinned_by_digest() -> None:
    assert _unpinned() == []


PINNED = "@sha256:" + "0" * 64


@pytest.mark.parametrize(
    ("dockerfile", "unpinned"),
    [
        (f"FROM --platform=$BUILDPLATFORM python{PINNED} AS build\nFROM build\n", []),
        (f"ARG BASE=python{PINNED}\nFROM $BASE AS build\nFROM ${{BASE}}\n", []),
        ("FROM python:3.12\n", ["FROM python:3.12"]),
        (
            f"FROM python{PINNED} AS b\nCOPY --chown=1:1 --from=ghcr.io/astral-sh/uv:latest /uv /b\n",
            ["COPY --from=ghcr.io/astral-sh/uv:latest"],
        ),
        (f"FROM python{PINNED} AS b\nCOPY --link --from=b /a /b\n", []),
        ("FROM \\\n  python:3.12 \\\n  AS b\n", ["FROM python:3.12"]),
    ],
)
def test_the_pin_check_reads_flags_args_and_continuations(dockerfile: str, unpinned: list[str]) -> None:
    assert _unpinned(dockerfile) == unpinned


def test_continued_lines_are_not_instructions_of_their_own() -> None:
    text = "RUN echo one \\\n    USER root \\\n    && true\nUSER iris\n"
    assert _instructions("RUN", text) == ["echo one USER root && true"]
    assert _instructions("USER", text) == ["iris"]


@pytest.mark.parametrize(
    ("spec", "root"),
    [
        ({"image": "postgres:17"}, True),  # Docker's default user
        ({"image": "postgres:17", "user": ""}, True),
        ({"image": "postgres:17", "user": "999:999"}, False),
        ({"image": IRIS_IMAGE + "latest"}, False),  # the image's own USER iris
        ({"image": IRIS_IMAGE + "latest", "user": "0:0"}, True),
    ],
)
def test_a_service_without_a_user_runs_as_its_images(spec: dict, root: bool) -> None:
    assert _root(spec) is root


@pytest.mark.parametrize(
    ("volumes", "exposed"),
    [
        (None, False),
        (["/var/run/docker.sock:/var/run/docker.sock"], True),
        (["/var/run:/host-run"], True),
        (["/run:/x:ro"], True),
        (["/:/host"], True),
        (["/srv/sock:/var/run/docker.sock"], True),
        ([{"type": "bind", "source": "/run", "target": "/r"}], True),
        (["/sys/fs/cgroup:/sys/fs/cgroup:ro", "iris-state:/var/lib/argus-iris", "/etc/argus:/etc/argus:ro"], False),
        (["/var/runner:/x"], False),
    ],
)
def test_the_socket_check_sees_parent_directories_and_targets(volumes, exposed: bool) -> None:
    assert _docker_socket({"volumes": volumes}) is exposed
