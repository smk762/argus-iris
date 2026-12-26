"""The pairing command (ADR-0019): its agent token is made only when an operator asks, and one set by hand stays
hidden. The command itself is built by ui/pair.js."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import subprocess
from importlib import resources

import pytest
from fastapi.testclient import TestClient

from vramstoker import declared
from vramstoker.broker.caller_token import AGENT_TOKEN_FILE
from vramstoker.broker.config import BrokerConfig
from vramstoker.server.app import create_app

OP = {"Authorization": "Bearer op-tok"}
CONFIG = {"nodes": {}}
UI = resources.files("vramstoker") / "ui"


@pytest.fixture
def standalone(tmp_path, monkeypatch):
    """setenv, not delenv, so a token the broker puts in the environment goes again after the test."""
    monkeypatch.setenv(declared.GENERATE_CALLER_TOKEN.name, "1")
    monkeypatch.setenv("VRAMSTOKER_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_GPU_BROKER_TOKEN", "caller-tok")
    monkeypatch.setenv("VRAMSTOKER_OPERATOR_TOKEN", "op-tok")
    monkeypatch.setenv("VRAMSTOKER_AGENT_TOKEN", "")
    return tmp_path / AGENT_TOKEN_FILE


def client(**config) -> TestClient:
    return TestClient(create_app(BrokerConfig.model_validate(CONFIG | config), poll=False))


def test_a_paired_agent_announces_itself_without_a_restart(standalone):
    c = client()
    node = {"name": "gpu0", "agent_url": "http://192.0.2.9:9110"}
    assert c.post("/nodes", json=node).status_code == 403  # no agent token yet: no announcements

    r = c.post("/operator/pairing", headers=OP)
    token = r.json()["token"]
    assert r.json()["source"] == "generated" and len(token) >= 40 and r.headers["cache-control"] == "no-store"
    assert standalone.read_text().strip() == token and stat.S_IMODE(standalone.stat().st_mode) == 0o600
    assert c.post("/operator/pairing", headers=OP).json()["token"] == token  # asking again makes no second one

    assert c.post("/nodes", json=node, headers={"Authorization": f"Bearer {token}"}).json()["status"] == "added"
    assert [n["name"] for n in c.get("/nodes").json()] == ["gpu0"]


def test_a_restart_reads_the_token_back(standalone):
    token = client().post("/operator/pairing", headers=OP).json()["token"]
    os.environ["VRAMSTOKER_AGENT_TOKEN"] = ""  # a restart: the environment is fresh, the file is not
    again = client()
    assert os.environ["VRAMSTOKER_AGENT_TOKEN"] == token
    assert again.post("/operator/pairing", headers=OP).json() == {"source": "generated", "token": token}


def test_a_start_never_makes_an_agent_token(standalone):
    client()
    assert not standalone.exists() and os.environ["VRAMSTOKER_AGENT_TOKEN"] == ""


def test_pairing_needs_the_operator_token(standalone, monkeypatch):
    c = client()
    assert c.post("/operator/pairing").status_code == 401
    assert c.post("/operator/pairing", headers={"Authorization": "Bearer caller-tok"}).status_code == 401
    monkeypatch.setenv("VRAMSTOKER_OPERATOR_TOKEN", "")
    assert c.post("/operator/pairing", headers=OP).status_code == 403
    assert not standalone.exists()


@pytest.mark.parametrize("generate", ["1", ""])
def test_a_token_set_by_hand_is_never_shown(standalone, monkeypatch, generate):
    monkeypatch.setenv(declared.GENERATE_CALLER_TOKEN.name, generate)
    monkeypatch.setenv("VRAMSTOKER_AGENT_TOKEN", "by-hand")
    r = client().post("/operator/pairing", headers=OP)
    assert r.json() == {"source": "environment", "token": None} and not standalone.exists()


def test_a_token_set_by_hand_wins_over_an_earlier_generated_one(standalone, monkeypatch):
    client().post("/operator/pairing", headers=OP)
    monkeypatch.setenv("VRAMSTOKER_AGENT_TOKEN", "by-hand")
    r = client().post("/operator/pairing", headers=OP)
    assert r.json() == {"source": "environment", "token": None}


def test_a_broker_that_cannot_take_an_agent_says_why(standalone, monkeypatch):
    r = client(register_nodes=False).post("/operator/pairing", headers=OP)
    assert r.status_code == 409 and "register_nodes" in r.json()["detail"]
    standalone.write_text("someone-elses")
    standalone.chmod(0o644)  # others may read it: refused, as for the other generated tokens
    r = client().post("/operator/pairing", headers=OP)
    assert r.status_code == 409 and "others may read it" in r.json()["detail"]
    monkeypatch.setenv(declared.GENERATE_CALLER_TOKEN.name, "")
    r = client().post("/operator/pairing", headers=OP)
    assert r.status_code == 409 and "VRAMSTOKER_AGENT_TOKEN is not set" in r.json()["detail"]


# ---------- ui/pair.js ----------


def js(expr: str):
    src = (UI / "pair.js").read_text()
    pure = (UI / "address.js").read_text().replace("export ", "")
    pure += src[src.index("const SAFE_TOKEN") : src.index("const form =")]
    out = subprocess.run(
        ["node", "-e", f"{pure}\nconsole.log(JSON.stringify({expr}))"], capture_output=True, text=True, check=True
    )
    return json.loads(out.stdout)


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run pair.js")


@needs_node
def test_the_address_is_one_the_gpu_machine_can_use():
    def address(href: str, ingress: bool = False) -> str:
        return js(f"brokerAddress({json.dumps(href)}, {json.dumps(ingress)})")

    assert address("http://192.0.2.10:8120/ui/?x=1#connect") == "http://192.0.2.10:8120"
    assert (
        address("https://lan.example/vramstoker/ui/") == "https://lan.example/vramstoker"
    )  # a proxy's prefix is part of it
    for here in ("http://localhost:8120/ui/", "http://127.0.0.1:8120/ui/", "http://[::1]:8120/ui/"):
        assert address(here) == ""
    # Ingress: never Home Assistant's own URL, which answers only a signed-in browser.
    assert address("https://ha.local:8123/api/hassio_ingress/abc/ui/", True) == "http://ha.local:8120"
    assert js("freeName(['gpu0', 'rtx3090', 'gpu1'])") == "gpu2"


@needs_node
def test_the_command_starts_an_agent_that_announces_itself():
    given = {"name": "gpu1", "broker": "http://192.0.2.10:8120", "token": "tok", "version": "0.4.0"}
    save, run = js(f"pairCommand({json.dumps(given)})").split("\n")
    words = shlex.split(run)
    env = dict(words[i + 1].split("=", 1) for i, w in enumerate(words) if w == "-e")
    assert env["VRAMSTOKER_AGENT_NODE"] == "gpu1"
    # The first line saves the token where the second one's agent reads it; the agent's own line never has it (ADR-0029).
    assert shlex.split(save)[-5:] == [words[-3], "vramstoker", "agent-token", "--", "tok"]
    assert "tok" not in words and "VRAMSTOKER_AGENT_TOKEN" not in env
    folder = env["VRAMSTOKER_AGENT_TOKEN_FILE"].rsplit("/", 1)[0]
    assert f"vramstoker-agent-token:{folder}" in shlex.split(save) and f"vramstoker-agent-token:{folder}:ro" in words
    assert env["VRAMSTOKER_BROKER_URL"] == "http://192.0.2.10:8120"
    assert words[-3:] == ["ghcr.io/smk762/vramstoker:0.4.0", "vramstoker", "agent"]
    blank = js("pairCommand({ name: '', broker: '', token: null, version: '0.4.1.dev3+gabc' })")
    assert "PASTE-THE-AGENT-TOKEN" in blank and "vramstoker:latest" in blank


@needs_node
def test_the_fields_let_no_shell_syntax_or_loopback_through():
    page = (UI / "index.html").read_text()
    patterns = {
        name: re.search(rf'name="{name}"[^>]*?pattern="([^"]+)"', page, re.S).group(1) for name in ("node", "broker")
    }

    def accepts(name: str, value: str) -> bool:  # as the browser compiles a pattern attribute
        return js(f"new RegExp('^(?:' + {json.dumps(patterns[name])} + ')$', 'v').test({json.dumps(value)})")

    for ok in (
        "http://192.0.2.10:8120",
        "https://lan.example/vramstoker",
        "http://[fd00::1]:8120",
        "http://gpu-box.lan:8120/",
    ):
        assert accepts("broker", ok), ok
    for bad in (
        "http://x;id",
        "http://$(id)",
        'http://x"',
        "http://x`id`",
        "http://localhost:8120",
        "http://127.0.0.1",
        "x",
    ):
        assert not accepts("broker", bad), bad
    assert accepts("node", "rtx3090") and not accepts("node", "a b") and not accepts("node", "$(id)")


@needs_node
@pytest.mark.parametrize(
    ("told", "proxied", "value", "shown"),
    [
        ("http://192.0.2.4:8120", True, "http://192.0.2.4:8120", []),
        ("none", True, "", ["#pair-closed"]),
        (None, True, "http://ha.local:8120", ["#pair-ingress"]),
    ],
)
def test_the_brokers_own_address_beats_the_pages_guess(told, proxied, value, shown):
    src = (UI / "pair.js").read_text()
    pure = (UI / "address.js").read_text().replace("export ", "")
    pure += src[src.index("const SAFE_TOKEN") : src.index("const form =")]
    fill = src[src.index("function suggest(") : src.index("form.addEventListener(")]
    script = f"""
      const location = new URL("https://ha.local:8123/api/hassio_ingress/abc/ui/");
      const notes = {{}};
      const $ = (s) => (notes[s] ??= {{ hidden: true }});
      const brokerField = {{ value: "" }}, typed = new Set();
      const state = {{ proxied: {json.dumps(proxied)}, pairingUrl: {json.dumps(told)} }};
      {pure}{fill}
      broker();
      const open = Object.keys(notes).filter((s) => !notes[s].hidden);
      console.log(JSON.stringify([brokerField.value, open]));
    """
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    got, visible = json.loads(out.stdout)
    assert got == value
    assert sorted(visible) == sorted(shown + ([] if told == "none" else ["#pair-run"]))


def test_a_token_written_into_the_brokers_own_file_counts_as_generated_after_a_restart(standalone):
    """ADR-0019: the value in <state_dir>/agent-token decides, whoever wrote it."""
    standalone.write_text("written-by-hand\n")
    standalone.chmod(0o600)
    for _ in range(2):  # and the same after another restart
        os.environ["VRAMSTOKER_AGENT_TOKEN"] = ""
        r = client().post("/operator/pairing", headers=OP)
        assert r.json() == {"source": "generated", "token": "written-by-hand"}


@needs_node
def test_pair_command_rejects_shell_unsafe_token():
    for bad in ("tok;id", "tok$(id)", "tok`id`", "tok\nid", "tok with space", "tok'quote"):
        out = js(
            f"pairCommand({json.dumps({'name': 'gpu1', 'broker': 'http://192.0.2.10:8120', 'token': bad, 'version': '0.4.0'})})"
        )
        lines = out.split("\n")
        assert len(lines) == 2
        save, cmd = lines
        assert "PASTE-THE-AGENT-TOKEN" in save
        assert bad not in out
        assert bad not in cmd
        assert "PASTE-THE-AGENT-TOKEN" not in cmd


@needs_node
def test_refresh_keeps_version_and_pairing_url_when_health_fetch_fails():
    src = (UI / "pair.js").read_text()
    refresh_fn = src[src.index("async function refresh()") : src.index('$("#pair-token")')]
    script = f"""
      const state = {{ version: "0.7.0", pairingUrl: "none" }};
      let brokerCalls = 0, renderCalls = 0;
      const broker = () => {{ brokerCalls++; }};
      const render = () => {{ renderCalls++; }};
      const api = (p) => p;
      const suggest = () => {{}};
      const freeName = () => "gpu0";
      const nameField = {{}};
      globalThis.fetch = async () => ({{ ok: false, json: async () => ({{}}) }});
      {refresh_fn}
      refresh().then(() => console.log(JSON.stringify({{ state, brokerCalls, renderCalls }})));
    """
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    result = json.loads(out.stdout)
    assert result["state"] == {"version": "0.7.0", "pairingUrl": "none"}
    assert result["brokerCalls"] == 0
    assert result["renderCalls"] == 0
