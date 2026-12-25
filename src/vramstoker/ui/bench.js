// Benchmark tab ("Test my system", #318): asks the broker to run its fixed text workload on one pulled Ollama model
// and shows the report. The broker does the measuring (POST /bench, then GET /bench until it ends); this page only
// starts it and shows what came back. Starting one needs the caller token, like a warm or an evict.

import { askToken, authedFetch, hasToken } from "./token.js";

const api = (path) => new URL(`../${path}`, location.href);
const $ = (sel) => document.querySelector(sel);
const POLL_MS = 2000;

const gb = (mb) => (mb == null ? "–" : mb >= 1024 ? `${(mb / 1024).toFixed(1)} GB` : `${Math.round(mb)} MB`);
const num = (v, digits = 0, unit = "") => (v == null ? "–" : `${v.toFixed(digits)}${unit}`);
function el(tag, props = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null) continue;
    if (k === "class") n.className = v;
    else if (k === "text") n.textContent = v;
    else n[k] = v;
  }
  n.append(...kids);
  return n;
}
const tile = (label, value, sub) => el("div", { class: "tile" },
  el("div", { class: "label", text: label }), el("div", { class: "value", text: value }), sub ? el("div", { class: "sub", text: sub }) : "");

const form = $("#bench-form");
const target = $("#bench-target");
const runBtn = $("#bench-run");
const panel = $("#panel-bench");
let timer = null;
let failed = null; // why the last start failed, shown until a read after it works
let running = false; // as last read, or just started: a failed read says nothing about the run, so it changes nothing

const keyOf = (t) => JSON.stringify([t.service, t.model]);

function say(text, ok = true) {
  Object.assign($("#bench-status"), { textContent: text, className: `result ${ok ? "ok" : "err"}` });
}

function renderTargets(targets, running) {
  const chosen = target.value;
  target.replaceChildren(...targets.map((t) => el("option", { value: keyOf(t),
    text: `${t.model} · ${t.service} on ${t.node}${t.loaded ? " (loaded)" : ""}` })));
  if (targets.some((t) => keyOf(t) === chosen)) target.value = chosen;
  form.hidden = !targets.length;
  $("#bench-none").hidden = Boolean(targets.length);
  runBtn.disabled = running;
  if (running) runBtn.setAttribute("aria-busy", "true");
  else runBtn.removeAttribute("aria-busy");
  runBtn.textContent = running ? "Running…" : "Run the benchmark";
}

function renderReport(r) {
  $("#bench-report").hidden = !r;
  if (!r) return;
  $("#bench-report-title").textContent = [r.model, r.parameter_size, r.quantization].filter(Boolean).join(" · ");
  $("#bench-report-meta").textContent = [
    `${r.gpu ?? "unknown card"} (${gb(r.gpu_total_mb)}) on ${r.node}`,
    `Ollama ${r.runtime_version ?? "version unknown"}`,
    `context ${r.num_ctx ?? "unknown"}`,
    `${r.runs.length} runs of ${r.num_predict} tokens`,
    `workload ${r.workload}`,
  ].join(" · ");
  $("#bench-tiles").replaceChildren(
    tile("Speed", num(r.tokens_per_s, 1), "tokens per second, median"),
    tile("First token", num(r.ttft_s, 2, " s"), "median"),
    tile("Load", r.was_loaded ? "–" : num(r.load_s, 1, " s"), r.was_loaded ? "it was already loaded" : "from disk into VRAM"),
    tile("Model VRAM", gb(r.model_vram_mb), r.partial_offload ? "part of it is on the CPU" : `card peak ${gb(r.gpu_used_peak_mb)}`),
    tile("Power", num(r.power_w, 0, " W"), r.power_w == null ? "not reported" : `whole card, ${r.power_samples} samples`),
    tile("Efficiency", num(r.tokens_per_wh, 0), "tokens per watt-hour"),
  );
  $("#bench-notes").replaceChildren(...r.notes.map((n) => el("li", { text: n })));
  $("#bench-json").textContent = JSON.stringify(r, null, 2);
}

function renderHistory(reports) {
  $("#bench-history").hidden = reports.length < 2;
  $("#bench-rows").replaceChildren(...reports.map((r) => el("tr", {},
    el("td", { text: r.model }), el("td", { text: `${r.gpu ?? "–"} (${r.node})` }),
    el("td", { class: "num", text: num(r.tokens_per_s, 1) }), el("td", { class: "num", text: num(r.ttft_s, 2, " s") }),
    el("td", { class: "num", text: gb(r.model_vram_mb) }), el("td", { class: "num", text: num(r.power_w, 0, " W") }),
    el("td", { class: "num", text: num(r.tokens_per_wh, 0) }), el("td", { text: new Date(r.started_at).toLocaleString() }))));
}

function render(view) {
  const cur = view.current;
  const running = cur?.state === "running";
  renderTargets(view.targets, running);
  renderReport(cur?.state === "done" ? cur.report : view.reports[0] ?? null);
  renderHistory(view.reports);
  if (failed) say(failed, false);
  else if (running) say(`${cur.model}: ${cur.stage ?? "starting"}`);
  else if (cur?.state === "failed") say(`${cur.model}: ${cur.error}`, false);
  else if (cur?.state === "done") say(`${cur.model}: done in ${Math.round(cur.report.duration_s)} s`);
  else say("");
  return running;
}

async function refresh() {
  let ok = false;
  try {
    const res = await fetch(api("bench"));
    if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
    running = render(await res.json());
    failed = null;
    ok = true;
  } catch (err) {
    say(failed ?? `Could not read the benchmark state: ${err.message ?? err}`, false);
  }
  // Keep reading while one runs, whoever started it, and after a failed read while the tab is shown. Otherwise the tab
  // is read once each time it is shown.
  clearTimeout(timer);
  if (running || (!ok && !panel.hidden)) timer = setTimeout(refresh, POLL_MS);
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!hasToken("caller") && !(await askToken("caller"))) return; // the token dialog was cancelled
  const [service, model] = JSON.parse(target.value);
  runBtn.disabled = true;
  failed = null;
  try {
    const res = await authedFetch(api("bench"), { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ service, model }) }, { kind: "caller" });
    if (!res) return;
    running = res.ok; // until a read says otherwise
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      failed = `${res.status}: ${typeof body.detail === "string" ? body.detail : res.statusText}`;
    }
  } catch (err) {
    failed = String(err);
  } finally {
    runBtn.disabled = running;
    await refresh();
  }
});

// Read once at load, so a run someone else started shows, and again whenever the tab is shown: app.js toggles the
// panel's hidden attribute.
new MutationObserver(() => { if (!panel.hidden) refresh(); }).observe(panel, { attributes: true, attributeFilter: ["hidden"] });
refresh();
