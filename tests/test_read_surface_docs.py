"""The read-surface page lists the Resident.policy fields a client may rely on."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_the_read_surface_lists_policy_idle_s() -> None:
    text = (ROOT / "docs" / "read-surface.md").read_text()
    assert "`policy` (`pinned`, `idle_s`, `due_in_s`, `next`)" in text
