"""ui/brand is a copy of argus-cortex brand/packages/vramstoker. The lock check names the file that drifted."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("sync_brand", ROOT / "scripts" / "sync_brand.py")
assert _SPEC is not None and _SPEC.loader is not None
sync_brand = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(sync_brand)


def _tree(tmp: Path) -> Path:
    """A repo whose brand copy matches the sync map, so one mutation is the only drift."""
    dest = tmp / sync_brand.DEST
    dest.mkdir(parents=True)
    for name in sync_brand.COPY:
        (dest / name).write_bytes(f"<{name}>\n".encode())
    files = {name: sync_brand.file_hash(dest / name) for name in sync_brand.COPY}
    omitted = {"vramstoker-mono.svg": "ab" * 32}
    commit = "a" * 40
    lock = {
        "name": "argus-brand",
        "version": commit,
        "source": {
            "repo": sync_brand.SOURCE_REPO,
            "path": sync_brand.SOURCE_PATH,
            "ref": "dev",
            "commit": commit,
        },
        "checksum": sync_brand.set_hash({**omitted, **files}),
        "dest": sync_brand.DEST,
        "copied": dict(sync_brand.COPY),
        "files": files,
        "omitted": omitted,
    }
    (tmp / sync_brand.LOCK).write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
    return tmp


def test_hashes_match_the_dh_shared_lock() -> None:
    """The brand lock uses sync-shared.mjs's sha256: the committed dh lock still verifies."""
    lock = json.loads((ROOT / ".dh-shared.json").read_text(encoding="utf-8"))
    helpers = {"manifest.json", "sync-shared.mjs"}
    core = {**lock["omitted"], **{key: value for key, value in lock["files"].items() if key not in helpers}}
    assert sync_brand.set_hash(core) == lock["checksum"]
    dest = ROOT / lock["dest"]
    for name, digest in lock["files"].items():
        assert sync_brand.file_hash(dest / name) == digest, name


def test_the_dashboard_copy_matches_its_lock() -> None:
    assert sync_brand.check(ROOT) == []


def test_an_edited_file_is_named(tmp_path: Path) -> None:
    repo = _tree(tmp_path)
    target = repo / sync_brand.DEST / "icon.svg"
    target.write_bytes(b"<edited>\n")
    assert sync_brand.check(repo) == [
        "src/vramstoker/ui/brand/icon.svg was edited locally (re-copy with make brand-sync)"
    ]
    out = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "sync_brand.py"), "--check", str(repo)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 1
    assert out.stderr == "DRIFT: src/vramstoker/ui/brand/icon.svg was edited locally (re-copy with make brand-sync)\n"
    assert out.stdout == ""


def test_an_added_file_is_named(tmp_path: Path) -> None:
    repo = _tree(tmp_path)
    (repo / sync_brand.DEST / "extra.svg").write_bytes(b"<extra>\n")
    assert sync_brand.check(repo) == [
        "src/vramstoker/ui/brand/extra.svg was added (regenerate .brand.json with make brand-sync)"
    ]


def test_a_removed_file_is_named(tmp_path: Path) -> None:
    repo = _tree(tmp_path)
    (repo / sync_brand.DEST / "favicon.ico").unlink()
    assert sync_brand.check(repo) == ["src/vramstoker/ui/brand/favicon.ico is missing (re-copy with make brand-sync)"]


def test_a_hand_edited_checksum_is_named(tmp_path: Path) -> None:
    repo = _tree(tmp_path)
    lock_path = repo / sync_brand.LOCK
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["checksum"] = "0" * 64
    lock_path.write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
    assert sync_brand.check(repo) == [
        ".brand.json checksum does not match its file list (regenerate it with make brand-sync)"
    ]


def test_adding_a_file_only_in_the_lock_is_named(tmp_path: Path) -> None:
    repo = _tree(tmp_path)
    lock_path = repo / sync_brand.LOCK
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["files"]["extra.svg"] = "cd" * 32
    lock["checksum"] = sync_brand.set_hash({**lock["omitted"], **lock["files"]})
    lock_path.write_text(json.dumps(lock) + "\n", encoding="utf-8")
    assert any("extra.svg" in item for item in sync_brand.check(repo))


def test_sync_copies_the_map_and_records_the_commit(tmp_path: Path) -> None:
    cortex = tmp_path / "cortex"
    source = cortex / sync_brand.SOURCE_PATH
    for dest_rel, src_rel in sync_brand.COPY.items():
        path = source / src_rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"<{dest_rel}>\n".encode())
    omitted = source / "argus-iris-mono.svg"
    omitted.write_bytes(b"<mono>\n")
    (source / "favicon" / "icon-192.png").write_bytes(b"<192>\n")
    subprocess.run(["git", "init", "-q"], cwd=cortex, check=True)
    subprocess.run(["git", "add", "brand"], cwd=cortex, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=brand-test@example.com",
            "-c",
            "user.name=brand-test",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "-m",
            "brand",
        ],
        cwd=cortex,
        check=True,
    )
    repo = tmp_path / "vramstoker"
    repo.mkdir()
    sync_brand.sync(cortex, repo)
    assert sync_brand.check(repo) == []
    lock = json.loads((repo / sync_brand.LOCK).read_text(encoding="utf-8"))
    commit = subprocess.run(["git", "-C", str(cortex), "rev-parse", "HEAD"], capture_output=True, text=True, check=True)
    assert lock["source"]["commit"] == commit.stdout.strip()
    assert lock["version"] == lock["source"]["commit"]
    assert set(lock["omitted"]) == {"argus-iris-mono.svg", "favicon/icon-192.png"}
    assert not (repo / sync_brand.DEST / "argus-iris-mono.svg").exists()
    # A file the map does not list is removed rather than locked.
    (repo / sync_brand.DEST / "notes.txt").write_text("local\n", encoding="utf-8")
    sync_brand.sync(cortex, repo)
    assert not (repo / sync_brand.DEST / "notes.txt").exists()
    assert sync_brand.check(repo) == []


def test_a_drive_relative_path_is_not_placed(tmp_path: Path) -> None:
    assert sync_brand._placed(tmp_path, "C:evil.txt") is None
    assert sync_brand._placed(tmp_path, "C:/evil.txt") is None
    assert sync_brand._placed(tmp_path, "icon.svg") == tmp_path / "icon.svg"


def test_git_is_waited_on_with_a_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: dict[str, object] = {}

    def hang(*_args, **kwargs):  # noqa: ANN002, ANN003
        seen.update(kwargs)
        raise subprocess.TimeoutExpired(cmd="git", timeout=kwargs.get("timeout") or 0)

    monkeypatch.setattr(sync_brand.subprocess, "run", hang)
    with pytest.raises(SystemExit, match="timed out"):
        sync_brand._git(tmp_path, "rev-parse", "HEAD")
    assert seen.get("timeout") == 30


def _cortex(tmp_path: Path) -> Path:
    """An argus-cortex checkout with one commit of the brand package."""
    cortex = tmp_path / "cortex"
    source = cortex / sync_brand.SOURCE_PATH
    for dest_rel, src_rel in sync_brand.COPY.items():
        path = source / src_rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"<{dest_rel}>\n".encode())
    (source / "argus-iris-mono.svg").write_bytes(b"<mono>\n")
    (source / "favicon" / "icon-192.png").write_bytes(b"<192>\n")
    subprocess.run(["git", "init", "-q"], cwd=cortex, check=True)
    subprocess.run(["git", "add", "brand"], cwd=cortex, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=brand-test@example.com",
            "-c",
            "user.name=brand-test",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "-m",
            "brand",
        ],
        cwd=cortex,
        check=True,
    )
    return cortex


def test_sync_replaces_a_symlinked_destination_file(tmp_path: Path) -> None:
    cortex = _cortex(tmp_path)
    repo = tmp_path / "vramstoker"
    dest = repo / sync_brand.DEST
    dest.mkdir(parents=True)
    outside = tmp_path / "outside.svg"
    outside.write_bytes(b"<outside>\n")
    (dest / "icon.svg").symlink_to(outside)
    sync_brand.sync(cortex, repo)
    copied = dest / "icon.svg"
    assert not copied.is_symlink() and copied.is_file()
    assert copied.read_bytes() == b"<icon.svg>\n"
    assert outside.read_bytes() == b"<outside>\n"


def test_file_hash_normalises_crlf_without_utf8_decode(tmp_path: Path) -> None:
    raw = tmp_path / "latin1.js"
    raw.write_bytes(b"// caf\xe9\r\n")
    lf = tmp_path / "latin1-lf.js"
    lf.write_bytes(b"// caf\xe9\n")
    assert sync_brand.file_hash(raw) == sync_brand.file_hash(lf)


def test_sync_names_a_directory_in_a_files_place_and_changes_nothing(tmp_path: Path) -> None:
    cortex = _cortex(tmp_path)
    repo = tmp_path / "vramstoker"
    in_the_way = list(sync_brand.COPY)[-1]  # the last one copied, so an earlier copy would show
    (repo / sync_brand.DEST / in_the_way).mkdir(parents=True)
    with pytest.raises(SystemExit, match=f"{re.escape(in_the_way)} is a directory"):
        sync_brand.sync(cortex, repo)
    assert [p for p in (repo / sync_brand.DEST).rglob("*") if p.is_file()] == []


def test_sync_late_refusals_leave_dest_and_lock_unchanged(tmp_path: Path) -> None:
    cortex = _cortex(tmp_path)
    repo = tmp_path / "vramstoker"
    sync_brand.sync(cortex, repo)
    lock_before = (repo / sync_brand.LOCK).read_text(encoding="utf-8")
    first_dest, first_src = next(iter(sync_brand.COPY.items()))
    last_src = list(sync_brand.COPY.values())[-1]
    extra = repo / sync_brand.DEST / "keep.txt"
    extra.write_text("keep\n", encoding="utf-8")

    # Mutate first source and delete last source: refusal must happen before first_dest is overwritten.
    orig_first = (cortex / sync_brand.SOURCE_PATH / first_src).read_bytes()
    orig_last = (cortex / sync_brand.SOURCE_PATH / last_src).read_bytes()
    (cortex / sync_brand.SOURCE_PATH / first_src).write_bytes(b"<changed>\n")
    (cortex / sync_brand.SOURCE_PATH / last_src).unlink()
    with pytest.raises(SystemExit, match=re.escape(last_src)):
        sync_brand.sync(cortex, repo)
    assert (repo / sync_brand.DEST / first_dest).read_bytes() == orig_first
    assert extra.exists()
    assert (repo / sync_brand.LOCK).read_text(encoding="utf-8") == lock_before

    # Restore last source, add a symlinked omitted file: refusal must happen before writes or removals.
    (cortex / sync_brand.SOURCE_PATH / last_src).write_bytes(orig_last)
    (cortex / sync_brand.SOURCE_PATH / "bad-link.svg").symlink_to(tmp_path / "missing.svg")
    with pytest.raises(SystemExit, match="not a regular file"):
        sync_brand.sync(cortex, repo)
    assert (repo / sync_brand.DEST / first_dest).read_bytes() == orig_first
    assert extra.exists()
    assert (repo / sync_brand.LOCK).read_text(encoding="utf-8") == lock_before


def test_sync_refuses_symlinked_intermediate_directories(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cortex = _cortex(tmp_path)

    # 1. Symlinked intermediate directory between repo root and dest (e.g. src/vramstoker/ui -> outside).
    repo1 = tmp_path / "vramstoker1"
    outside1 = tmp_path / "outside1"
    outside1.mkdir()
    ui_parent = repo1 / "src" / "vramstoker"
    ui_parent.mkdir(parents=True)
    (ui_parent / "ui").symlink_to(outside1)
    with pytest.raises(SystemExit, match="src/vramstoker/ui is a symlink"):
        sync_brand.sync(cortex, repo1)
    assert list(outside1.iterdir()) == []

    # 2. Symlinked intermediate directory inside dest (e.g. dest/sub -> outside).
    repo2 = tmp_path / "vramstoker2"
    outside2 = tmp_path / "outside2"
    outside2.mkdir()
    dest2 = repo2 / sync_brand.DEST
    dest2.mkdir(parents=True)
    (dest2 / "sub").symlink_to(outside2)
    monkeypatch.setitem(sync_brand.COPY, "sub/icon.svg", "favicon/icon.svg")
    with pytest.raises(SystemExit, match=f"{re.escape(sync_brand.DEST)}/sub is a symlink"):
        sync_brand.sync(cortex, repo2)
    assert list(outside2.iterdir()) == []
    assert not (repo2 / sync_brand.LOCK).exists()
