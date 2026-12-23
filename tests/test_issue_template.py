"""The bug report form must tell reporters to strip secrets from pasted config."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_the_config_issue_field_asks_to_redact_secrets() -> None:
    text = (ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml").read_text()
    config = text.split("id: config", 1)[1]
    assert "Remove any tokens, passwords or API keys before you paste." in config
