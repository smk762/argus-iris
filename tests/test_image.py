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
    # The bare name, or with its own group: any other group, gid 0 included, is refused.
    assert users[-1] in ("vramstoker", "vramstoker:argus"), f"the image ends on USER {users[-1]}"
    # uid 8120 in the suite file's group (gid 8120), owning the state directory a new vramstoker-state volume copies.
    assert re.search(r"groupadd --system --gid 8120 argus", text)
    assert re.search(r"useradd --uid 8120 --gid argus ", text)
    assert "chown vramstoker:argus /var/lib/vramstoker" in text


def test_brokers_do_not_override_the_image_user() -> None:
    for name, service in (
        ("broker.compose.yaml", "vramstoker"),
        ("broker.staging.compose.yaml", "vramstoker-staging"),
        ("standalone/compose.yaml", "broker"),
    ):
        spec = _compose(name)[service]
        assert "user" not in spec, f"{name} runs {service} as {spec.get('user')}"
        assert spec["environment"]["VRAMSTOKER_STATE_DIR"] == "/var/lib/vramstoker"


def test_the_staging_broker_publishes_only_on_loopback() -> None:
    spec = _compose("broker.staging.compose.yaml")["vramstoker-staging"]
    assert spec["ports"] == ["127.0.0.1:${VRAMSTOKER_STAGING_PORT:-8121}:8120"]
    verify = (ROOT / "scripts" / "deploy" / "verify.sh").read_text()
    assert 'if [ "$env_name" = staging ]; then url="http://127.0.0.1:$port"' in verify


VRAMSTOKER_IMAGE = "ghcr.io/smk762/vramstoker:"
SOCKETS = ("/var/run/docker.sock", "/run/docker.sock")  # /var/run is a link to /run


def _is_vramstoker_build(build: object) -> bool:
    if isinstance(build, str):
        return (ROOT / build / "Dockerfile").resolve() == (ROOT / "Dockerfile").resolve()
    if isinstance(build, dict):
        ctx = Path(str(build.get("context") or "."))
        df = str(build.get("dockerfile") or "Dockerfile")
        return (ROOT / ctx / df).resolve() == (ROOT / "Dockerfile").resolve()
    return False


def _root(spec: dict) -> bool:
    """The service runs as root. With no ``user`` it runs as its image's USER: the Dockerfile's last for vramstoker's own
    image, and root for any other, since that is Docker's default."""
    user = str(spec.get("user") or "").strip()
    if not user:
        ours = _is_vramstoker_build(spec.get("build")) or str(spec.get("image") or "").startswith(VRAMSTOKER_IMAGE)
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
    agents = {("agent.compose.yaml", "vramstoker-agent"), ("standalone/compose.yaml", "agent")}
    for file, service in agents:
        spec = _compose(file)[service]
        assert spec["user"] == "root"
        assert _docker_socket(spec)
    for path in sorted((ROOT / "deploy").rglob("*compose*.y*ml")):
        file = path.relative_to(ROOT / "deploy").as_posix()
        for name, other in _compose(file).items():
            if (file, name) in agents:
                continue
            assert not _root(other), f"{file}: {name} runs as root"
            assert not _docker_socket(other), f"{file}: {name} mounts the Docker socket"


def test_the_standalone_agent_stays_on_loopback() -> None:
    """VRAMSTOKER_BIND puts the broker on the LAN. The agent holds the Docker socket, so it must not follow, and a `:ro`
    socket must not be mistaken for a restriction: it protects the file, not the API behind it."""
    spec = _compose("standalone/compose.yaml")["agent"]
    assert spec["environment"]["VRAMSTOKER_AGENT_HOST"] == "127.0.0.1"
    assert "VRAMSTOKER_AGENT_TOKEN" not in spec["environment"]  # without one the agent refuses every container action
    sockets = [v for v in spec["volumes"] if _docker_socket({"volumes": [v]})]
    assert sockets == ["/var/run/docker.sock:/var/run/docker.sock"]
    nodes = yaml.safe_load((ROOT / "deploy/standalone/vramstoker.yaml").read_text())["nodes"]
    assert [n["agent_url"] for n in nodes.values()] == ["http://127.0.0.1:9110"]


def test_the_example_llm_servers_stay_on_loopback_and_carry_what_sleep_needs() -> None:
    """vLLM's sleep routes come with development routes no API key covers, so the example must not publish them."""
    # Under docs/, not deploy/: these are other projects' images, which run as root, and nothing vramstoker deploys.
    servers = yaml.safe_load((ROOT / "docs/examples/llm-servers.compose.yaml").read_text())["services"]
    for name, spec in servers.items():
        assert all(p.startswith("127.0.0.1:") for p in spec["ports"]), name
        assert "ipc" not in spec and spec["shm_size"], f"{name} needs its own, larger /dev/shm, not the host's"
    vllm, sglang = servers["vllm"], servers["sglang"]
    assert vllm["environment"]["VLLM_SERVER_DEV_MODE"] == "1" and "--enable-sleep-mode" in vllm["command"]
    assert {"--enable-memory-saver", "--enable-weights-cpu-backup"} <= set(sglang["command"])
    assert "SGLANG_ADMIN_API_KEY" in sglang["environment"]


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
    text = "RUN echo one \\\n    USER root \\\n    && true\nUSER vramstoker\n"
    assert _instructions("RUN", text) == ["echo one USER root && true"]
    assert _instructions("USER", text) == ["vramstoker"]


@pytest.mark.parametrize(
    ("spec", "root"),
    [
        ({"image": "postgres:17"}, True),  # Docker's default user
        ({"image": "postgres:17", "user": ""}, True),
        ({"image": "postgres:17", "user": "999:999"}, False),
        ({"image": VRAMSTOKER_IMAGE + "latest"}, False),  # the image's own USER vramstoker
        ({"image": VRAMSTOKER_IMAGE + "latest", "user": "0:0"}, True),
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
        (
            ["/sys/fs/cgroup:/sys/fs/cgroup:ro", "vramstoker-state:/var/lib/vramstoker", "/etc/argus:/etc/argus:ro"],
            False,
        ),
        (["/var/runner:/x"], False),
    ],
)
def test_the_socket_check_sees_parent_directories_and_targets(volumes, exposed: bool) -> None:
    assert _docker_socket({"volumes": volumes}) is exposed
