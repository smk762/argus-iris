from __future__ import annotations

from pathlib import Path

from vramstoker.agent import procfs


def test_cgroup_v2_path() -> None:
    assert procfs.cgroup_v2_path("12:memory:/x\n") is None


def test_read_host_memory(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       31722496 kB\nMemFree:  100 kB\nMemAvailable:   18841600 kB\n")
    mem = procfs.read_host_memory(meminfo)
    assert mem is not None
    assert (mem.total_mb, mem.available_mb) == (30979, 18400)
    assert procfs.read_host_memory(tmp_path / "missing") is None
