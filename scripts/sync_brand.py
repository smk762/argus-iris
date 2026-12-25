#!/usr/bin/env python3
"""Checksum lock for the dashboard's copy of argus-cortex ``brand/packages/iris``.

Same lock as ``.dh-shared.json`` (per-file sha256, plus a set checksum over the sorted
``"<hash>  <path>"`` lines). ``vendor/dh/sync-shared.mjs`` is that check for dh-shared, and it
lives inside the tree it judges, pinned by ``DH_SHARED_CHECKER_SHA256``. This is that check for
a second directory, ``src/vramstoker/ui/brand``. It also fails when a file is added: the vendored
checker only looks at paths already in its lock.

The dashboard copies five files. ``favicon/`` is flattened because ``index.html`` links
``brand/favicon.ico``, not ``brand/favicon/``. The other files in ``brand/packages/iris`` stay
upstream and are recorded under ``omitted``, as ``.dh-shared.json`` records files it does not vendor.

::

    python3 scripts/sync_brand.py --check [repo]
    python3 scripts/sync_brand.py --sync <argus-cortex-checkout> [repo]
    make brand
    make brand-sync CORTEX=../argus-cortex

``--sync`` copies ``COPY`` from ``<checkout>/brand/packages/iris``, rewrites ``.brand.json`` (the
cortex commit included), and removes anything else under ``ui/brand``. ``--check`` fails until
that rewrite happens.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path, PureWindowsPath

# Dest path under ui/brand -> path under brand/packages/iris. Alphabetical by dest name.
# The mark only: cortex's lockups spell the name the project had before ADR-0033, so the dashboard writes "vramstoker"
# beside the mark itself until cortex has a lockup that does.
COPY: dict[str, str] = {
    "apple-icon.png": "favicon/apple-icon.png",
    "favicon.ico": "favicon/favicon.ico",
    "icon.svg": "favicon/icon.svg",
    "mark-dark.svg": "argus-iris-dark.svg",
    "mark-light.svg": "argus-iris-light.svg",
}
SOURCE_REPO = "https://github.com/smk762/argus-cortex"
SOURCE_PATH = "brand/packages/iris"
DEST = "src/vramstoker/ui/brand"
LOCK = ".brand.json"
# sync-shared.mjs hashes these extensions as LF text; everything else is bytes.
TEXT = re.compile(r"\.(css|js|mjs|ts|mts|html|svg|md|json|webmanifest)$")
COMMIT = re.compile(r"[0-9a-f]{40}")


def file_hash(path: Path) -> str:
    """sha256 of *path*, with CRLF normalised on the text extensions ``sync-shared.mjs`` uses."""
    raw = path.read_bytes()
    if TEXT.search(path.as_posix()):
        raw = raw.replace(b"\r\n", b"\n")
    return hashlib.sha256(raw).hexdigest()


def set_hash(files: dict[str, str]) -> str:
    """The lock checksum: sha256 of the sorted ``hash  path`` lines, as ``sync-shared.mjs``."""
    body = "".join(f"{files[key]}  {key}\n" for key in sorted(files))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def walk(root: Path) -> list[tuple[str, Path]]:
    """Files and symlinks under *root*, relative posix paths. Symlink directories are not descended."""
    found: list[tuple[str, Path]] = []
    if not root.exists():
        return found
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        stay: list[str] = []
        for name in dirnames:
            path = base / name
            if path.is_symlink():
                found.append((path.relative_to(root).as_posix(), path))
            else:
                stay.append(name)
        dirnames[:] = stay
        for name in filenames:
            path = base / name
            found.append((path.relative_to(root).as_posix(), path))
    return sorted(found, key=lambda item: item[0])


def _placed(base: Path, rel: str) -> Path | None:
    if not isinstance(rel, str) or not rel or rel.startswith(("/", "\\")):
        return None
    # PureWindowsPath catches drive-relative names ("C:evil.txt") on every host. pathlib's own Path
    # treats those as ordinary relative names on Linux, and joining them would still leave `base`.
    windows = PureWindowsPath(rel)
    path = Path(rel)
    if (
        path.is_absolute()
        or windows.is_absolute()
        or ".." in path.parts
        or ".." in windows.parts
        or windows.drive
        or windows.anchor
        or path.drive
        or path.anchor
    ):
        return None
    candidate = base / path
    try:
        candidate.resolve().relative_to(base.resolve())
    except ValueError:
        return None
    return candidate


def _mapping(lock: dict, key: str) -> dict | None:
    value = lock.get(key)
    if not isinstance(value, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in value.items()):
        return None
    return value


def _git(repo: Path, *args: str) -> str:
    try:
        out = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, timeout=30)
    except FileNotFoundError as exc:
        raise SystemExit("git is not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise SystemExit(f"git {' '.join(args)} timed out in {repo}") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        message = f"git {' '.join(args)} failed in {repo}"
        raise SystemExit(f"{message}: {detail}" if detail else message) from exc
    return out.stdout.strip()


def check(repo: Path) -> list[str]:
    """Why *repo*'s ``ui/brand`` does not match ``.brand.json``. Empty when the copy is intact.

    The file set is ``COPY`` in this script. Adding or dropping a copied file means changing
    ``COPY`` and regenerating the lock; editing the lock alone does not make ``--check`` pass.
    """
    path = repo / LOCK
    if not path.is_file():
        return [f"{LOCK} is missing (run make brand-sync CORTEX=<argus-cortex checkout>)"]
    try:
        lock = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [f"{LOCK} is not JSON ({exc.msg})"]
    if not isinstance(lock, dict):
        return [f"{LOCK} is not an object"]

    problems: list[str] = []
    if lock.get("dest") != DEST:
        problems.append(f"{LOCK} dest is {lock.get('dest')!r}, not {DEST}")
    source = lock.get("source")
    if not isinstance(source, dict) or source.get("repo") != SOURCE_REPO or source.get("path") != SOURCE_PATH:
        problems.append(f"{LOCK} source is not {SOURCE_REPO} {SOURCE_PATH}")
        commit = ""
    else:
        commit = source.get("commit", "")
        if not isinstance(commit, str):
            commit = ""
    if not isinstance(commit, str) or COMMIT.fullmatch(commit) is None or lock.get("version") != commit:
        problems.append(f"{LOCK} version is not the cortex commit")
    if lock.get("copied") != COPY:
        problems.append(f"{LOCK} copied map does not match the sync map in scripts/sync_brand.py")

    files = _mapping(lock, "files")
    omitted = _mapping(lock, "omitted")
    if files is None:
        return problems + [f"{LOCK} files is missing"]
    if omitted is None:
        return problems + [f"{LOCK} omitted is missing"]
    extra = sorted(set(files) - set(COPY))
    absent = sorted(set(COPY) - set(files))
    if extra or absent:
        detail = []
        if extra:
            detail.append("extra " + ", ".join(extra))
        if absent:
            detail.append("missing " + ", ".join(absent))
        problems.append(f"{LOCK} file list {'; '.join(detail)} compared with the sync map")
    overlap = sorted(set(files) & set(omitted))
    if overlap:
        problems.append(f"{LOCK} lists {', '.join(overlap)} both copied and omitted")
    elif set_hash({**omitted, **files}) != lock.get("checksum"):
        problems.append(f"{LOCK} checksum does not match its file list (regenerate it with make brand-sync)")

    dest = repo / DEST
    if dest.is_symlink() or not dest.is_dir():
        problems.append(f"{DEST} is missing")
        return problems
    expected = set(COPY) & set(files)
    for rel in sorted(expected):
        file = _placed(dest, rel)
        shown = f"{DEST}/{rel}"
        if file is None:
            problems.append(f"{rel} in {LOCK} is outside {DEST}")
        elif not file.exists() and not file.is_symlink():
            problems.append(f"{shown} is missing (re-copy with make brand-sync)")
        elif file.is_symlink() or not file.is_file():
            problems.append(f"{shown} is not a regular file")
        elif file_hash(file) != files[rel]:
            problems.append(f"{shown} was edited locally (re-copy with make brand-sync)")
    for rel, _path in walk(dest):
        if rel not in expected:
            problems.append(f"{DEST}/{rel} was added (regenerate {LOCK} with make brand-sync)")
    return problems


def _summary(lock: dict) -> str:
    commit = lock["source"]["commit"]
    return (
        f"brand {commit[:12]} {lock['checksum'][:12]}: {len(lock['files'])} files intact, "
        f"matches {SOURCE_REPO} {SOURCE_PATH} @{commit[:12]}"
    )


def sync(cortex: Path, repo: Path) -> dict:
    """Copy ``COPY`` from *cortex* into *repo* and write ``.brand.json``. Return the lock."""
    cortex = cortex.resolve()
    repo = repo.resolve()
    if not cortex.is_dir():
        raise SystemExit(f"{cortex} is not a directory")
    source = cortex / SOURCE_PATH
    if not source.is_dir():
        raise SystemExit(f"{source} is missing (expected argus-cortex {SOURCE_PATH})")
    commit = _git(cortex, "rev-parse", "HEAD")
    if COMMIT.fullmatch(commit) is None:
        raise SystemExit(f"cortex HEAD is not a commit: {commit}")
    ref = _git(cortex, "rev-parse", "--abbrev-ref", "HEAD")
    dest = repo / DEST
    cur = repo
    for part in Path(DEST).parts:
        cur = cur / part
        if cur.is_symlink():
            raise SystemExit(f"{cur.relative_to(repo).as_posix()} is a symlink")

    # Validate everything before touching dest so any refusal leaves the tree and lock unchanged.
    for dest_rel in COPY:
        cur = dest
        for part in Path(dest_rel).parent.parts:
            cur = cur / part
            if cur.is_symlink():
                raise SystemExit(f"{cur.relative_to(repo).as_posix()} is a symlink")
        dst = dest / dest_rel
        if dst.is_dir() and not dst.is_symlink():
            raise SystemExit(f"{DEST}/{dest_rel} is a directory, not a file: remove it, then sync again")

    staged: list[tuple[str, Path, str]] = []
    files: dict[str, str] = {}
    for dest_rel, src_rel in COPY.items():
        src = _placed(source, src_rel)
        if src is None or src.is_symlink() or not src.is_file():
            raise SystemExit(f"missing {SOURCE_PATH}/{src_rel} in {cortex}")
        digest = file_hash(src)
        staged.append((dest_rel, src, digest))
        files[dest_rel] = digest

    copied_from = set(COPY.values())
    omitted: dict[str, str] = {}
    for rel, path in walk(source):
        if rel in copied_from:
            continue
        if path.is_symlink() or not path.is_file():
            raise SystemExit(f"{SOURCE_PATH}/{rel} is not a regular file")
        omitted[rel] = file_hash(path)
    overlap = sorted(set(files) & set(omitted))
    if overlap:
        raise SystemExit(f"copied and omitted share {', '.join(overlap)}")

    dest.mkdir(parents=True, exist_ok=True)
    updated: list[str] = []
    for dest_rel, src, digest in staged:
        dst = dest / dest_rel
        if dst.is_symlink() or not dst.is_file() or file_hash(dst) != digest:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.is_symlink() or (dst.exists() and not dst.is_file()):
                dst.unlink()
            dst.write_bytes(src.read_bytes())
            updated.append(f"{DEST}/{dest_rel}")

    removed: list[str] = []
    for rel, path in walk(dest):
        if rel not in COPY:
            path.unlink()
            removed.append(f"{DEST}/{rel}")

    lock = {
        "name": "argus-brand",
        "version": commit,
        "source": {"repo": SOURCE_REPO, "path": SOURCE_PATH, "ref": ref, "commit": commit},
        "checksum": set_hash({**omitted, **files}),
        "dest": DEST,
        "copied": dict(COPY),
        "files": dict(sorted(files.items())),
        "omitted": dict(sorted(omitted.items())),
    }
    (repo / LOCK).write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
    print(
        f"brand {commit[:12]} {lock['checksum'][:12]}: wrote {LOCK} "
        f"({len(files)} files, {len(omitted)} not copied from {SOURCE_PATH})"
    )
    if updated:
        print("updated " + ", ".join(updated))
    if removed:
        print("removed " + ", ".join(removed))
    return lock


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Checksum lock for ui/brand, copied from argus-cortex.")
    parser.add_argument("--check", action="store_true", help="fail if ui/brand does not match .brand.json")
    parser.add_argument("--sync", metavar="CORTEX", help="copy brand/packages/iris from this argus-cortex checkout")
    parser.add_argument("repo", nargs="?", default=".", help="vramstoker checkout (default: .)")
    args = parser.parse_args(argv)
    if args.check == bool(args.sync):
        parser.error("pass exactly one of --check and --sync")
    repo = Path(args.repo)
    if args.sync:
        sync(Path(args.sync), repo)
        return 0
    problems = check(repo)
    if problems:
        for item in problems:
            print(f"DRIFT: {item}", file=sys.stderr)
        return 1
    lock = json.loads((repo / LOCK).read_text(encoding="utf-8"))
    print(_summary(lock))
    return 0


if __name__ == "__main__":
    sys.exit(main())
