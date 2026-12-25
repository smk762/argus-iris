"""Reading /proc and cgroup v2 files: container IDs, host memory, container anonymous memory.

Pure functions over paths, so tests point them at a temp directory.
"""

from __future__ import annotations

import re
from pathlib import Path

from vramstoker.models import MIB, HostMemory

# A container ID is 64 hex characters. Seen as:
#   0::/system.slice/docker-<id>.scope               (systemd cgroup driver)
#   0::/docker/<id>                                  (cgroupfs driver)
#   0::/kubepods/.../cri-containerd-<id>.scope       (containerd)
#   0::/.../libpod-<id>.scope                        (podman)
_CONTAINER_ID = re.compile(r"(?:^|[/-])([0-9a-f]{64})(?:\.scope)?(?:/|$)")


def _ascii_int(raw: str) -> int | None:
    """*raw* as a count the kernel wrote: ASCII digits only. ``str.isdigit`` alone is also true for digits ``int``
    refuses (a superscript two), and ``int`` refuses a run of digits past its conversion limit."""
    raw = raw.strip()
    if not (raw.isascii() and raw.isdigit()):
        return None
    try:
        return int(raw)
    except ValueError:  # more digits than int() converts (4300 by default): no counter the kernel writes
        return None


def _has_parent_step(path: str) -> bool:
    return ".." in path.split("/")


def read_cgroup(proc_root: Path, pid: int) -> str | None:
    try:
        # A cgroup may be named in any bytes: replace what is not UTF-8 rather than fail the read (and the poll).
        return (proc_root / str(pid) / "cgroup").read_text(errors="replace")
    except OSError:
        return None


def cgroup_v2_path(cgroup_text: str) -> str | None:
    """The unified-hierarchy path (the ``0::`` line), e.g. ``/system.slice/docker-<id>.scope``.

    ``None`` for a path relative to a private cgroup namespace (``/../..``): the agent then runs without
    ``cgroup: host`` and the path cannot be found under the host's ``/sys/fs/cgroup``. So is any other path with a
    ``..`` step: it names nothing under that root. A blank path (``0::`` with nothing after the prefix, or only
    whitespace) names nothing under that root either, so it is ``None`` rather than ``""``.
    """
    for line in cgroup_text.splitlines():
        if line.startswith("0::"):
            path = line[3:].strip()
            # Reject blank explicitly. ``path and ...`` would also drop ``""``, but only because it is falsy.
            if path == "" or _has_parent_step(path):
                return None
            return path
    return None


def container_id_from_cgroup(cgroup_text: str) -> str | None:
    """The container ID a process belongs to, or ``None`` for a host process."""
    for line in cgroup_text.splitlines():
        path = line.split(":", 2)[-1]
        match = _CONTAINER_ID.search(path)
        if match:
            return match.group(1)
    return None


def read_host_memory(meminfo: Path) -> HostMemory | None:
    try:
        text = meminfo.read_text(errors="replace")
    except OSError:
        return None
    fields: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and (kb := _ascii_int(parts[0])) is not None:
            fields[key] = kb
    if "MemTotal" not in fields or "MemAvailable" not in fields:
        return None
    return HostMemory(total_mb=fields["MemTotal"] // 1024, available_mb=fields["MemAvailable"] // 1024)


def read_anon_mb(cgroup_root: Path, cgroup_path: str) -> int | None:
    """``anon`` from a cgroup's ``memory.stat``, in MiB.

    Anonymous memory is what ComfyUI's offloaded weights occupy and what only a restart returns; page
    cache is reclaimable and not counted. ``None`` for a path that would leave *cgroup_root* (a ``..`` step) or that
    the OS cannot open.
    """
    if _has_parent_step(cgroup_path):
        return None
    stat = cgroup_root / cgroup_path.lstrip("/") / "memory.stat"
    try:
        text = stat.read_text(errors="replace")
    except (OSError, ValueError):  # ValueError: a NUL in the path
        return None
    for line in text.splitlines():
        key, _, value = line.partition(" ")
        if key == "anon" and (size := _ascii_int(value)) is not None:
            return size // MIB
    return None
