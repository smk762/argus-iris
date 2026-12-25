"""deploy/.env.example must not invite putting the staging read token in .env."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_env_example_keeps_the_staging_read_token_out_of_dotenv() -> None:
    text = (ROOT / "deploy" / ".env.example").read_text()
    assert "# --- Shared" in text
    header = text.split("# --- Shared", 1)[0]
    assert "VRAMSTOKER_AGENT_READ_TOKEN" in header and "NOT read" in header
    assert "# VRAMSTOKER_AGENT_READ_TOKEN=" not in text
    assert not re.search(r"(?m)^\s*VRAMSTOKER_AGENT_READ_TOKEN=", text)
    assert "Do not put VRAMSTOKER_AGENT_READ_TOKEN here" in text
