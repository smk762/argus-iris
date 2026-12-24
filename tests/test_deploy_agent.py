"""deploy-agent.sh verifies the staged token file before replacing the live one."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_deploy_agent_verifies_staged_token_before_moving_it_into_place() -> None:
    text = (ROOT / "scripts" / "deploy" / "deploy-agent.sh").read_text(encoding="utf-8")
    pattern = re.compile(
        r'if ! docker run [^\n]*\\\n\s*test -r "/token/\$\(basename "\$next"\)"\s*;\s*then\n'
        r"(?P<body>.*?)^\s*fi\n"
        r'\s*mv -f "\$next" "\$file"',
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(text)
    assert match is not None, "expected test -r inside an if ! ...; then ... fi block immediately gating mv -f"
    body = match.group("body")
    assert 'rm -f "$next"' in body
    assert "exit 1" in body
