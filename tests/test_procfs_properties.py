"""Property tests for the procfs readers (#110): whatever a /proc or cgroup file holds, each reader answers with a
value or ``None`` and never raises, because one raise fails the agent's whole poll.

Example tests (``test_procfs.py``) cover the lines seen on real hosts; these generate the rest: arbitrary text and
bytes, every container runtime's way of writing an id, and host paths that carry none.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from vramstoker.agent import procfs
from vramstoker.models import MIB

text = st.text(max_size=200)
hex64 = st.text("0123456789abcdef", min_size=64, max_size=64)
# A cgroup name as systemd, Docker and Kubernetes write them. Never 64 hex characters, never "..".
segment = st.from_regex(r"[A-Za-z0-9_.@-]{1,20}", fullmatch=True).filter(lambda s: s not in (".", ".."))
prefix = st.lists(segment, max_size=3).map(lambda parts: "".join(f"/{p}" for p in parts))
v1_lines = st.lists(
    st.sampled_from(["12:memory:/", "5:cpu,cpuacct:/user.slice", "1:name=systemd:/init.scope"]), max_size=2
).map(lambda lines: "".join(f"{line}\n" for line in lines))

# How each runtime names a container's cgroup (procfs._CONTAINER_ID's comment).
CONTAINER_PATHS = (
    "/system.slice/docker-{id}.scope",  # Docker, systemd cgroup driver
    "/docker/{id}",  # Docker, cgroupfs driver
    "/docker/{id}/init",  # a nested cgroup inside the container
    "/kubepods/besteffort/pod1/cri-containerd-{id}.scope",  # containerd
    "/kubepods.slice/kubepods-pod1.slice/cri-containerd-{id}.scope",
    "/machine.slice/libpod-{id}.scope",  # podman
    "/machine.slice/libpod-{id}.scope/container",
    "/user.slice/user-1000.slice/user@1000.service/user.slice/libpod-{id}.scope/container",  # rootless podman
)


@pytest.fixture(scope="module")
def scratch(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One directory for the whole module: every example rewrites the same two files."""
    return tmp_path_factory.mktemp("procfs")


@given(text)
@example("0::")
@example("0::   ")
@example("0::/..")
@example(":::")
def test_the_cgroup_parsers_never_raise(raw: str) -> None:
    cid = procfs.container_id_from_cgroup(raw)
    assert cid is None or (len(cid) == 64 and set(cid) <= set("0123456789abcdef"))
    path = procfs.cgroup_v2_path(raw)
    # Blank is not a usable path: the contract is None, not "". ``path and ...`` is the wrong check — ``""`` is
    # falsy, so that assert fails even when the return has no ".." step.
    assert path is None or path != ""
    assert path is None or ".." not in path.split("/")


@pytest.mark.parametrize("raw", ["0::", "0::\n", "0::   ", "0::\t", "0:: \n", "12:memory:/\n0::\n"])
def test_a_blank_cgroup_v2_path_is_unusable(raw: str) -> None:
    """A ``0::`` line with no path names nothing under the host cgroup root, so it is not returned.

    The kernel writes ``0::/`` for the root. A blank path must be ``None``, not ``""``: an empty string is not a
    cgroup path, and ``read_anon_mb`` would otherwise open the root's ``memory.stat``.
    """
    assert procfs.cgroup_v2_path(raw) is None


@given(template=st.sampled_from(CONTAINER_PATHS), cid=hex64, before=v1_lines, under=prefix)
def test_a_container_line_gives_its_id(template: str, cid: str, before: str, under: str) -> None:
    path = template.format(id=cid)
    assert procfs.container_id_from_cgroup(f"{before}0::{path}\n") == cid
    # cgroup v1 (and hybrid) lines name a controller before the path; nested under another cgroup it is the same id.
    assert procfs.container_id_from_cgroup(f"{before}4:memory:{under}{path}\n0::/\n") == cid
    assert procfs.cgroup_v2_path(f"{before}0::{under}{path}\n") == f"{under}{path}"


@given(parts=st.lists(segment, max_size=5), before=v1_lines)
@example(parts=["user.slice", "user-1000.slice", "session-784.scope"], before="")
@example(parts=[], before="")
def test_a_host_line_gives_no_container(parts: list[str], before: str) -> None:
    path = "/" + "/".join(parts)
    assert procfs.container_id_from_cgroup(f"{before}0::{path}\n") is None
    assert procfs.cgroup_v2_path(f"{before}0::{path}\n") == path


@given(cid=hex64, extra=st.text("0123456789abcdef", min_size=1, max_size=8), where=st.sampled_from(["before", "after"]))
def test_a_longer_hex_name_is_not_a_container_id(cid: str, extra: str, where: str) -> None:
    name = extra + cid if where == "before" else cid + extra
    assert procfs.container_id_from_cgroup(f"0::/system.slice/docker-{name}.scope\n") is None
    assert procfs.container_id_from_cgroup(f"0::/docker/{name}\n") is None


@given(head=prefix, tail=prefix, ups=st.integers(1, 3))
# Found by this test (#110): only a leading "/.." was refused, so a ".." further in was returned as usable.
@example(head="/a", tail="/b", ups=1)
@example(head="", tail="/init.scope", ups=2)  # what a private cgroup namespace shows
def test_a_path_with_a_parent_step_is_unusable(head: str, tail: str, ups: int) -> None:
    path = head + "/.." * ups + tail
    assert procfs.cgroup_v2_path(f"0::{path}\n") is None


@given(root=prefix, path=st.one_of(text, st.lists(st.sampled_from(["..", "a", "", "."]), max_size=6).map("/".join)))
@example(root="", path="/a\x00b")  # found by this test (#110): a path the OS refuses to open raised ValueError
@example(root="", path="/../outside")  # one step up from the root is the directory holding the 7 MiB figure
@example(root="/cg", path="/../../outside")
def test_anon_memory_is_only_read_under_the_cgroup_root(scratch: Path, root: str, path: str) -> None:
    (scratch / "outside").mkdir(exist_ok=True)
    (scratch / "outside" / "memory.stat").write_text(f"anon {7 * MIB}\n")
    (scratch / "memory.stat").write_text(f"anon {9 * MIB}\n")
    cgroup_root = scratch / "cg" / root.lstrip("/")
    cgroup_root.mkdir(parents=True, exist_ok=True)
    # Nothing was written under the root, so any figure would have come from outside it. And it never raises.
    assert procfs.read_anon_mb(cgroup_root, path) is None


@given(st.one_of(text.map(str.encode), st.binary(max_size=200)))
# Found by this test (#110): str.isdigit() is true for digits int() refuses, and a file that is not UTF-8 raised.
@example("MemTotal: ² kB\nMemAvailable: 1 kB\n".encode())
@example(b"MemTotal: \xff kB\n")
@example(b"MemTotal: " + b"9" * 5000 + b" kB\nMemAvailable: 1 kB\n")  # ASCII digits, and more than int() converts
def test_host_memory_never_raises(scratch: Path, raw: bytes) -> None:
    meminfo = scratch / "meminfo"
    meminfo.write_bytes(raw)
    mem = procfs.read_host_memory(meminfo)
    assert mem is None or (mem.total_mb >= 0 and mem.available_mb >= 0)


@given(st.one_of(text.map(str.encode), st.binary(max_size=200)))
@example("anon ²\n".encode())  # found by this test (#110), as above
@example(b"anon \xff\n")
@example(b"anon 1 2\n")
@example(b"anon " + b"9" * 5000 + b"\n")
def test_anon_memory_never_raises(scratch: Path, raw: bytes) -> None:
    cg = scratch / "anon"
    cg.mkdir(exist_ok=True)
    (cg / "memory.stat").write_bytes(raw)
    anon = procfs.read_anon_mb(scratch, "/anon")
    assert anon is None or anon >= 0


kb = st.integers(0, 2**40)
other_fields = st.lists(
    st.tuples(st.sampled_from(["MemFree", "Buffers", "Cached", "HugePages_Total", "SwapTotal"]), kb), max_size=4
)


@given(total=kb, available=kb, others=other_fields, pad=st.integers(1, 12), cut=st.data())
def test_host_memory_is_read_from_any_well_formed_meminfo(scratch, total, available, others, pad, cut) -> None:
    lines = [("MemTotal", total), ("MemAvailable", available), *others]
    lines = cut.draw(st.permutations(lines))
    meminfo = scratch / "meminfo"
    meminfo.write_text("".join(f"{k}:{' ' * pad}{v} kB\n" for k, v in lines))
    mem = procfs.read_host_memory(meminfo)
    assert mem is not None
    assert (mem.total_mb, mem.available_mb) == (total // 1024, available // 1024)
    # Without either figure there is no reading, rather than half of one.
    meminfo.write_text("".join(f"{k}: {v} kB\n" for k, v in lines if k != "MemAvailable"))
    assert procfs.read_host_memory(meminfo) is None


@given(anon=st.integers(0, 2**50), others=st.lists(st.tuples(st.sampled_from(["file", "anon_thp", "shmem"]), kb)))
def test_anon_memory_is_the_anon_line_in_mib(scratch: Path, anon: int, others: list[tuple[str, int]]) -> None:
    cg = scratch / "anon"
    cg.mkdir(exist_ok=True)
    half = len(others) // 2
    lines = [*others[:half], ("anon", anon), *others[half:]]
    (cg / "memory.stat").write_text("".join(f"{k} {v}\n" for k, v in lines))
    assert procfs.read_anon_mb(scratch, "/anon") == anon // MIB
