"""DESIGN.md says what a client sees after a queued lease is dropped or a grant is reclaimed."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_the_design_says_how_a_client_learns_a_queued_or_granted_lease_was_lost() -> None:
    text = " ".join((ROOT / "DESIGN.md").read_text().split())
    assert "returns that lease as `expired` while the broker still holds it" in text
    assert "A later heartbeat of that id is `404`" in text
    assert "resume=<id>` if the work is still running" in text
