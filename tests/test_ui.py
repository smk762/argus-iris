from __future__ import annotations

import json
import re
import shutil
import subprocess
from importlib import resources

import pytest
from fastapi.testclient import TestClient

from vramstoker.broker.config import BrokerConfig
from vramstoker.broker.state import Broker
from vramstoker.server.app import create_app

CONFIG = {"nodes": {"rtx3090": {"agent_url": "http://rtx3090:9110"}}}


def test_dashboard_is_served() -> None:
    with TestClient(create_app(broker=Broker(BrokerConfig.model_validate(CONFIG)), poll=False)) as client:
        r = client.get("/", follow_redirects=False)
        # Relative, so it stays under a proxy's path prefix (#156); from / it is still /ui/.
        assert r.status_code == 307 and r.headers["location"] == "ui/"
        assert client.get("/").url.path == "/ui/"
        page = client.get("/ui/")
        assert page.status_code == 200 and "text/html" in page.headers["content-type"]
        # Everything the page references is packaged.
        for asset in (
            "app.js",
            "app.css",
            "manage.js",
            "manage.css",
            "pair.js",
            "bench.js",
            "vendor/dh/dh-tokens.css",
            "vendor/dh/dh-theme.js",
            "brand/icon.svg",
            "brand/favicon.ico",
            "brand/apple-icon.png",
            "brand/mark-light.svg",
            "brand/mark-dark.svg",
        ):
            assert f'"{asset}"' in page.text
            assert client.get(f"/ui/{asset}").status_code == 200, asset
        # The API routes are not shadowed by the mount.
        assert client.get("/health").json()["mode"] == "observe-only"


def _js_function(src: str, start: str) -> str:
    """The statement in app.js that begins with *start*, up to its closing line."""
    i = src.index(start)
    end = src.index("\n}\n", i) + 3 if start.startswith("function") else src.index("\n", i) + 1
    return src[i:end]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run app.js's colour code")
def test_no_named_service_shares_the_other_colour() -> None:
    src = (resources.files("vramstoker") / "ui" / "app.js").read_text()
    script = "\n".join(
        [
            _js_function(src, "const SLOTS"),
            "const colours = new Map();",
            _js_function(src, "function slotFor"),
            _js_function(src, "const colourVar"),
            "const out = [];",
            "for (let i = 1; i <= 10; i++) { const s = slotFor('n', 's' + i); out.push([s, colourVar(s)]); }",
            "out.push([0, colourVar(0)]);",
            "console.log(JSON.stringify(out));",
        ]
    )
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    other = out.pop()[1]
    named = [colour for slot, colour in out if slot]
    assert len(named) >= 7 and len(set(named)) == len(named)  # every named service has a colour of its own
    assert other not in named  # and none looks like the folded "other" services


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run app.js's event stream code")
def test_a_closed_event_stream_is_reopened_with_backoff() -> None:
    src = (resources.files("vramstoker") / "ui" / "app.js").read_text()
    script = "\n".join(
        [
            "const api = (p) => p;",
            "const streams = [], timers = [], labels = [];",
            "class EventSource {",
            "  static CLOSED = 2;",
            "  constructor(url) { this.url = url; this.readyState = 0; this.on = {}; this.closed = false; streams.push(this); }",
            "  addEventListener(n, fn) { (this.on[n] ??= []).push(fn); }",
            "  fire(n) { for (const fn of this.on[n] ?? []) fn({ data: '{}' }); }",
            "  close() { this.closed = true; this.readyState = 2; }",
            "}",
            "const setTimeout = (fn, ms) => timers.push([fn, ms]);",
            _js_function(src, "function connectEvents"),
            "const setLive = (state, text) => labels.push(state + ' ' + text);",
            "const seen = [];",
            "connectEvents(setLive, { node: () => seen.push(streams.length) });",
            "streams[0].fire('error');",  # the browser is retrying by itself
            "const out = { retrying: [streams.length, timers.length] };",
            "const drop = (es) => { es.readyState = 2; es.fire('error'); timers.shift()[0](); };",
            "drop(streams[0]); drop(streams[1]);",  # given up twice: reopened each time, waiting longer
            "streams[2].fire('open'); drop(streams[2]);",  # an open resets the backoff
            "streams[3].fire('node');",
            "Object.assign(out, { streams: streams.length, closed: streams.map((s) => s.closed),",
            "  urls: [...new Set(streams.map((s) => s.url))], labels, seen });",
            "console.log(JSON.stringify(out));",
        ]
    )
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out == {
        "retrying": [1, 0],
        "streams": 4,
        "closed": [True, True, True, False],
        "urls": ["events"],
        "labels": [
            "warn reconnecting",
            "bad disconnected: retrying in 1s",
            "bad disconnected: retrying in 2s",
            "bad disconnected: retrying in 1s",
        ],
        "seen": [4],  # the reopened stream has the page's handlers
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run app.js's registry reads")
def test_a_stale_registry_read_neither_drops_a_new_node_nor_overwrites_newer_data() -> None:
    src = (resources.files("vramstoker") / "ui" / "app.js").read_text()
    body = src[src.index("let registryTimer") : src.index("function scheduleRegistry")]
    handler = src[src.index("    node: (e) => {") : src.index("  });\n}\nboot();")]
    script = "\n".join(
        [
            "const api = (p) => p, pending = [], $ = () => null, fill = () => {}, noRows = () => {};",
            "let services = null, registry = null, directory = null;",
            "const nodes = new Map(), order = [], document = { getElementById: () => null };",
            "const renderRegistry = () => {}, renderSuite = renderRegistry, renderAgents = renderRegistry;",
            "const renderNode = renderRegistry, renderSummary = renderRegistry, scheduleRegistry = () => {};",
            "const fetch = (p) => new Promise((ok) => pending.push((names) => ok({ ok: true,",
            "  json: async () => (p === 'registry' ? { nodes: names.map((name) => ({ name })) } : names) })));",
            "const readRegistry = async () => (await fetch('registry')).json();",
            body,
            "const handlers = {",
            handler,
            "};",
            "const event = (name) => handlers.node({ data: JSON.stringify({ name, services: [] }) });",
            "const answer = (fs, names) => fs.forEach((f) => f(names));",
            "(async () => {",
            "  event('a'); event('gone');",
            "  const first = loadRegistry(); event('new');",  # announced after the read began
            "  answer(pending.splice(0), ['a']); await first;",
            "  const out = { first: [...nodes.keys()], order: [...order] };",
            "  const older = loadRegistry(), o = pending.splice(0);",
            "  const newer = loadRegistry(), n = pending.splice(0);",
            "  answer(n, ['a', 'new']); await newer; answer(o, ['a']); await older;",
            "  out.last = registry.nodes.map((x) => x.name); out.services = services; out.nodes = [...nodes.keys()];",
            "  console.log(JSON.stringify(out));",
            "})();",
        ]
    )
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out["first"] == ["a", "new"] and out["order"] == ["a", "new"]  # "gone" is still pruned
    assert out["last"] == out["services"] == out["nodes"] == ["a", "new"]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run app.js's registry reads")
def test_forgetting_the_last_node_clears_the_summary() -> None:
    # The summary was refreshed only through renderNode, so with no node left the forgotten one's card stayed.
    src = (resources.files("vramstoker") / "ui" / "app.js").read_text()
    body = src[src.index("let registryTimer") : src.index("function scheduleRegistry")]
    script = "\n".join(
        [
            "const api = (p) => p, $ = () => null, fill = () => {}, noRows = () => {};",
            "let services = null, registry = null, directory = null, summaries = [];",
            "const nodes = new Map([['gone', {}]]), order = ['gone'], document = { getElementById: () => null };",
            "const renderRegistry = () => {}, renderSuite = renderRegistry, renderAgents = renderRegistry;",
            "const renderNode = () => summaries.push([...nodes.keys()]);",
            "const renderSummary = () => summaries.push([...nodes.keys()]);",
            "let emptyShown = 0; const showNoNodes = () => emptyShown++;",
            "const fetch = async (p) => ({ ok: true, json: async () => (p === 'registry' ? { nodes: [] } : []) });",
            "const readRegistry = async () => (await fetch('registry')).json();",
            body,
            "loadRegistry().then(() => console.log(JSON.stringify({ nodes: [...nodes.keys()], summaries, emptyShown })));",
        ]
    )
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out["nodes"] == [] and out["summaries"] == [[]]
    assert out["emptyShown"] == 1  # with no node left, the GPUs view says how to add one (#116)


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run app.js's snippets")
@pytest.mark.parametrize(
    ("page", "broker"),
    [
        ("http://192.0.2.10:8120/ui/?x=1#connect", "http://192.0.2.10:8120"),
        ("https://lan.example/vramstoker/ui/", "https://lan.example/vramstoker"),
    ],
)
def test_connect_snippets_keep_the_brokers_path_prefix(page: str, broker: str) -> None:
    src = (resources.files("vramstoker") / "ui" / "app.js").read_text()
    script = "\n".join(
        [
            f"const location = {{ href: {json.dumps(page)} }};",
            _js_function(src, "const api ="),
            "const els = {}, $ = (s) => (els[s] ??= {}), order = ['gpu7'];",
            _js_function(src, "function renderSnippets"),
            "renderSnippets();",
            "console.log(JSON.stringify(Object.values(els).map((e) => e.textContent)));",
        ]
    )
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    env, services = json.loads(res.stdout)
    assert "node: gpu7," in services  # the vramstoker.yaml example names this broker's first node
    assert f"ARGUS_GPU_BROKER_URL={broker}" in env.splitlines()


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run app.js's forget")
def test_forgetting_a_node_sends_the_operator_token_and_a_tenant_the_callers() -> None:
    """ADR-0020: the token dialog and the request both use the operator kind for a node, the caller's otherwise."""
    src = (resources.files("vramstoker") / "ui" / "app.js").read_text()
    script = "\n".join(
        [
            "const api = (p) => p, seen = [], lastResult = new Map(), loadRegistry = () => {};",
            "const hasToken = (k = 'caller') => { seen.push(['has', k]); return false; };",
            "const askToken = async (k = 'caller') => { seen.push(['ask', k]); return 't'; };",
            "const authedFetch = async (p, init, { kind = 'caller' } = {}) => { seen.push([init.method, p, kind]);",
            "  return { ok: true, json: async () => ({}) }; };",
            "const confirmForget = async () => true;",
            "const el = () => ({ cloneNode: () => ({}) });",
            "const btn = { setAttribute() {}, removeAttribute() {} }, cell = { querySelector: () => null, append() {} };",
            src[src.index("async function runAction") : src.index("const confirmDlg")],
            src[src.index("async function forget") : src.index("// ---------- token")],
            "(async () => {",
            src[src.index("forget(`nodes/") : src.index(");", src.index("forget(`nodes/"))].replace(
                "forget(`nodes/", "const n = { name: 'gpu1' }; await forget(`nodes/"
            )
            + ";",
            "await forget('tenants/t', 'tenant:t', btn, cell, '', '');",
            "console.log(JSON.stringify(seen)); })();",
        ]
    )
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out == [
        ["has", "operator"],
        ["ask", "operator"],
        ["DELETE", "nodes/gpu1", "operator"],
        ["has", "caller"],
        ["ask", "caller"],
        ["DELETE", "tenants/t", "caller"],
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run app.js's approveNode")
@pytest.mark.parametrize("status", [200, 409])
def test_approving_a_node_sends_its_address_with_the_operator_token(status: int) -> None:
    """ADR-0021: the body names the address on the row, and the registry is read again whatever the answer."""
    src = (resources.files("vramstoker") / "ui" / "app.js").read_text()
    script = "\n".join(
        [
            "const api = (p) => p, seen = [], lastResult = new Map();",
            "const loadRegistry = () => seen.push(['reload']);",
            "const hasToken = (k = 'caller') => { seen.push(['has', k]); return true; };",
            "const askToken = async () => 't';",
            "const authedFetch = async (p, init, { kind = 'caller' } = {}) => {",
            "  seen.push([init.method, p, kind, init.headers?.['Content-Type'], JSON.parse(init.body)]);",
            f"  return {{ ok: {str(status == 200).lower()}, status: {status}, json: async () => ({{}}) }}; }};",
            "const el = () => ({ cloneNode: () => ({}) });",
            "const btn = { setAttribute() {}, removeAttribute() {} }, cell = { querySelector: () => null, append() {} };",
            src[src.index("async function runAction") : src.index("const confirmDlg")],
            src[src.index("async function approveNode") : src.index("// ---------- token")],
            "(async () => { await approveNode({ name: 'gpu1', agent_url: 'http://192.0.2.12:9110' }, btn, cell);",
            "console.log(JSON.stringify(seen)); })();",
        ]
    )
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out == [
        ["has", "operator"],
        [
            "POST",
            "operator/nodes/gpu1/approve",
            "operator",
            "application/json",
            {"agent_url": "http://192.0.2.12:9110"},
        ],
        ["reload"],
    ]
    assert 'ok.addEventListener("click", () => approveNode(n, ok, cell))' in src  # the row's button calls it


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run manage.js's address code")
@pytest.mark.parametrize(
    ("adapter", "pasted", "base_url", "health_path"),
    [
        ("ollama", "http://lab:11434/ollama", "http://lab:11434/ollama", "/ollama"),
        ("comfyui", "https://lab/proxy/comfy/", "https://lab/proxy/comfy", "/proxy/comfy/"),
        (
            "ollama",
            "http://lab:11434/api/tags",
            "http://lab:11434",
            "/api/tags",
        ),  # the probe path itself is not a prefix
        ("argus-http", "http://lab:8100/v1/health", "http://lab:8100", "/v1/health"),
        ("ollama", "http://lab:11434", "http://lab:11434", ""),
    ],
)
def test_a_pasted_urls_path_is_kept(adapter: str, pasted: str, base_url: str, health_path: str) -> None:
    """A fixed-probe adapter has no path field, so a pasted path is the service's prefix behind a reverse proxy."""
    src = (resources.files("vramstoker") / "ui" / "manage.js").read_text()

    def part(start: str, end: str) -> str:
        i = src.index(start)
        return src[i : src.index(end, i)]

    pathed = adapter == "argus-http"
    script = "\n".join(
        [
            "const field = (value = '') => ({ value, listeners: [], disabled: false,",
            "  addEventListener(_, fn) { this.listeners.push(fn); }, dispatchEvent() {} });",
            f"const elements = {{ host: field({json.dumps(pasted)}), scheme: field('http'), port: field(),",
            f"  health_path: field(), adapter: field({json.dumps(adapter)}) }};",
            "const svcForm = { elements, dataset: {} };",
            part("const PROBE_PATH", "\n") + ";",
            part("function hostPart", "// A URL pasted into the host field"),
            part("function acceptPastedUrl", "// ---------- validation feedback"),
            part("const svcPathed", "function svcProbeUrl"),
            "acceptPastedUrl(svcForm, 'health_path');",
            f"elements.health_path.disabled = {str(not pathed).lower()};",
            "elements.host.listeners[0]();",
            "console.log(JSON.stringify([svcBaseUrl(), elements.health_path.value]));",
        ]
    )
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out[0] == base_url
    # Disabled for a fixed probe, but acceptPastedUrl still writes the pasted path; every row checks that.
    assert out[1] == health_path


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run pair.js's refresh")
def test_pair_refresh_still_renders_when_nodes_is_an_error() -> None:
    src = (resources.files("vramstoker") / "ui" / "pair.js").read_text()
    script = "\n".join(
        [
            "const api = (path) => path;",
            "globalThis.fetch = async (path) => path === 'health'",
            "  ? { ok: true, json: async () => ({ version: '1.2.3' }) }",
            "  : { ok: false, json: async () => ({ detail: 'nope' }) };",
            "const nameField = { value: '', validity: { valid: true } };",
            "const state = { version: '', token: null };",
            "const typed = new Set();",
            "function suggest(field, value) { if (!typed.has(field)) field.value = value; }",
            "function freeName(taken) { for (let i = 0; ; i++) if (!taken.includes('gpu' + i)) return 'gpu' + i; }",
            "let rendered = 0; function render() { rendered++; }",
            "function broker() {}",
            src[src.index("async function refresh") : src.index("\n}\n", src.index("async function refresh")) + 3],
            "(async () => { await refresh(); console.log(JSON.stringify({ version: state.version, rendered })); })();",
        ]
    )
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out == {"version": "1.2.3", "rendered": 1}


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run manage.js's pasted URL")
def test_pasting_an_ollama_url_keeps_the_base_path() -> None:
    src = (resources.files("vramstoker") / "ui" / "manage.js").read_text()
    script = "\n".join(
        [
            "globalThis.Event = class { constructor(type) { this.type = type; } };",
            "const DEFAULT_PORT = { http: '80', https: '443' };",
            "const PROBE_PATH = { ollama: '/api/tags', comfyui: '/system_stats' };",
            "const svcForm = {",
            "  elements: {",
            "    adapter: { value: 'ollama' },",
            "    host: { value: '', addEventListener(_ev, fn) { this.change = fn; }, dispatchEvent() {} },",
            "    scheme: { value: 'http' }, port: { value: '' }, health_path: { value: '/health' },",
            "  },",
            "  dataset: { base: '' },",
            "};",
            "const svcPathed = () => !PROBE_PATH[svcForm.elements.adapter.value];",
            _js_function(src, "function splitUrl"),
            _js_function(src, "const basePath"),
            _js_function(src, "function acceptPastedUrl"),
            "acceptPastedUrl(svcForm, 'health_path');",
            "svcForm.elements.host.value = 'http://host/ollama';",
            "svcForm.elements.host.change();",
            "console.log(JSON.stringify({ base: svcForm.dataset.base, health: svcForm.elements.health_path.value }));",
        ]
    )
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out == {"base": "/ollama", "health": "/ollama"}


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run manage.js's base URL")
@pytest.mark.parametrize(
    ("adapter", "base", "want"),
    [("vllm", "/v1", ""), ("ollama", "/proxy/v1", "/proxy"), ("sglang", "/v1/models", ""), ("comfyui", "/v1", "/v1")],
)
def test_a_pasted_openai_base_url_loses_its_v1(adapter: str, base: str, want: str) -> None:
    src = (resources.files("vramstoker") / "ui" / "manage.js").read_text()
    probes = "{ ollama: '/api/tags', comfyui: '/system_stats', vllm: '/v1/models', sglang: '/v1/models' }"
    fields = f"{{ adapter: {{ value: '{adapter}' }}, scheme: {{}}, host: {{}}, port: {{}} }}"
    script = "\n".join(
        [
            f"const PROBE_PATH = {probes};",
            f"const svcForm = {{ elements: {fields}, dataset: {{ base: '{base}', pathPasted: '1' }} }};",
            "const svcPathed = () => false; const joinUrl = (_s, _h, _p, path) => path;",
            _js_function(src, "function svcBaseUrl"),
            "console.log(JSON.stringify(svcBaseUrl()));",
        ]
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == want


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run pair.js's command")
def test_the_pair_command_publishes_the_agent_on_one_address_only() -> None:
    src = (resources.files("vramstoker") / "ui" / "pair.js").read_text()
    script = "\n".join(
        [
            _js_function(src, "function pairCommand"),
            "console.log(JSON.stringify([pairCommand({ address: '192.168.1.20', version: '' }),",
            "  pairCommand({ address: '', version: '' })]));",
        ]
    )
    filled, blank = json.loads(
        subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
    )
    assert "-p 192.168.1.20:9110:9110 " in filled
    assert "-e VRAMSTOKER_AGENT_URL=http://192.168.1.20:9110 " in filled
    assert "-p GPU-MACHINE-ADDRESS:9110:9110 " in blank and "-p 9110:9110" not in blank


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run app.js's registry read")
@pytest.mark.parametrize(("held", "sent"), [({"caller": "c"}, ["Bearer c"]), ({}, [None])])
def test_the_registry_is_read_with_whichever_token_the_tab_holds(held: dict, sent: list) -> None:
    src = (resources.files("vramstoker") / "ui" / "app.js").read_text()
    script = "\n".join(
        [
            f"const held = {json.dumps(held)}; const getToken = (k) => held[k] ?? null; const api = (p) => p;",
            "const sent = [];",
            "const fetch = async (p, init) => { if (p === 'registry') sent.push(init?.headers?.Authorization ?? null);",
            "  return { ok: true, status: 200, json: async () => ({}) }; };",
            src[src.index("async function readRegistry") : src.index("\n// The Suite view:")],
            "readRegistry().then(() => console.log(JSON.stringify(sent)));",
        ]
    )
    assert json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout) == sent


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run app.js's warm summary")
def test_a_warm_reply_without_a_wait_still_says_what_happened() -> None:
    src = (resources.files("vramstoker") / "ui" / "app.js").read_text()
    summary = src[src.index("const warmSummary") : src.index("async function runAction")]
    script = summary + "console.log(JSON.stringify([warmSummary({ up: true, warmed: true }), "
    script += "warmSummary({ up: true, warmed: true, waited_s: 2 })]));"
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out == ["warmed", "warmed, up after 2.0s"]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run app.js's event stream code")
def test_leaving_the_page_cancels_the_waiting_reconnect() -> None:
    src = (resources.files("vramstoker") / "ui" / "app.js").read_text()
    pagehide = next(line for line in src.splitlines() if line.startswith('window.addEventListener("pagehide"'))
    script = "\n".join(
        [
            "const api = (p) => p, streams = [], pending = new Map(), on = {};",
            "class EventSource {",
            "  static CLOSED = 2;",
            "  constructor() { this.readyState = 2; this.on = {}; streams.push(this); }",
            "  addEventListener(n, fn) { this.on[n] = fn; }",
            "  close() {}",
            "}",
            "const setTimeout = (fn) => (pending.set(pending.size + 1, fn), pending.size);",
            "const clearTimeout = (id) => pending.delete(id);",
            "const window = { addEventListener: (n, fn) => { on[n] = fn; } };",
            "let stream = null, retry = null;",
            _js_function(src, "function connectEvents"),
            pagehide,
            "connectEvents(() => {}, {});",
            "streams[0].on.error();",
            "on.pagehide();",
            "for (const fn of pending.values()) fn();",
            "console.log(streams.length);",
        ]
    )
    assert subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout.strip() == "1"


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run app.js's colour code")
def test_segment_labels_take_the_theme_colour_that_contrasts_more() -> None:
    src = (resources.files("vramstoker") / "ui" / "app.js").read_text()
    script = "\n".join(
        [
            "const document = { body: 'body' };",
            "const seg = (fill) => ({ fill, dataset: {} });",
            "let theme;",
            "const getComputedStyle = (el) => el === 'body' ? theme : { backgroundColor: el.fill };",
            _js_function(src, "function inkFor"),
            "const out = [['rgb(251, 251, 249)', 'rgb(28, 31, 34)'], ['rgb(18, 20, 22)', 'rgb(230, 232, 234)']]",
            "  .map(([backgroundColor, color]) => {",
            "    theme = { backgroundColor, color };",
            "    const segs = [seg('rgb(33, 79, 141)'), seg('rgb(208, 242, 255)')];",  # a dark fill, a light one
            "    inkFor({ querySelectorAll: () => segs });",
            "    return segs.map((s) => s.dataset.ink);",
            "  });",
            "console.log(JSON.stringify(out));",
        ]
    )
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out == [["bg", "text"], ["text", "bg"]]
    css = (resources.files("vramstoker") / "ui" / "app.css").read_text()
    assert not re.search(r"\.seg[^{]*\{[^}]*#[0-9a-fA-F]{3}", css)
