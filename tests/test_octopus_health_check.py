"""The hourly health-check runbook must fail when no `iris-broker` target exists.

`.octopus/project/runbooks/health-check.ocl` runs `verify.sh` on `Octopus.Action.TargetRoles = "iris-broker"`
in `production` on an hourly schedule. When `allow_deployments_to_no_targets = true`, Octopus skips the step
and reports the runbook run as succeeded whenever zero `iris-broker` targets are registered or tagged in
`production`. Its connectivity policy must forbid zero-target runs (`allow_deployments_to_no_targets = false`)
and must not exclude or skip unhealthy targets.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEALTH_CHECK_OCL = ROOT / ".octopus" / "project" / "runbooks" / "health-check.ocl"

_ASSIGN = re.compile(r"^([A-Za-z0-9_.]+)\s*=\s*(.+)$")


def _extract_block(text: str, header: str) -> str:
    """Return the body of a top-level `<header> { ... }` OCL block."""
    match = re.search(rf"(?m)^{re.escape(header)}\s*\{{", text)
    assert match is not None, f"missing `{header} {{ ... }}` block"
    depth = 1
    index = match.end()
    start = index
    in_string = False
    while index < len(text) and depth > 0:
        char = text[index]
        if in_string and char == "\\":
            index += 1  # the escaped character can't end the string
        elif char == '"':
            in_string = not in_string
        elif not in_string:
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return text[start:index]
        index += 1
    raise AssertionError(f"unclosed `{header}` block")


def _parse_assignments(block: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in block.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _ASSIGN.match(line)
        if match:
            values[match.group(1)] = match.group(2).strip()
    return values


def test_health_check_runbook_fails_when_no_broker_target_exists() -> None:
    text = HEALTH_CHECK_OCL.read_text(encoding="utf-8")
    policy = _parse_assignments(_extract_block(text, "connectivity_policy"))

    assert policy.get("allow_deployments_to_no_targets") == "false", (
        "health-check.ocl must set allow_deployments_to_no_targets = false so a run with zero "
        f"iris-broker targets fails instead of passing silently; got {policy!r}"
    )
    assert policy.get("exclude_unhealthy_targets", "false") == "false"
    assert policy.get("skip_machine_behavior", '"None"') == '"None"'


def test_health_check_runbook_targets_iris_broker_without_guided_failure() -> None:
    text = HEALTH_CHECK_OCL.read_text(encoding="utf-8")
    top = _parse_assignments(text.split("connectivity_policy", 1)[0])
    assert top.get("default_guided_failure_mode") == '"Off"'
    assert top.get("environments") == '["production"]'

    process = _extract_block(text, "process")
    assert re.search(r'(?m)^\s*Octopus\.Action\.TargetRoles\s*=\s*"iris-broker"\s*$', process) is not None
    assert "Octopus.Action.GuidedFailure" not in process


def test_extract_block_skips_a_nested_block_with_the_same_header() -> None:
    text = 'step "x" {\n    policy {\n        a = 1\n    }\n}\n\npolicy {\n    a = 2\n}\n'
    assert _parse_assignments(_extract_block(text, "policy")) == {"a": "2"}


def test_extract_block_ends_a_string_after_an_escaped_backslash() -> None:
    text = 'policy {\n    path = "C:\\\\"\n}\n\nother {\n    note = "}"\n}\n'
    assert _extract_block(text, "policy") == '\n    path = "C:\\\\"\n'


def test_no_runbook_that_acts_on_a_target_succeeds_without_one() -> None:
    """Evict, warm and restart too: a run that reached no machine did nothing, and must not read as done."""
    paths = sorted(HEALTH_CHECK_OCL.parent.glob("*.ocl"))
    assert paths, f"no runbooks found in {HEALTH_CHECK_OCL.parent}"
    checked = 0
    for path in paths:
        text = path.read_text(encoding="utf-8")
        if "Octopus.Action.TargetRoles" in text:
            policy = _parse_assignments(_extract_block(text, "connectivity_policy"))
            assert policy.get("allow_deployments_to_no_targets") == "false", path.name
            checked += 1
    assert checked > 0, "no runbook with Octopus.Action.TargetRoles was checked"
