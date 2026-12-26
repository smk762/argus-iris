"""Every variable vramstoker reads is declared, keeps its old name, and comes from the process environment only."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
import typer
import yaml
from argus_cortex.settings import service_env
from argus_cortex.settings.declared import render_env_example

from vramstoker import declared, legacy
from vramstoker.agent.app import AgentSettings
from vramstoker.broker.config import BrokerConfig, ingress, load_config, report_only
from vramstoker.cli import app
from vramstoker.guards import allowed_hosts

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "vramstoker"
BY_NAME = {s.name: s for s in declared.SETTINGS}
OWN = [s for s in declared.SETTINGS if s.name.startswith(legacy.ENV_PREFIX)]
RENAMED = [s for s in OWN if s.name != legacy.OLD_METRICS_ENV]  # that one came with the rename


@pytest.fixture(autouse=True)
def _nothing_set(monkeypatch: pytest.MonkeyPatch) -> None:
    for setting in declared.SETTINGS:
        for name in (setting.name, *setting.aliases):
            monkeypatch.delenv(name, raising=False)


def test_names_follow_adr_0033_and_the_shared_ones_are_cortexs() -> None:
    assert {s.name for s in declared.SETTINGS} - {s.name for s in OWN} == {
        "ARGUS_GPU_BROKER_TOKEN",
        "ARGUS_GPU_BROKER_URL",
    }
    assert not [s.name for s in OWN if s.name.startswith(service_env("vramstoker", "X")[:-1])]


def test_every_renamed_setting_is_still_read_under_its_old_name(monkeypatch: pytest.MonkeyPatch) -> None:
    for setting in RENAMED:
        assert setting.aliases == (legacy.old_env_name(setting.name),)
        monkeypatch.setenv(setting.aliases[0], "old")
        assert setting.get() == "old" and setting.source() == f"env:{setting.aliases[0]}"
        monkeypatch.setenv(setting.name, " ")  # blank is unset
        assert setting.get() == "old"
        monkeypatch.setenv(setting.name, "new")
        assert setting.get() == "new"


def test_a_guard_still_works_under_its_old_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("IRIS_REPORT_ONLY", "1")
    monkeypatch.setenv("IRIS_ALLOWED_HOSTS", "gpu.example.net")
    monkeypatch.setenv("IRIS_AGENT_CONTAINERS", "comfyui")
    monkeypatch.setenv("IRIS_AGENT_TOKEN", "made-up")
    config = tmp_path / "vramstoker.yaml"
    config.write_text("nodes: {}\nadmission: enforce\n")
    assert report_only() and load_config(config).admission == "observe"
    assert allowed_hosts() == {"gpu.example.net"}
    agent = AgentSettings.from_env()
    assert agent.containers == {"comfyui"} and agent.token == "made-up"


def test_a_report_only_typo_is_refused_not_read_as_off(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = tmp_path / "vramstoker.yaml"
    config.write_text("nodes: {}\nadmission: enforce\n")
    monkeypatch.setenv("VRAMSTOKER_REPORT_ONLY", "enabled")
    with pytest.raises(ValueError, match="VRAMSTOKER_REPORT_ONLY"):
        load_config(config)
    monkeypatch.setenv("VRAMSTOKER_INGRESS", "enabled")  # this one opens something: unrecognised stays off
    assert not ingress()


def test_no_setting_is_read_from_the_suite_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The agent reads no env file (ADR-0029); the broker takes only the tokens its config names (ADR-0011), which
    `serve` applies (test_cli.py)."""
    suite = tmp_path / "suite.env"
    suite.write_text("".join(f"{n}=from-file\n" for s in declared.SETTINGS for n in (s.name, *s.aliases)))
    suite.chmod(0o600)
    monkeypatch.setenv("ARGUS_ENV_FILE", str(suite))
    for setting in declared.SETTINGS:
        assert setting.get() == setting.default, setting.name
    agent = AgentSettings.from_env()
    assert agent.token is None and agent.containers == frozenset()


def test_an_agent_with_blank_settings_gets_the_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    plain = AgentSettings.from_env()
    assert plain == AgentSettings(node=plain.node)  # the declared defaults are the dataclass's
    for setting in RENAMED:
        monkeypatch.setenv(setting.name, "")
    assert AgentSettings.from_env() == plain


def test_the_config_names_the_declared_tokens() -> None:
    config = BrokerConfig(nodes={})
    names = {config.caller_token_env, config.agent_token_env, config.operator_token_env}
    assert all(BY_NAME[n].secret for n in names)


def test_the_commands_options_are_declared_with_the_same_defaults() -> None:
    """cli.py spells them out: `vramstoker version` runs without argus-cortex, which declared.py needs."""
    found = 0
    for command in typer.main.get_command(app).commands.values():
        for param in command.params:
            if not param.envvar:
                continue
            found += 1
            setting = BY_NAME[param.envvar]
            shown = setting.default if setting.default is not None else setting.example
            if param.default is not None:
                assert str(param.default) == shown, f"{command.name} --{param.name}"
            else:
                assert setting.default is None, f"{command.name} --{param.name}"
    assert found >= 8


def test_only_declared_and_legacy_read_the_environment() -> None:
    """Everything else goes through a declared setting. What is left reads or writes a name the config gives."""
    allowed = {"declared.py", "legacy.py", "cli.py", "broker/caller_token.py"}
    reads = {
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute) and node.attr in {"environ", "getenv"}
    }
    assert reads <= allowed


def test_every_declared_setting_is_used() -> None:
    source = "\n".join(p.read_text(encoding="utf-8") for p in SRC.rglob("*.py") if p.name != "declared.py")
    unused = [
        attr
        for attr, value in vars(declared).items()
        if isinstance(value, declared.EnvSetting)
        and not re.search(rf"\bdeclared\.{re.escape(attr)}\b", source)
        and not re.search(rf"""from\s+[\w.]*declared\s+import\b[^;\n]*\b{re.escape(attr)}\b""", source)
        and not re.search(rf"""['"]{re.escape(value.name)}['"]""", source)
    ]
    assert not unused


def test_the_example_lists_every_setting_and_shows_no_secret() -> None:
    text = render_env_example(declared.SETTINGS, command="x")
    for setting in declared.SETTINGS:
        assert f"\n# {setting.name}=" in text
        if setting.secret:
            assert f"# {setting.name}=\n" in text


@pytest.mark.parametrize(
    "rel",
    [
        "deploy/broker.compose.yaml",
        "deploy/agent.compose.yaml",
        "deploy/broker.staging.compose.yaml",
        "deploy/standalone/compose.yaml",
    ],
)
def test_a_compose_file_sets_only_declared_variables(rel: str) -> None:
    for name, spec in yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))["services"].items():
        own = {n for n in spec["environment"] if n.startswith(legacy.ENV_PREFIX)}
        assert own <= BY_NAME.keys(), f"{rel} {name}"


# Variables documented in deploy/.env.example as intentionally NOT set in .env (e.g. bearer credentials).
_DEPLOY_ENV_EXCLUDED = frozenset({"VRAMSTOKER_AGENT_READ_TOKEN"})


def _deploy_example_keys(text: str) -> set[str]:
    """Variable names declared as KEY=... (active or commented) in deploy/.env.example."""
    return set(re.findall(r"^(?:#\s*)?([A-Z0-9_]+)\s*=", text, re.M))


def test_the_deploy_example_documents_what_its_compose_files_take() -> None:
    documented = (ROOT / "deploy" / ".env.example").read_text(encoding="utf-8")
    keys = _deploy_example_keys(documented)
    for rel in ("broker.compose.yaml", "agent.compose.yaml", "broker.staging.compose.yaml"):
        taken = re.findall(r"\$\{([A-Z0-9_]+)", (ROOT / "deploy" / rel).read_text(encoding="utf-8"))
        assert not [n for n in taken if n not in keys and n not in _DEPLOY_ENV_EXCLUDED], rel
    # Substring or prose mentions must not satisfy the check.
    assert "TOKEN" not in _deploy_example_keys("# mentions TOKEN in prose\nTOKEN_SECRET=1\n")
