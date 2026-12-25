"""An install made for argus-iris keeps working after the rename to vramstoker (ADR-0033)."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

import pytest
from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily

from vramstoker import agent_read, legacy
from vramstoker.agent.docker import MANAGE_LABEL, label_true

ROOT = Path(__file__).resolve().parent.parent


def test_an_old_variable_is_read_under_the_new_name() -> None:
    env = {"IRIS_AGENT_NODE": "rtx3090", "IRIS_PORT": "8121", "PATH": "/bin"}
    assert legacy.adopt_env(env) == ["IRIS_AGENT_NODE", "IRIS_PORT"]
    assert env["VRAMSTOKER_AGENT_NODE"] == "rtx3090" and env["VRAMSTOKER_PORT"] == "8121"
    assert env["IRIS_AGENT_NODE"] == "rtx3090"  # a config that names the old variable still finds it


def test_the_new_name_wins_and_a_blank_one_does_not() -> None:
    env = {"IRIS_TAG": "0.7.0", "VRAMSTOKER_TAG": "0.8.0", "IRIS_BIND": "0.0.0.0", "VRAMSTOKER_BIND": " "}  # noqa: S104
    assert legacy.adopt_env(env) == ["IRIS_BIND"]
    assert env["VRAMSTOKER_TAG"] == "0.8.0" and env["VRAMSTOKER_BIND"] == "0.0.0.0"  # noqa: S104


def test_a_blank_old_variable_is_not_copied() -> None:
    env = {"IRIS_ZEROCONF": ""}
    assert legacy.adopt_env(env) == []
    assert "VRAMSTOKER_ZEROCONF" not in env


def test_the_process_environment_is_adopted_and_the_notice_names_no_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(legacy, "adopted", [])
    # Blank counts as unset to adopt_env, and setting it records what to restore: delenv records nothing when the
    # variable is absent, which would leave what adopt_env wrote behind.
    monkeypatch.setenv("VRAMSTOKER_AGENT_TOKEN", "")
    monkeypatch.setenv("IRIS_AGENT_TOKEN", "s3cret-agent-token")
    assert legacy.adopt_env() == ["IRIS_AGENT_TOKEN"]
    said = " ".join(legacy.notices(argv0="/usr/local/bin/argus-iris"))
    assert "IRIS_AGENT_TOKEN" in said and "argus-iris command" in said
    assert "s3cret-agent-token" not in said
    (only_env,) = legacy.notices(argv0="/usr/local/bin/vramstoker")
    assert "IRIS_AGENT_TOKEN" in only_env and "command" not in only_env


def test_adopting_in_a_test_leaves_no_token_behind() -> None:
    before = os.environ.get("VRAMSTOKER_AGENT_TOKEN")
    with pytest.MonkeyPatch.context() as inner:
        test_the_process_environment_is_adopted_and_the_notice_names_no_value(inner)
    assert os.environ.get("VRAMSTOKER_AGENT_TOKEN") == before


def test_nothing_old_means_nothing_said(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(legacy, "adopted", [])
    assert legacy.notices(argv0="/usr/local/bin/vramstoker") == []


def test_only_prefixed_names_have_an_old_name() -> None:
    assert legacy.old_env_name("VRAMSTOKER_OPERATOR_TOKEN") == "IRIS_OPERATOR_TOKEN"
    assert legacy.old_env_name("ARGUS_GPU_BROKER_TOKEN") is None


def test_the_old_command_is_still_installed() -> None:
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"]
    assert scripts["argus-iris"] == scripts["vramstoker"] == "vramstoker.cli:app"


def test_the_old_manage_label_still_opts_a_container_in() -> None:
    assert label_true({"vramstoker.manage": "true"})
    assert label_true({"argus.iris.manage": "true"})
    assert label_true({"argus.iris.manage": "true"}, MANAGE_LABEL)
    assert not label_true({"argus.iris.manage": "false"})
    # A label key the host chose itself is the only one read.
    assert not label_true({"argus.iris.manage": "true"}, "lab.manage")


class _Collector:
    def collect(self):  # noqa: ANN201
        gauge = GaugeMetricFamily("vramstoker_node_vram_free_mb", "Free VRAM (NVML)", labels=["node"])
        gauge.add_metric(["rtx3090"], 1024)
        counter = CounterMetricFamily("vramstoker_leases_ended", "Leases ended", labels=["state"])
        counter.add_metric(["released"], 3)
        other = GaugeMetricFamily("process_open_fds", "Not ours")
        other.add_metric([], 7)
        yield from legacy.with_old_metric_names((gauge, counter, other))


def _scrape() -> str:
    registry = CollectorRegistry()
    registry.register(_Collector())
    return generate_latest(registry).decode()


def test_each_metric_is_also_served_under_its_old_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(legacy.OLD_METRICS_ENV, raising=False)
    text = _scrape()
    assert 'vramstoker_node_vram_free_mb{node="rtx3090"} 1024.0' in text
    assert 'iris_node_vram_free_mb{node="rtx3090"} 1024.0' in text
    assert 'vramstoker_leases_ended_total{state="released"} 3.0' in text
    assert 'iris_leases_ended_total{state="released"} 3.0' in text
    assert text.count("process_open_fds 7.0") == 1


def test_the_old_metric_names_can_be_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(legacy.OLD_METRICS_ENV, "0")
    text = _scrape()
    assert "vramstoker_node_vram_free_mb" in text and "iris_" not in text


def test_the_agent_read_token_is_derived_as_before_the_rename() -> None:
    """A broker and an agent on different releases must derive the same token, so its label never changes."""
    expected = "7c0e27cd5b5fe051a11282901770330abe00bdac59fec0257e1d1d4868656352"
    assert agent_read.read_token("agent-token") == expected


def test_a_release_is_also_pushed_under_the_old_image_name() -> None:
    """An install that still pulls ghcr.io/.../argus-iris keeps getting releases, and runs them unedited."""
    import yaml  # noqa: PLC0415

    release = yaml.safe_load((ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8"))
    (meta,) = [s for s in release["jobs"]["publish-image"]["steps"] if s.get("id") == "meta"]
    assert meta["with"]["images"].splitlines() == [
        "ghcr.io/${{ github.repository_owner }}/vramstoker",
        "ghcr.io/${{ github.repository_owner }}/argus-iris",
    ]
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "/var/lib/argus-iris" in dockerfile  # the old compose files mount the state volume there
