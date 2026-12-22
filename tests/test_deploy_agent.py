"""deploy-agent.sh verifies the staged token file before replacing the live one."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_deploy_agent_verifies_staged_token_before_moving_it_into_place() -> None:
    text = (ROOT / "scripts" / "deploy" / "deploy-agent.sh").read_text(encoding="utf-8")
    check_idx = text.index('test -r "/token/$(basename "$next")"')
    move_idx = text.index('mv -f "$next" "$file"')
    assert check_idx < move_idx
    assert 'rm -f "$next"' in text[check_idx:move_idx]
