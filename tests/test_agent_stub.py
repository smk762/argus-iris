"""The committed agent stub fetches the pack flow, and only over https."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STUBS = ("AGENTS.md", ".cursor/rules/agent-coding-packs.mdc")


def test_the_agent_stub_refuses_a_plaintext_base_and_keeps_repo_rules() -> None:
    for rel in STUBS:
        text = (ROOT / rel).read_text()
        assert "audit/agent-flow?repo=argus-iris" in text
        assert "starts with https://" in text
        assert "plain http base is refused" in text
        assert "does not override rules already in this repo" in text
        assert "and follow it:" not in text
