"""The dashboard's rendering, run for real: index.html and app.js under node on the small DOM in tests/dom.mjs (#202).

The broker is a table of route bodies and the events the test emits. No npm package and no browser, so it runs wherever
node is (CI's runners have it) and skips where it is not. It sees the DOM app.js builds, not layout or CSS: for those,
tests/bombadil/ and a browser.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from importlib import resources
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run app.js")

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
HEALTH = {"version": "1.0.0", "caller_token": True, "operator_token": True}


class _Tree(HTMLParser):
    """index.html as ``[tag, attributes, children]``; it closes every element it opens but the void ones."""

    def __init__(self) -> None:
        super().__init__()
        self.open: list[list] = [["#root", [], []]]

    def handle_starttag(self, tag, attrs):
        node = [tag, attrs, []]
        self.open[-1][2].append(node)
        if tag not in VOID:
            self.open.append(node)

    def handle_endtag(self, tag):
        if tag not in VOID:
            assert self.open.pop()[0] == tag

    def handle_data(self, data):
        self.open[-1][2].append(data)


def dashboard(tmp_path: Path, script: str, *, modules: tuple[str, ...] = (), **routes: object) -> object:
    """Boot the dashboard against *routes* and return what *script* (the body of an async function) returns.
    *modules* are the page's other modules to load after app.js (``bench.js``)."""
    ui = resources.files("vramstoker") / "ui"
    for name in ("app.js", "token.js", "address.js", *modules):
        (tmp_path / name).write_text((ui / name).read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    tree = _Tree()
    tree.feed((ui / "index.html").read_text(encoding="utf-8"))
    spec = {
        "page": next(n for n in tree.open[0][2] if isinstance(n, list)),
        "app": (tmp_path / "app.js").as_uri(),
        "modules": [(tmp_path / name).as_uri() for name in modules],
        "routes": {
            "health": HEALTH,
            "nodes": [],
            "services": [],
            "registry": {"tenants": [], "nodes": []},
        }
        | routes,
        "session": {"vramstoker-broker-token": "c", "vramstoker-operator-token": "o"},
        "script": script,
    }
    spec["routes"] = {path: body for path, body in spec["routes"].items() if body is not None}  # None: answers 404
    done = subprocess.run(
        ["node", str(Path(__file__).with_name("dom.mjs"))],
        input=json.dumps(spec),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _node(**extra: object) -> dict:
    state = {"name": "gpu0", "agent_url": "http://gpu0:9110", "reachable": True, "residents": [], "services": []}
    return state | extra


def _service(sid: str, **extra: object) -> dict:
    row = {"id": sid, "node": "gpu0", "adapter": "ollama", "base_url": f"http://gpu0/{sid}", "origin": "config"}
    return row | extra


def test_the_registry_renders_services_tenants_and_nodes(tmp_path: Path) -> None:
    registry = {
        "tenants": [
            {
                "tenant": "argus-echo",
                "repo": "smk762/argus-echo",
                "kinds": ["tts"],
                "placements": [
                    {"resident": "xtts", "service": "xtts", "node": "gpu0"},
                    {"resident": "piper", "reason": "no container"},
                    {
                        "resident": "r",
                        "service": "r",
                        "node": "gpu0",
                        "approval": "0123456789abcdef",
                        "approved": False,
                        "target": {
                            "adapter": "argus-http",
                            "base_url": "http://gpu0:8000",
                            "lease_targets": ["argus-http", "comfyui", "r"],
                        },
                    },
                ],
            }
        ],
        "nodes": [
            {"name": "gpu0", "agent_url": "http://gpu0:9110", "origin": "config"},
            {"name": "spare", "agent_url": "http://spare:9110", "origin": "agent", "approved": False},
        ],
    }
    services = [
        _service("ollama", container="ollama", managed=True),
        _service("xtts", origin="tenant", tenant="argus-echo", lapsed=True),
    ]
    out = dashboard(
        tmp_path,
        """
        const table = (name) => rows(`table.${name} tbody`);
        const out = { services: table("services-all"), tenants: table("tenants"), nodes: table("node-list") };
        out.count = document.getElementById("count-services").textContent;
        document.querySelector("table.tenants tbody .btn.ghost").click();
        await settle();
        document.getElementById("confirm-dialog").close("confirm");
        await settle();
        out.sent = requests.filter(([method]) => method !== "GET");
        return out;
        """,
        services=services,
        registry=registry,
    )
    assert out["count"] == "2"
    ollama, xtts = out["services"]
    assert ollama[0] == "ollama" and ollama[2] == "config" and "container ollama" in ollama[3]
    assert ollama[4] == "not polled yet" and "agent can start it" in ollama[5] and ollama[6].startswith("Warm")
    assert xtts[2] == "registeredargus-echolapsed: kept while its container exists" and xtts[6] == ""
    (tenant,) = out["tenants"]
    assert tenant[1].startswith("xtts → gpu0/xttspiper → no container")
    # Beside Approve: the leases it would take, not only where it is (#238).
    assert "takes leases for argus-http, comfyui, r" in tenant[1] and tenant[4].startswith("Approve")
    config, announced = out["nodes"]
    assert config[1] == "config" and config[4] == ""
    assert "not approved" in announced[2]
    assert announced[4] == "Approvelet its services have their tenants' admin tokensForget"
    assert out["sent"] == [["DELETE", "tenants/argus-echo?purge=true"]]


def test_queued_leases_are_listed_in_the_brokers_order_after_the_granted_ones(tmp_path: Path) -> None:
    """#147: the order and the place are the broker's ``position``; arrival only orders the granted ones."""

    def lease(lease_id: str, at: int, **extra: object) -> dict:
        row = {"lease_id": lease_id, "tenant": lease_id, "node": "gpu0", "kind": "k", "target": "ollama:m"}
        return row | {"priority": "batch", "state": "queued", "created_at": f"2026-01-01T00:00:0{at}Z"} | extra

    events = [
        lease("batch", 1, position=1),
        lease("interactive", 3, position=0),
        lease("running", 2, state="granted", position=None),
    ]
    out = dashboard(
        tmp_path,
        f"""
        await emit("node", {json.dumps(_node())});
        for (const l of {json.dumps(events)}) await emit("lease", l);
        const seen = () => rows("#node-gpu0 table.leases tbody").map((r) => [r[0].split(" ")[0], r[6]]);
        const before = seen();
        await emit("lease", {json.dumps(lease("batch", 1, position=0))});
        await emit("lease", {json.dumps(lease("interactive", 3, position=1))});
        return [before, seen()];
        """,
    )
    assert out == [
        [["running", "granted"], ["interactive", "queued#1 in queue"], ["batch", "queued#2 in queue"]],
        [["running", "granted"], ["batch", "queued#1 in queue"], ["interactive", "queued#2 in queue"]],
    ]


def test_what_a_tooltip_says_is_also_a_line_for_touch_screens(tmp_path: Path) -> None:
    """#148: app.css shows ``.touch-hint`` only where there is no cursor to hover with."""
    resident = {"id": "gpu0/comfyui", "service": "comfyui", "source": "comfyui", "vram_mb": 100, "busy": True}
    node = _node(
        residents=[resident | {"policy": {"next": "evict", "enforce": True, "note": "restart once idle 60s"}}],
        services=[{"id": "comfyui", "adapter": "comfyui", "up": True, "queue_running": 1, "queue_pending": 2}],
    )
    out = dashboard(
        tmp_path,
        f"""
        await emit("node", {json.dumps(node)});
        return [...document.querySelectorAll("#node-gpu0 .touch-hint")].map((e) => e.textContent);
        """,
        services=[_service("comfyui", adapter="comfyui", container="comfyui", warm_path="/system_stats")],
    )
    assert out == [
        "restart once idle 60s",
        "busy: vramstoker never interrupts work",
        "running / pending",
        "starts comfyui if it is down, then calls /system_stats",
    ]
    css = (resources.files("vramstoker") / "ui" / "app.css").read_text(encoding="utf-8")
    assert "@media (hover: none), (pointer: coarse) {\n  .svc-err.touch-hint { display: block;" in css


def test_the_other_tooltips_are_also_lines_for_touch_screens(tmp_path: Path) -> None:
    """#217: the header chips, a granted lease, a resident's tenant note and a crowded-out service."""
    resident = {"id": "gpu0/xtts", "service": "xtts", "source": "argus-http", "vram_mb": 100, "tenant": "argus-echo"}
    service = {"id": "comfyui", "adapter": "comfyui", "up": True, "crowded_out": True, "need_mb": 2048, "room_mb": 1024}
    lease = {"lease_id": "l", "tenant": "t", "node": "gpu0", "kind": "k", "target": "in-process", "priority": "batch"}
    granted = {"state": "granted", "created_at": "2026-01-01T00:00:00Z", "reason": "fits", "caller": "render"}
    out = dashboard(
        tmp_path,
        f"""
        await emit("node", {json.dumps(_node(residents=[resident], services=[service]))});
        await emit("lease", {json.dumps(lease | granted | {"admissible_mb": 2048})});
        const hints = [...document.querySelectorAll("#node-gpu0 .touch-hint")].map((e) => e.textContent);
        const note = (id) => document.getElementById(id);
        return [hints, note("mode-note").textContent, note("report-note").textContent, note("report-note").hidden];
        """,
        health=HEALTH | {"report_only": True, "mode": "admission"},
    )
    hints, mode, report, report_hidden = out
    assert "tenant argus-echo: its own leases count this memory as theirs" in hints
    assert any("vramstoker cannot evict" in h for h in hints)
    assert "fits · 2.0 GB admissible at grant" in hints, "the caller is already printed under the tenant"
    assert mode == "admission enforced: leases queue, spill and evict"
    assert report.startswith("report-only: VRAMSTOKER_REPORT_ONLY is set") and not report_hidden


def test_what_is_loaded_reads_busy_or_idle_and_an_unreachable_agent_is_not_an_empty_gpu(tmp_path: Path) -> None:
    """``model_state`` is gpu, cpu or unloaded (argus-cortex ResidentState): only the last two are worth naming."""
    rows = [
        {
            "id": f"gpu0/{n}",
            "service": n,
            "source": "argus-http",
            "vram_mb": mb,
            "busy": busy,
            "detail": {"model_state": st},
        }
        for n, mb, busy, st in (("a", 4, True, "gpu"), ("b", 3, False, "gpu"), ("c", 2, False, "cpu"))
    ]
    gone = _node(name="gpu1", reachable=False)
    out = dashboard(
        tmp_path,
        f"""
        await emit("node", {json.dumps(_node(residents=rows))});
        await emit("node", {json.dumps(gone)});
        const col = (n) => rows(`#node-${{n}} table.residents tbody`).map((r) => r.at(-2));
        return [col("gpu0"), rows("#node-gpu1 table.residents tbody")[0][0]];
        """,
    )
    assert out == [["busy", "idle", "on CPU"], "Not known while the agent is unreachable."]


def test_what_was_added_on_the_manage_tab_is_not_labelled_config(tmp_path: Path) -> None:
    node = {"name": "gpu0", "agent_url": "http://gpu0:9110", "origin": "operator", "containers": 1}
    out = dashboard(
        tmp_path,
        """
        return [rows("table.services-all tbody")[0][2], rows("table.node-list tbody")[0][1]];
        """,
        services=[_service("grafana", origin="operator")],
        registry={"tenants": [], "nodes": [node]},
    )
    assert out == ["added here", "added here"]


def test_a_refused_announcement_is_shown_on_its_node_and_marks_the_tab(tmp_path: Path) -> None:
    """#221: ``refused`` on a ``/registry`` node."""
    refused = {"agent_url": "http://other:9110", "at": "2026-01-01T00:00:00Z", "count": 3}
    node = {"name": "spare", "agent_url": "http://spare:9110", "origin": "agent", "approved": True, "containers": 1}
    script = """
        const count = document.getElementById("count-services");
        return [rows("table.node-list tbody")[0][2], count.hasAttribute("data-alert")];
        """
    agent, alert = dashboard(tmp_path, script, registry={"tenants": [], "nodes": [node | {"refused": refused}]})
    assert "refused an announcement from http://other:9110 " in agent and "(3 refused in all)" in agent
    assert alert
    agent, alert = dashboard(tmp_path, script, registry={"tenants": [], "nodes": [node | {"refused": None}]})
    assert agent == "http://spare:9110" and not alert


def test_a_card_leaves_out_empty_values_and_says_a_buttons_hint_once_per_table(tmp_path: Path) -> None:
    """#222: a repeated hint keeps its words for a screen reader (``said`` is only out of sight)."""
    residents = [
        {"id": f"gpu0/{n}", "service": n, "source": "comfyui", "vram_mb": mb, "busy": False}
        for n, mb in (("a", 2), ("b", 1))
    ]
    out = dashboard(
        tmp_path,
        f"""
        await emit("node", {json.dumps(_node(residents=residents))});
        const table = document.querySelector("#node-gpu0 table.residents");
        const empty = [...table.querySelectorAll("td[data-empty]")].map((td) => td.dataset.label);
        const hints = [...table.querySelectorAll(".touch-hint")].map((e) => e.className);
        return [empty, hints];
        """,
    )
    assert out == [["Model", "Idle"] * 2, ["svc-err touch-hint", "svc-err touch-hint said"]]
    css = (resources.files("vramstoker") / "ui" / "app.css").read_text(encoding="utf-8")
    assert ".svc-err.touch-hint.said { position: absolute;" in css and "td[data-empty] { display: none; }" in css


def test_concurrent_asks_of_the_same_kind_share_the_saved_token(tmp_path: Path) -> None:
    token_url = json.dumps((tmp_path / "token.js").as_uri())
    out = dashboard(
        tmp_path,
        f"""
        const {{ askToken, clearToken }} = await import({token_url});
        clearToken("caller");
        const first = askToken("caller");
        const second = askToken("caller");
        const input = document.getElementById("token-input");
        const form = document.getElementById("token-form");
        const dlg = document.getElementById("token-dialog");
        input.value = "saved-tok";
        form.dispatch("submit", {{ submitter: {{ value: "save" }} }});
        dlg.returnValue = "save";
        dlg.dispatch("close");
        return await Promise.all([first, second]);
        """,
    )
    assert out == ["saved-tok", "saved-tok"]


def test_saving_an_emptied_token_field_clears_the_stored_token(tmp_path: Path) -> None:
    token_url = json.dumps((tmp_path / "token.js").as_uri())
    out = dashboard(
        tmp_path,
        f"""
        const {{ askToken, getToken }} = await import({token_url});
        const before = getToken("caller");
        const p = askToken("caller");
        const input = document.getElementById("token-input");
        const form = document.getElementById("token-form");
        const dlg = document.getElementById("token-dialog");
        input.value = "   ";
        form.dispatch("submit", {{ submitter: {{ value: "save" }} }});
        dlg.returnValue = "save";
        dlg.dispatch("close");
        const resolved = await p;
        return [before, resolved, getToken("caller")];
        """,
    )
    assert out == ["c", None, None]


def test_a_templates_content_is_a_fragment(tmp_path: Path) -> None:
    out = dashboard(
        tmp_path,
        """
        const row = (text) => {
          const tr = document.createElement("tr");
          const td = document.createElement("td");
          td.textContent = text;
          tr.append(td);
          return tr;
        };
        const tpl = document.createElement("template");
        tpl.content.append(row("a"), row("b"));
        const table = document.createElement("table");
        const tbody = document.createElement("tbody");
        table.id = "from-template";
        table.append(tbody);
        document.body.append(table);
        const shown = () => rows("#from-template tbody").flat();
        const out = {};

        tbody.append(tpl.content.cloneNode(true));
        out.append = shown();
        tbody.replaceChildren(row("z"));
        tbody.prepend(tpl.content.cloneNode(true));
        out.prepend = shown();
        tbody.replaceChildren(row("y"), row("z"));
        tbody.insertBefore(tpl.content.cloneNode(true), tbody.rows[1]);
        out.insertBefore = shown();

        const deep = tpl.cloneNode(true);
        tbody.replaceChildren(deep.content);
        out.clonedTemplate = shown();
        out.parent = tbody.rows[0]?.parentNode === tbody;
        out.left = [deep.content.children.length, tpl.content.children.length];
        out.shallow = [tpl.cloneNode().content.children.length, tpl.content.cloneNode().children.length];
        return out;
        """,
    )
    assert out == {
        "append": ["a", "b"],
        "prepend": ["a", "b", "z"],
        "insertBefore": ["y", "a", "b", "z"],
        "clonedTemplate": ["a", "b"],
        "parent": True,
        "left": [0, 2],  # inserting a fragment empties it, and the template it was cloned from keeps its rows
        "shallow": [0, 0],
    }


def test_inner_html_parses_elements_and_template_content_and_serializes_back(tmp_path: Path) -> None:
    out = dashboard(
        tmp_path,
        """
        document.getElementById("token-btn").click();
        const help = document.getElementById("token-help");
        const codes = [...help.querySelectorAll("code")].map((c) => c.textContent);

        const tbody = document.createElement("tbody");
        tbody.innerHTML = '<!-- row --><tr data-id="r1"><td title="a &quot;b&quot; > c">x &amp; y</td>' +
          '<td colspan="2"><button type="button" class="btn">Go</button><br>done</td></tr>';
        let clicked = 0;
        tbody.querySelector("button.btn").addEventListener("click", () => { clicked += 1; });
        tbody.querySelector("button.btn").click();
        const cells = tbody.rows.map((tr) => [tr.dataset.id, ...tr.cells.map((td) => [td.colSpan, td.textContent])]);
        const title = tbody.querySelector("td").getAttribute("title");
        const serialized = tbody.innerHTML;

        const tpl = document.createElement("template");
        tpl.innerHTML = '<tr class="from-tpl"><td>templated</td></tr>';
        const tplDirectKids = tpl.children.length;
        const tplHtml = tpl.innerHTML;
        tbody.append(tpl.content.cloneNode(true));
        const rowsAfterTpl = tbody.rows.length;

        const wrap = document.createElement("div");
        wrap.innerHTML = '<template id="nested"><span>in-content</span></template>';
        const nested = wrap.querySelector("template#nested");
        const nestedInfo = [nested.children.length, nested.content.querySelector("span").textContent, wrap.innerHTML];

        tbody.innerHTML = "";
        return {
          codes,
          helpText: help.textContent,
          helpHtml: help.innerHTML,
          clicked,
          cells,
          title,
          serialized,
          tplDirectKids,
          tplHtml,
          rowsAfterTpl,
          nestedInfo,
          cleared: [tbody.childNodes.length, tbody.innerHTML],
        };
        """,
    )
    assert out["codes"] == ["ARGUS_GPU_BROKER_TOKEN", "vramstoker token"]
    assert "<code>" not in out["helpText"]
    assert "ARGUS_GPU_BROKER_TOKEN" in out["helpText"]
    assert "<code>ARGUS_GPU_BROKER_TOKEN</code>" in out["helpHtml"]
    assert out["clicked"] == 1
    assert out["cells"] == [["r1", [1, "x & y"], [2, "Godone"]]]
    assert out["title"] == 'a "b" > c'
    assert out["serialized"] == (
        '<tr data-id="r1"><td title="a &quot;b&quot; > c">x &amp; y</td>'
        '<td colspan="2"><button type="button" class="btn">Go</button><br>done</td></tr>'
    )
    assert out["tplDirectKids"] == 0
    assert out["tplHtml"] == '<tr class="from-tpl"><td>templated</td></tr>'
    assert out["rowsAfterTpl"] == 2
    assert out["nestedInfo"] == [0, "in-content", '<template id="nested"><span>in-content</span></template>']
    assert out["cleared"] == [0, ""]


def test_the_benchmark_tab_starts_a_run_with_the_caller_token_and_shows_the_brokers_report(tmp_path: Path) -> None:
    report = {
        "workload": "text-v1",
        "started_at": "2026-12-25T00:00:00Z",
        "duration_s": 41.2,
        "node": "gpu0",
        "gpu": "RTX 4060",
        "gpu_total_mb": 8192,
        "service": "ollama",
        "runtime_version": "0.9.1",
        "model": "qwen3:8b",
        "parameter_size": "8.2B",
        "quantization": "Q4_K_M",
        "num_ctx": 4096,
        "num_predict": 256,
        "was_loaded": False,
        "load_s": 3.4,
        "runs": [{}, {}, {}],
        "tokens_per_s": 64.02,
        "ttft_s": 0.213,
        "model_vram_mb": 5632,
        "gpu_used_peak_mb": 6800,
        "partial_offload": False,
        "power_w": None,
        "power_samples": 0,
        "tokens_per_wh": None,
        "notes": ["No power reading."],
    }
    view = {
        "targets": [{"service": "ollama", "node": "gpu0", "model": "qwen3:8b", "loaded": True}],
        "current": {"state": "done", "service": "ollama", "model": "qwen3:8b", "report": report},
        "reports": [report],
    }
    script = """
      const text = (id) => document.getElementById(id).textContent;
      const before = { option: text("bench-target"), report: document.getElementById("bench-report").hidden };
      document.getElementById("bench-form").dispatch("submit");
      await settle();
      const tiles = document.getElementById("bench-tiles").children.map((t) => t.children.map((c) => c.textContent));
      return { before, tiles, title: text("bench-report-title"), notes: text("bench-notes"), status: text("bench-status"),
        history: document.getElementById("bench-history").hidden, posts: requests.filter(([m]) => m === "POST") };
    """
    got = dashboard(tmp_path, script, modules=("bench.js",), bench=view)
    assert got["before"] == {"option": "qwen3:8b · ollama on gpu0 (loaded)", "report": False}
    assert got["posts"] == [["POST", "bench"]]
    assert got["title"] == "qwen3:8b · 8.2B · Q4_K_M"
    assert got["tiles"] == [
        ["Speed", "64.0", "tokens per second, median"],
        ["First token", "0.21 s", "median"],
        ["Load", "3.4 s", "from disk into VRAM"],
        ["Model VRAM", "5.5 GB", "card peak 6.6 GB"],
        ["Power", "–", "not reported"],  # never 0 W for a card with no sensor
        ["Efficiency", "–", "tokens per watt-hour"],
    ]
    assert got["notes"] == "No power reading." and got["status"] == "qwen3:8b: done in 41 s"
    assert got["history"] is True  # one report: nothing earlier to list


@pytest.mark.parametrize("form_id", ["token-form", "service-form", "host-form"])
def test_enter_in_a_dialog_saves_instead_of_cancelling(form_id: str) -> None:
    """Enter in a field presses the form's first submit button, whatever it is."""
    page = (resources.files("vramstoker") / "ui" / "index.html").read_text(encoding="utf-8")
    form = page[page.index(f'id="{form_id}"') :]
    form = form[: form.index("</form>")]
    submits = [b for b in re.findall(r"<button[^>]*>", form) if 'type="button"' not in b]
    assert len(submits) == 1 and 'value="save"' in submits[0]


def _evictable(**extra: object) -> dict:
    resident = {"id": "gpu0/ollama/m", "node": "gpu0", "service": "ollama", "source": "ollama", "model": "m"}
    return _node(residents=[resident | {"vram_mb": 4096, "busy": False, "detail": {}}], **extra)


# Holds the evict request open; `answer` ends it.
HELD_EVICT = """
      const plain = globalThis.fetch;
      let answer, posts = 0;
      globalThis.fetch = (url, init = {}) => init.method !== "POST" ? plain(url, init)
        : (posts++, new Promise((done) => { answer = (status, body) => done({ ok: status < 400, status, json: async () => body }); }));
      const evicts = () => document.querySelectorAll("#node-gpu0 [data-act]");
      const look = () => evicts().map((b) => [b.textContent, b.disabled, b.childNodes.length > 0]);
"""


@pytest.mark.parametrize("copy", [0, 1])
def test_an_evict_stays_busy_and_shows_its_result_through_a_re_render(tmp_path: Path, copy: int) -> None:
    """The table's button and the card's: both, whichever was clicked."""
    node = json.dumps(_evictable())
    script = f"""{HELD_EVICT}
      await emit("node", {node});
      const before = look();
      evicts()[{copy}].click();
      await settle();
      const clicked = look();
      await emit("node", {node});
      const redrawn = look();
      for (const b of evicts()) if (!b.disabled) b.click();
      answer(409, {{ detail: "busy: retry later" }});
      await settle();
      const results = () => document.querySelectorAll("#node-gpu0 .result").map((r) => r.textContent);
      const ended = [look(), results()];
      await emit("node", {node});
      return {{ before, clicked, redrawn, ended, later: results(), posts }};
    """
    got = dashboard(tmp_path, script)
    assert len(got["before"]) == 2 and not any(disabled for _, disabled, _ in got["before"])
    assert all(disabled for _, disabled, _ in got["clicked"])
    assert got["redrawn"] == got["clicked"] and got["posts"] == 1
    assert got["ended"] == [got["before"], ["409: busy: retry later"] * 2]  # the card's icon is back too
    assert got["later"] == got["ended"][1]


def test_an_evicts_result_stays_once_the_resident_is_off_the_gpu(tmp_path: Path) -> None:
    freed = _evictable()
    freed["residents"][0] |= {"vram_mb": 0, "detail": {"model_state": "unloaded"}}
    script = f"""{HELD_EVICT}
      await emit("node", {json.dumps(_evictable())});
      evicts()[0].click();
      await settle();
      await emit("node", {json.dumps(freed)});
      answer(200, {{ action: "unload", before_mb: 4096, after_mb: 0, confirmed: true }});
      await settle();
      return [evicts().length, document.querySelectorAll("#node-gpu0 .result").map((r) => r.textContent)];
    """
    assert dashboard(tmp_path, script) == [0, ["unloaded: 4.0 GB freed"] * 2]


def test_a_quiet_nodes_figures_are_read_again_without_an_event(tmp_path: Path) -> None:
    def at(seen: str, util: int, name: str = "gpu0") -> dict:
        gpu = {
            "index": 0,
            "name": "RTX",
            "uuid": "x",
            "total_mb": 8192,
            "free_mb": 8192,
            "used_mb": 0,
            "util_pct": util,
        }
        return _node(last_seen=seen, gpu=gpu) | {"name": name}

    old, new = at("2026-12-25T00:00:00Z", 3), at("2026-12-25T01:00:00Z", 88)
    script = f"""
      const shown = () => [document.querySelector("#node-gpu0 .seen").dataset.since, document.querySelector("#node-gpu0 .tiles").textContent];
      await emit("node", {json.dumps(old)});
      const before = shown();
      await every[10000]();
      const after = shown();
      const pending = every[10000]();  // an event that lands during a read is newer than the read
      emit("node", {json.dumps(old)});
      await pending;
      return {{ before, after, raced: shown(), cards: document.getElementById("node-gpu1") !== null }};
    """
    got = dashboard(tmp_path, script, nodes=[new, at("2026-12-25T01:00:00Z", 1, "gpu1")])
    assert got["before"][0] == "2026-12-25T00:00:00Z" and "3%" in got["before"][1]
    assert got["after"][0] == "2026-12-25T01:00:00Z" and "88%" in got["after"][1]
    assert got["raced"] == got["before"]
    assert got["cards"] is False  # the event stream adds nodes, not this read


@pytest.mark.parametrize("started_here", [True, False])
def test_the_benchmark_tab_keeps_reading_after_a_failed_read(tmp_path: Path, started_here: bool) -> None:
    target = {"service": "ollama", "node": "gpu0", "model": "m", "loaded": True}
    run = {"state": "running", "service": "ollama", "model": "m", "stage": "run 1"}
    idle = {"targets": [target], "current": None, "reports": []}
    script = f"""
      const btn = document.getElementById("bench-run");
      let armed = null, reads = "ok";
      globalThis.setTimeout = (fn) => (armed = fn, 1);
      globalThis.clearTimeout = () => {{ armed = null; }};
      const view = {json.dumps(idle | {"current": run})};
      globalThis.fetch = async (url, init = {{}}) => {{
        if (init.method !== "POST" && reads === "down") throw new Error("network");
        return {{ ok: true, status: 200, json: async () => view }};
      }};
      if ({json.dumps(started_here)}) reads = "down";
      document.getElementById("bench-form").dispatch("submit");
      await settle();
      reads = "down";
      await armed();
      const down = [btn.disabled, armed !== null, document.getElementById("bench-status").textContent];
      reads = "ok";
      view.current = null;
      await armed();
      return {{ down, up: [btn.disabled, btn.textContent, armed !== null, document.getElementById("bench-status").textContent] }};
    """
    got = dashboard(tmp_path, script, modules=("bench.js",), bench=idle)
    assert got["down"] == [True, True, "Could not read the benchmark state: network"]
    assert got["up"] == [False, "Run the benchmark", False, ""]


def test_a_benchmark_that_could_not_start_leaves_its_button_usable(tmp_path: Path) -> None:
    idle = {"targets": [{"service": "ollama", "node": "gpu0", "model": "m", "loaded": True}], "reports": []}
    script = """
      globalThis.fetch = async () => { throw new Error("network"); };
      document.getElementById("bench-form").dispatch("submit");
      await settle();
      return [document.getElementById("bench-run").disabled, document.getElementById("bench-status").textContent];
    """
    assert dashboard(tmp_path, script, modules=("bench.js",), bench=idle) == [False, "Error: network"]


def test_stalled_and_yield_requested_leases_say_so_on_the_gpu_card(tmp_path: Path) -> None:
    stalled = {
        "lease_id": "L1",
        "tenant": "argus-forge",
        "node": "gpu0",
        "kind": "train",
        "target": "gpu",
        "priority": "background",
        "state": "granted",
        "vram_mb": 10000,
        "created_at": "2026-01-01T00:00:00Z",
        "granted_at": "2026-01-01T00:00:00Z",
        "active_at": "2026-01-01T00:00:00Z",
        "stalled_at": "2026-01-01T00:02:00Z",
        "yield_requested": True,
    }
    out = dashboard(
        tmp_path,
        f"""
        await emit("node", {json.dumps(_node())});
        await emit("lease", {json.dumps(stalled)});
        const card = document.querySelector("#node-gpu0 .stoker-item");
        return {{
          status: card.querySelector(".stoker-dot").getAttribute("data-s"),
          detail: card.querySelector(".stoker-item-detail").textContent,
        }};
        """,
    )
    assert out["status"] == "warn"
    assert "stalled" in out["detail"]
    assert "asked to yield" in out["detail"]


def test_a_node_may_have_any_name(tmp_path: Path) -> None:
    """A card's id is node-<name>, so no id of the page's own may start with that."""
    page = (resources.files("vramstoker") / "ui" / "index.html").read_text(encoding="utf-8")
    ids = re.findall(r'\sid="([^"]+)"', page)
    assert not [i for i in ids if i.startswith("node-")]
    for ref in re.findall(r'\s(?:for|data-error|aria-describedby|aria-labelledby|aria-controls)="([^"]+)"', page):
        assert set(ref.split()) <= {*ids, "solo-title"}, ref  # app.js makes that one
    names = ["host", "port", "gpu", "form", "tpl", "error"]
    script = f"""
      for (const name of {json.dumps(names)}) await emit("node", {{ ...{json.dumps(_node())}, name }});
      return {json.dumps(names)}.map((n) => document.getElementById(`node-${{n}}`).querySelector(".node-name").textContent);
    """
    assert dashboard(tmp_path, script) == names


def test_a_page_opened_while_the_broker_restarts_recovers_by_itself(tmp_path: Path) -> None:
    script = """
      const booted = () => document.body.hasAttribute("data-booted");
      const before = [booted(), document.querySelector("#placeholder").textContent];
      await later[5000]();  // still down: asked again
      const retry = later[5000];
      delete later[5000];
      const plain = globalThis.fetch;
      globalThis.fetch = async (url, init) => new URL(url).pathname === "/health"
        ? { ok: true, status: 200, json: async () => ({ version: "9.9.9", caller_token: true, operator_token: true }) }
        : plain(url, init);
      await retry();
      return { before, after: [booted(), document.querySelector("#version").textContent], more: 5000 in later };
    """
    got = dashboard(tmp_path, script, health=None, services=None)
    assert got["before"][0] is False and "trying again" in got["before"][1]
    assert got["after"] == [True, "v9.9.9"] and got["more"] is False


def test_a_lease_on_no_node_is_listed_until_it_ends_or_gets_one(tmp_path: Path) -> None:
    lease = {"lease_id": "a", "tenant": "argus-lens", "node": None, "kind": "vision", "target": "lens"}
    lease |= {"priority": "batch", "state": "queued", "created_at": "2026-12-25T00:00:00Z", "vram_mb": 1024}
    script = f"""
      const lease = {json.dumps(lease)};
      const box = document.querySelector("#unplaced");
      const seen = () => [box.hidden, rows("#unplaced tbody").filter((r) => r.length > 1).length,
        rows("#node-gpu0 table.leases tbody").filter((r) => r.length > 1).length];
      await emit("node", {json.dumps(_node())});
      const out = [seen()];
      await emit("lease", lease); out.push(seen());
      await emit("lease", {{ ...lease, node: "gpu0", state: "granted" }}); out.push(seen());
      await emit("lease", {{ ...lease, state: "granted" }}); out.push(seen());
      await emit("lease", {{ ...lease, state: "released" }}); out.push(seen());
      return out;
    """
    assert dashboard(tmp_path, script) == [[True, 0, 0], [False, 1, 0], [True, 0, 1], [False, 1, 0], [True, 0, 0]]


def test_the_manage_tab_says_when_the_broker_cannot_be_reached(tmp_path: Path) -> None:
    script = """
      const plain = globalThis.fetch;
      document.querySelector("#panel-manage").hidden = false;
      const open = async () => { observers.forEach((fn) => fn()); await settle(); };
      const said = () => [document.querySelector("#manage-body").hidden, document.querySelector("#manage-status").textContent];
      globalThis.fetch = async () => { throw new TypeError("Failed to fetch"); };
      await open();
      const down = said();
      globalThis.fetch = plain;
      await open();
      return { down, up: said() };
    """
    operator = {"nodes": [], "services": [], "config_file": {"nodes": [], "services": []}}
    got = dashboard(tmp_path, script, modules=("manage.js",), operator=operator)
    assert got["down"][0] is False and "the broker did not answer" in got["down"][1]
    assert got["up"] == [False, ""]


def test_a_dialogs_checkbox_is_not_stretched_like_its_text_fields() -> None:
    css = (resources.files("vramstoker") / "ui" / "app.css").read_text(encoding="utf-8")
    assert not re.search(r"(?m)^dialog input\s*[,{]", css)
