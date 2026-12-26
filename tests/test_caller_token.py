"""The broker's generated caller token (ADR-0014): made once, kept private, never in place of one that is set."""

from __future__ import annotations

import os
import stat
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from vramstoker import declared
from vramstoker.broker.caller_token import TOKEN_FILE, ensure_caller_token
from vramstoker.broker.config import BrokerConfig
from vramstoker.cli import app as cli
from vramstoker.server.app import create_app

NAME = "ARGUS_GPU_BROKER_TOKEN"
CONFIG = {"nodes": {"gpu0": {"agent_url": "http://127.0.0.1:9110"}}}
LEASE = {"tenant": "t", "target": "x", "vram_mb": 0}


@pytest.fixture
def standalone(tmp_path, monkeypatch):
    """A standalone broker's environment: generation on, a state directory, and no token set. setenv (not delenv)
    so the token the broker puts in the environment is removed again after the test."""
    monkeypatch.setenv(declared.GENERATE_CALLER_TOKEN.name, "1")
    monkeypatch.setenv("VRAMSTOKER_STATE_DIR", str(tmp_path))
    monkeypatch.setenv(NAME, "")
    return tmp_path / TOKEN_FILE


def config() -> BrokerConfig:
    return BrokerConfig.model_validate(CONFIG)


def test_a_standalone_broker_makes_its_token_once_and_keeps_it_private(standalone):
    assert ensure_caller_token(config()) == "generated"
    token = os.environ[NAME]
    assert len(token) >= 40 and standalone.read_text().strip() == token
    assert stat.S_IMODE(standalone.stat().st_mode) == 0o600

    os.environ[NAME] = ""  # a restart: the environment is fresh, the file is not
    assert ensure_caller_token(config()) == "read"
    assert os.environ[NAME] == token


def test_the_generated_token_opens_the_write_routes_and_health_says_so(standalone):
    client = TestClient(create_app(config(), poll=False))
    token = standalone.read_text().strip()
    assert client.get("/health").json()["caller_token"] is True
    assert client.post("/leases", json=LEASE).status_code == 401
    assert client.post("/leases", json=LEASE, headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_a_token_that_is_set_wins_and_nothing_is_written(standalone, monkeypatch):
    monkeypatch.setenv(NAME, "from-the-env-file")
    assert ensure_caller_token(config()) is None
    assert os.environ[NAME] == "from-the-env-file" and not standalone.exists()


def test_without_the_opt_in_nothing_is_generated_and_the_routes_stay_closed(standalone, monkeypatch):
    monkeypatch.delenv(declared.GENERATE_CALLER_TOKEN.name, raising=False)
    client = TestClient(create_app(config(), poll=False))
    assert not standalone.exists()
    assert client.get("/health").json()["caller_token"] is False
    assert client.post("/leases", json=LEASE).status_code == 403


def test_without_a_state_directory_nothing_is_generated(standalone, monkeypatch):
    monkeypatch.delenv("VRAMSTOKER_STATE_DIR")
    assert ensure_caller_token(config()) is None
    assert os.environ[NAME] == ""


@pytest.mark.parametrize(
    ("mode", "content"),
    [(0o644, "readable-by-others"), (0o600, ""), (0o600, "two words")],
)
def test_a_token_file_it_cannot_trust_is_refused(standalone, mode, content):
    standalone.write_text(content)
    standalone.chmod(mode)
    assert ensure_caller_token(config()) is None
    assert os.environ[NAME] == ""
    assert standalone.read_text() == content  # refused, not replaced


def test_a_symlinked_token_file_is_refused(standalone, tmp_path):
    target = tmp_path / "elsewhere"
    target.write_text("planted")
    target.chmod(0o600)
    standalone.symlink_to(target)
    assert ensure_caller_token(config()) is None
    assert os.environ[NAME] == ""


def test_the_cli_prints_the_generated_token_and_says_when_there_is_none(standalone, monkeypatch, tmp_path):
    cfg = tmp_path / "vramstoker.yaml"
    cfg.write_text("nodes:\n  gpu0:\n    agent_url: http://127.0.0.1:9110\n")
    runner = CliRunner()
    missing = runner.invoke(cli, ["token", "--config", str(cfg)])
    assert missing.exit_code == 1 and "VRAMSTOKER_GENERATE_CALLER_TOKEN=1" in missing.output

    ensure_caller_token(config())
    shown = runner.invoke(cli, ["token", "--config", str(cfg)])
    assert shown.exit_code == 0 and shown.stdout.strip() == standalone.read_text().strip()


def test_a_token_file_that_is_not_text_is_refused_not_a_crash(standalone):
    standalone.write_bytes(b"\xff\xfe\x00token")
    standalone.chmod(0o600)
    assert ensure_caller_token(config()) is None
    assert os.environ[NAME] == ""


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_fifo_where_the_token_file_goes_is_refused_without_blocking(tmp_path):
    path = tmp_path / "caller-token"
    os.mkfifo(path, 0o600)
    # A subprocess: a blocking open would hang the test run, not fail it.
    code = (
        "import pathlib, sys\n"
        "from vramstoker.broker.caller_token import TokenFileRefused, read_token\n"
        "try:\n"
        "    read_token(pathlib.Path(sys.argv[1]))\n"
        "except TokenFileRefused as exc:\n"
        "    print(exc)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code, str(path)], capture_output=True, text=True, timeout=30, check=True
    )
    assert "is not a regular file" in out.stdout


def test_token_checks_strip_whitespace_consistently(monkeypatch, tmp_path):
    monkeypatch.setenv("VRAMSTOKER_STATE_DIR", str(tmp_path))
    monkeypatch.delenv(declared.GENERATE_CALLER_TOKEN.name, raising=False)
    monkeypatch.setenv(NAME, "caller-tok\n")
    monkeypatch.setenv("VRAMSTOKER_OPERATOR_TOKEN", " op-tok \n")
    monkeypatch.setenv("VRAMSTOKER_AGENT_TOKEN", "agent-tok\n")

    client = TestClient(create_app(config(), poll=False))
    health = client.get("/health").json()
    assert health["caller_token"] is True
    assert health["operator_token"] is True
    assert client.get("/auth/caller", headers={"Authorization": "Bearer caller-tok"}).status_code == 204
    assert client.get("/operator", headers={"Authorization": "Bearer op-tok"}).status_code == 200
    assert (
        client.post(
            "/nodes",
            json={"name": "n1", "agent_url": "http://192.0.2.50:9110"},
            headers={"Authorization": "Bearer agent-tok"},
        ).status_code
        == 200
    )

    monkeypatch.setenv(NAME, "   \n")
    monkeypatch.setenv("VRAMSTOKER_OPERATOR_TOKEN", "\t ")
    monkeypatch.setenv("VRAMSTOKER_AGENT_TOKEN", " \n")
    health_blank = client.get("/health").json()
    assert health_blank["caller_token"] is False
    assert health_blank["operator_token"] is False
    assert client.get("/auth/caller", headers={"Authorization": "Bearer "}).status_code == 403
    assert client.get("/operator", headers={"Authorization": "Bearer "}).status_code == 403
    assert (
        client.post(
            "/nodes",
            json={"name": "n2", "agent_url": "http://192.0.2.51:9110"},
            headers={"Authorization": "Bearer "},
        ).status_code
        == 403
    )


async def test_agent_token_reads_strip_whitespace_consistently(monkeypatch):
    import httpx

    from vramstoker import agent_read
    from vramstoker.agent.app import AgentSettings
    from vramstoker.broker.actions import ActionError, container_action
    from vramstoker.broker.config import ServiceConfig
    from vramstoker.broker.state import Broker

    seen_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers["Authorization"])
        return httpx.Response(200, json={"container": "svc", "action": "restart", "ok": True})

    svc = ServiceConfig(id="svc", node="gpu0", adapter="argus-http", base_url="http://127.0.0.1:8000", container="svc")
    broker = Broker(config(), client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    monkeypatch.delenv(declared.AGENT_READ_TOKEN.name, raising=False)
    monkeypatch.setenv("VRAMSTOKER_AGENT_TOKEN", "agent-tok\n")
    assert broker._read_headers("gpu0") == {"Authorization": f"Bearer {agent_read.read_token('agent-tok')}"}
    assert AgentSettings.from_env().token == "agent-tok"
    await container_action(broker, svc, "restart")
    assert seen_auth == ["Bearer agent-tok"]

    monkeypatch.setenv("VRAMSTOKER_AGENT_TOKEN", " \n")
    assert broker._read_headers("gpu0") == {}
    assert AgentSettings.from_env().token is None
    with pytest.raises(ActionError) as exc:
        await container_action(broker, svc, "restart")
    assert exc.value.status == 503


def test_oversized_token_file_is_refused(standalone):
    from vramstoker.broker.caller_token import TokenFileRefused, read_token

    standalone.write_bytes(b"a" * 4097)
    standalone.chmod(0o600)
    with pytest.raises(TokenFileRefused, match="too large"):
        read_token(standalone)


def test_create_leaves_no_partial_file_on_write_failure(tmp_path, monkeypatch):
    from vramstoker.broker import caller_token

    target = tmp_path / "caller-token"
    real_fdopen = os.fdopen

    class FailingWriter:
        def __init__(self, fh):
            self._fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self._fh.close()

        def write(self, _data):
            raise OSError("disk full")

    monkeypatch.setattr(caller_token.os, "fdopen", lambda fd, mode: FailingWriter(real_fdopen(fd, mode)))
    with pytest.raises(OSError, match="disk full"):
        caller_token._create(target)
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []
