"""``vramstoker serve`` takes the tokens its config names from the suite file, and nothing else; ``bench`` takes the caller's."""

from __future__ import annotations

import os
import subprocess
import sys

import httpx
import pytest
from typer.testing import CliRunner

from vramstoker.cli import app

# Made-up names: a real one may be exported in the shell, and a failed assert would print it.
CALLER, AGENT, SERVICE, OTHER = (
    "VRAMSTOKER_TEST_CALLER_TOKEN",
    "VRAMSTOKER_TEST_AGENT_TOKEN",
    "VRAMSTOKER_TEST_SVC_TOKEN",
    "VRAMSTOKER_TEST_OTHER",
)


def test_serve_reads_only_its_token_names_from_the_suite_file(tmp_path, monkeypatch) -> None:
    suite = tmp_path / "suite.env"
    suite.write_text(f"{CALLER}=from-file\n{AGENT}=from-file\n{SERVICE}=from-file\n{OTHER}=from-file\n")
    suite.chmod(0o600)
    config = tmp_path / "vramstoker.yaml"
    config.write_text(
        f"""
nodes:
  rtx3090: {{agent_url: "http://192.0.2.10:9110"}}
caller_token_env: {CALLER}
agent_token_env: {AGENT}
services:
  - id: lens
    node: rtx3090
    adapter: argus-http
    base_url: http://192.0.2.10:8100
    token_env: {SERVICE}
"""
    )
    monkeypatch.setenv("ARGUS_ENV_FILE", str(suite))
    monkeypatch.setenv(AGENT, "from-environment")  # the environment wins
    monkeypatch.setenv(CALLER, "")  # blank (compose's ${NAME:-}) falls through to the file
    for name in (SERVICE, OTHER):
        monkeypatch.delenv(name, raising=False)
    seen: dict[str, str | None] = {}

    def fake_run(_app, **_kwargs) -> None:
        seen.update({name: os.environ.get(name) for name in (CALLER, AGENT, SERVICE, OTHER)})

    monkeypatch.setattr("uvicorn.run", fake_run)
    try:
        result = CliRunner().invoke(app, ["serve", "--config", str(config)])
    finally:
        for name in (CALLER, SERVICE, OTHER):  # apply() wrote to os.environ behind monkeypatch's back
            os.environ.pop(name, None)
    assert result.exit_code == 0, result.output
    assert seen == {CALLER: "from-file", AGENT: "from-environment", SERVICE: "from-file", OTHER: None}
    assert "from-file" not in result.output and CALLER in result.output  # names, never a value


def test_serve_reads_a_token_the_suite_file_names_as_argus_iris_did(tmp_path, monkeypatch) -> None:
    """A broker.env written before the rename names its tokens IRIS_* (ADR-0033)."""
    old_agent, old_other = "IRIS_TEST_AGENT_TOKEN", "IRIS_TEST_OTHER"
    suite = tmp_path / "broker.env"
    suite.write_text(f"{old_agent}=old-name\n{CALLER}=new-name\n{old_other}=not-asked-for\n")
    suite.chmod(0o600)
    config = tmp_path / "vramstoker.yaml"
    config.write_text(f"nodes: {{}}\ncaller_token_env: {CALLER}\nagent_token_env: {AGENT}\n")
    monkeypatch.setenv("ARGUS_ENV_FILE", str(suite))
    names = (CALLER, AGENT, OTHER, old_agent, old_other)
    for name in names:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("vramstoker.legacy.adopted", [])
    seen: dict[str, str | None] = {}
    monkeypatch.setattr("uvicorn.run", lambda _app, **_kw: seen.update({n: os.environ.get(n) for n in names}))
    try:
        result = CliRunner().invoke(app, ["serve", "--config", str(config)])
    finally:
        for name in names:
            os.environ.pop(name, None)
    assert result.exit_code == 0, result.output
    assert seen[AGENT] == "old-name" and seen[CALLER] == "new-name"
    assert seen[OTHER] is None and seen[old_other] is None  # only the names the config gives, under either prefix
    assert old_agent in result.output and "deprecated" in result.output and "old-name" not in result.output


@pytest.mark.parametrize("command", ["serve", "agent"])
@pytest.mark.parametrize("override", [None, "192.0.2.10"])
def test_binds_to_localhost_unless_overridden(tmp_path, monkeypatch, command, override):
    names = {"serve": "VRAMSTOKER_HOST", "agent": "VRAMSTOKER_AGENT_HOST"}
    monkeypatch.delenv(names[command], raising=False)
    if override:
        monkeypatch.setenv(names[command], override)
    config = tmp_path / "vramstoker.yaml"
    config.write_text("nodes: {gpu: {agent_url: 'http://192.0.2.10:9110'}}\n")
    monkeypatch.setenv("VRAMSTOKER_CONFIG", str(config))
    bound = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: bound.update(kw))
    monkeypatch.setattr("vramstoker.server.app.create_app", lambda *a, **kw: None)
    monkeypatch.setattr("vramstoker.agent.app.create_app", lambda *a, **kw: None)
    result = CliRunner().invoke(app, [command])
    assert result.exit_code == 0, result.output
    assert bound["host"] == (override or "127.0.0.1")


def test_the_agent_announces_the_port_it_was_told_to_listen_on(monkeypatch) -> None:
    monkeypatch.setenv("VRAMSTOKER_AGENT_NODE", "gpu0")
    seen = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: seen.update(kw))
    monkeypatch.setattr("vramstoker.agent.app.create_app", lambda settings=None, **kw: seen.update(settings=settings))
    result = CliRunner().invoke(app, ["agent", "--port", "9200"])
    assert result.exit_code == 0, result.output
    assert seen["port"] == 9200 and seen["settings"] and seen["settings"].port == 9200


def _check(tmp_path, admission: str, rules: str, name: str) -> tuple:
    config, policy = tmp_path / f"{name}.yaml", tmp_path / f"{name}-policy.yaml"
    config.write_text(f"admission: {admission}\nnodes:\n  rtx3090: {{agent_url: 'http://192.0.2.10:9110'}}\n")
    policy.write_text(f"residents:\n{rules}")
    return str(config), str(policy)


def test_check_flags_admission_and_newly_enforced_rules(tmp_path, monkeypatch) -> None:
    import json

    monkeypatch.delenv("VRAMSTOKER_REPORT_ONLY", raising=False)
    quiet = "  - match: {node: rtx3090}\n    idle_kill: 5m\n"
    loud = quiet + "    enforce: true\n"
    old = _check(tmp_path, "observe", quiet, "old")
    run = CliRunner().invoke

    same = run(
        app, ["check", "-c", old[0], "--policy", old[1], "--previous-config", old[0], "--previous-policy", old[1]]
    )
    assert same.exit_code == 0 and json.loads(same.stdout)["approval"] == []

    new = _check(tmp_path, "enforce", loud, "new")
    out = run(
        app, ["check", "-c", new[0], "--policy", new[1], "--previous-config", old[0], "--previous-policy", old[1]]
    )
    approval = json.loads(out.stdout)["approval"]
    assert approval[0] == "admission observe -> enforce" and "enforced rule" in approval[1]

    # Already enforced and unchanged: nothing to approve.
    again = run(
        app, ["check", "-c", new[0], "--policy", new[1], "--previous-config", new[0], "--previous-policy", new[1]]
    )
    assert json.loads(again.stdout)["approval"] == []

    first = run(app, ["check", "-c", new[0], "--policy", new[1], "--previous-config", str(tmp_path / "none.yaml")])
    assert json.loads(first.stdout)["approval"] == ["no previous config to compare against"]


def test_check_fails_on_a_bad_file(tmp_path) -> None:
    bad = tmp_path / "vramstoker.yaml"
    bad.write_text("admission: sometimes\n")
    out = CliRunner().invoke(app, ["check", "-c", str(bad)])
    assert out.exit_code == 1 and "invalid" in out.stderr


def test_check_asks_for_approval_when_the_deployed_file_no_longer_loads(tmp_path, monkeypatch) -> None:
    import json

    monkeypatch.delenv("VRAMSTOKER_REPORT_ONLY", raising=False)
    new = _check(tmp_path, "observe", "  - match: {node: rtx3090}\n    idle_kill: 5m\n", "new")
    stale = tmp_path / "stale.yaml"
    stale.write_text("admission: observe\nnodes: {}\na_key_this_release_dropped: 1\n")
    out = CliRunner().invoke(app, ["check", "-c", new[0], "--policy", new[1], "--previous-config", str(stale)])
    assert out.exit_code == 0, out.output
    assert "does not load" in json.loads(out.stdout)["approval"][0]


def test_check_asks_for_approval_on_any_difference(tmp_path, monkeypatch) -> None:
    import json

    monkeypatch.delenv("VRAMSTOKER_REPORT_ONLY", raising=False)
    broad = "  - match: {node: rtx3090}\n    idle_kill: 5m\n    enforce: true\n"
    narrow = "  - match: {node: rtx3090, ollama: 'llama*'}\n    keepalive: always\n    enforce: true\n"
    old = _check(tmp_path, "enforce", narrow + broad, "old")

    def approval(new: tuple) -> list[str]:
        args = ["check", "-c", new[0], "--policy", new[1], "--previous-config", old[0], "--previous-policy", old[1]]
        out = CliRunner().invoke(app, args)
        assert out.exit_code == 0, out.output
        summary = json.loads(out.stdout)
        assert set(summary) == {"admission", "nodes", "enforced", "approval"}  # the comparison's dumps are not printed
        return summary["approval"]

    # Rules are first-match: the same two rules the other way round govern differently.
    assert approval(_check(tmp_path, "enforce", broad + narrow, "swapped")) == ["policy changed: residents"]
    # A removed rule.
    assert approval(_check(tmp_path, "enforce", narrow, "fewer")) == ["policy changed: residents"]

    # A config field that lets admission act.
    reclaim = _check(tmp_path, "enforce", narrow + broad, "reclaim")
    with open(reclaim[0], "a") as f:
        f.write("lease_stall_reclaim: true\n")
    assert approval(reclaim) == ["config changed: lease_stall_reclaim"]

    # A comment is not a difference.
    commented = _check(tmp_path, "enforce", narrow + broad, "commented")
    with open(commented[0], "a") as f:
        f.write("# a note\n")
    assert approval(commented) == []


def test_without_the_cli_extra_the_command_says_what_to_install() -> None:
    # A None entry in sys.modules makes the import fail as if typer were not installed.
    code = "import sys; sys.modules['typer'] = None; import vramstoker.cli"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert done.returncode == 1
    assert "vramstoker[server,cli]" in done.stderr and "Traceback" not in done.stderr


@pytest.mark.parametrize(
    ("in_file", "in_environment", "sent"),
    [
        (CALLER, "", "from-file"),  # blank is compose's ${NAME:-}
        (CALLER, "from-environment", "from-environment"),
        ("IRIS_TEST_CALLER_TOKEN", "", "from-file"),  # a broker.env written before the rename (ADR-0033)
    ],
)
def test_bench_sends_the_caller_token_the_broker_reads(tmp_path, monkeypatch, in_file, in_environment, sent) -> None:
    """A fleet broker's tokens are in a file and not in its environment (ADR-0011), and bench runs in its container."""
    suite = tmp_path / "broker.env"
    suite.write_text(f"{in_file}=from-file\n{OTHER}=not-asked-for\n")
    suite.chmod(0o600)
    config = tmp_path / "vramstoker.yaml"
    config.write_text(f"nodes: {{}}\ncaller_token_env: {CALLER}\n")
    monkeypatch.setenv("ARGUS_ENV_FILE", str(suite))
    monkeypatch.setattr("vramstoker.legacy.adopted", [])
    names = (CALLER, OTHER, "IRIS_TEST_CALLER_TOKEN")
    for name in names:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(CALLER, in_environment)
    seen: list[str | None] = []

    def broker(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Authorization"))
        return httpx.Response(503)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(broker), **kw))
    try:
        result = CliRunner().invoke(app, ["bench", "--config", str(config)])
        assert os.environ.get(OTHER) is None
    finally:
        for name in names:  # apply() wrote to os.environ behind monkeypatch's back
            os.environ.pop(name, None)
    assert seen == [f"Bearer {sent}"], result.output
    assert "from-file" not in result.output
