"""`scripts/deploy/render-config.sh` leaves the config readable by the image's user.

Since 0.3.0 the image runs as uid 8120 in group argus, not root, and both the release's `check` and the broker read
the rendered files. They must be group `VRAMSTOKER_SECRETS_GID`, mode 640, including a live `vramstoker.yaml` an older release
wrote, which deploy-broker.sh keeps when the new one is the same. The deploy root must not be in that group: it holds
secrets/broker.env too (ADR-0011), so the check mounts the four files singly.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "deploy" / "render-config.sh"


def _other_group() -> int | None:
    """A group the test user is in other than its primary one, so a missed chgrp shows."""
    others = [g for g in os.getgroups() if g != os.getegid()]
    return others[0] if others else None


@pytest.fixture
def fake_docker(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    log = tmp_path / "docker.log"
    docker.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" >>{log}\n[ "$1" = run ] && echo \'{{"approval": []}}\'\nexit 0\n'
    )
    docker.chmod(0o755)
    return bin_dir


def _render(tmp_path: Path, fake_docker: Path, root: Path, gid: int) -> None:
    env = {
        "PATH": f"{fake_docker}:{os.environ['PATH']}",
        "VRAMSTOKER_ENV": "staging",
        "VRAMSTOKER_TAG": "0.0.0",
        "VRAMSTOKER_DEPLOY_ROOT": str(root),
        "VRAMSTOKER_SECRETS_GID": str(gid),
        "VRAMSTOKER_CONFIG_BODY": "broker: {}",
    }
    subprocess.run(["bash", str(SCRIPT)], env=env, check=True, capture_output=True, text=True)


def test_rendered_and_live_files_are_group_readable(tmp_path: Path, fake_docker: Path) -> None:
    gid = _other_group()
    if gid is None:
        pytest.skip("the test user is in no second group to chgrp to")
    root = tmp_path / "staging"
    root.mkdir(mode=0o700)
    live = root / "vramstoker.yaml"
    live.write_text("broker: {}\n")
    live.chmod(0o600)

    _render(tmp_path, fake_docker, root, gid)

    assert root.stat().st_gid != gid  # secrets/ lives here too
    assert stat.S_IMODE(root.stat().st_mode) == 0o750
    for name in ("vramstoker.yaml.next", "policy.yaml.next", "vramstoker.yaml"):
        st = (root / name).stat()
        assert st.st_gid == gid, name
        assert stat.S_IMODE(st.st_mode) == 0o640, name


def test_live_file_mode_is_fixed_without_a_second_group(tmp_path: Path, fake_docker: Path) -> None:
    root = tmp_path / "staging"
    root.mkdir()
    live = root / "policy.yaml"
    live.write_text("residents: []\n")
    live.chmod(0o600)

    _render(tmp_path, fake_docker, root, os.getegid())

    assert stat.S_IMODE(live.stat().st_mode) == 0o640


def test_the_check_mounts_only_the_rendered_and_live_files(tmp_path: Path, fake_docker: Path) -> None:
    root = tmp_path / "staging"
    root.mkdir()
    (root / "vramstoker.yaml").write_text("broker: {}\n")
    (root / "secrets").mkdir()

    _render(tmp_path, fake_docker, root, os.getegid())

    args = (tmp_path / "docker.log").read_text().splitlines()
    mounts = [args[i + 1] for i, a in enumerate(args) if a == "-v"]
    assert mounts == [
        f"{root}/vramstoker.yaml.next:/cfg/vramstoker.yaml.next:ro",
        f"{root}/policy.yaml.next:/cfg/policy.yaml.next:ro",
        f"{root}/vramstoker.yaml:/cfg/vramstoker.yaml:ro",
    ]
    assert args[args.index("--previous-config") + 1] == "/cfg/vramstoker.yaml"
    assert "--previous-policy" not in args  # there is no live policy yet


@pytest.mark.parametrize("failing", ["check", "missing config"])
def test_a_failed_render_leaves_nothing_for_deploy_broker_to_swap_in(
    tmp_path: Path, fake_docker: Path, failing: str
) -> None:
    root = tmp_path / "staging"
    root.mkdir()
    (root / "vramstoker.yaml").write_text("broker: {}\n")
    (root / "vramstoker.yaml.next").write_text("left by an earlier run\n")
    env = {
        "PATH": f"{fake_docker}:{os.environ['PATH']}",
        "VRAMSTOKER_ENV": "staging",
        "VRAMSTOKER_TAG": "0.0.0",
        "VRAMSTOKER_DEPLOY_ROOT": str(root),
        "VRAMSTOKER_SECRETS_GID": str(os.getegid()),
    }
    if failing == "check":
        env["VRAMSTOKER_CONFIG_BODY"] = "nodez: {}"
        (fake_docker / "docker").write_text('#!/bin/sh\n[ "$1" = run ] && exit 1\nexit 0\n')
    done = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)

    assert done.returncode != 0
    assert sorted(p.name for p in root.iterdir()) == ["vramstoker.yaml"]
    assert (root / "vramstoker.yaml").read_text() == "broker: {}\n"


def test_next_files_are_created_without_world_read_permissions(tmp_path: Path, fake_docker: Path) -> None:
    """vramstoker.yaml.next and policy.yaml.next are created under umask 0027, never briefly world-readable."""
    # Stub chmod as a no-op so the test observes the initial creation mode directly.
    stub_chmod = fake_docker / "chmod"
    stub_chmod.write_text("#!/bin/sh\nexit 0\n")
    stub_chmod.chmod(0o755)
    root = tmp_path / "staging"
    root.mkdir(mode=0o750)
    old_umask = os.umask(0o000)
    try:
        _render(tmp_path, fake_docker, root, os.getegid())
    finally:
        os.umask(old_umask)
    for name in ("vramstoker.yaml.next", "policy.yaml.next"):
        mode = stat.S_IMODE((root / name).stat().st_mode)
        assert mode & 0o007 == 0, f"{name} was created world-accessible: {oct(mode)}"
