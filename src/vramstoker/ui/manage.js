// The Manage tab: services and GPU hosts an operator adds at run time (the broker's /operator routes, ADR-0015), and a
// test from the broker that says what to try when it cannot reach an address (firewall, loopback bind, container
// network). Everything here needs the operator token (token.js, kind "operator"); the caller token cannot edit config.
// The broker decides; this page only sends what was typed and shows what came back.

import { askToken, authedFetch, hasToken, onTokenChange } from "./token.js";

const api = (path) => new URL(`../${path}`, location.href);
const $ = (sel, root = document) => root.querySelector(sel);
function el(tag, props = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k === "class") n.className = v;
    else if (k === "text") n.textContent = v;
    else if (k.startsWith("data-") || k.startsWith("aria-") || k === "role") n.setAttribute(k, v);
    else n[k] = v;
  }
  n.append(...kids.filter((x) => x != null && x !== false));
  return n;
}

const OPERATOR = { kind: "operator" };
// What to probe for each adapter: the route its adapter reads first, so a pass means vramstoker can read it too.
const PROBE_PATH = { ollama: "/api/tags", comfyui: "/system_stats", "llama-cpp": "/props", vllm: "/v1/models", sglang: "/v1/models" };
const STEP = { parse: "Address", resolve: "Name", connect: "Connection", http: "HTTP" };
// Fields a service row carries that are the broker's, not the operator's: never sent back.
const DERIVED = ["id", "origin", "admin_token", "managed", "lapsed", "token_env"];

const panel = $("#panel-manage");
const view = { data: null, nodes: [], broker: null };

// ---------- addresses: scheme, host (IP or name) and port, or a pasted URL ----------
function hostPart(host) {
  return host.includes(":") && !host.startsWith("[") ? `[${host}]` : host; // IPv6 literal
}
const DEFAULT_PORT = { http: "80", https: "443" };
// The scheme's default port is left out, as URL() leaves it out, so an unchanged edit saves the same URL. `base` is a
// path the saved URL already had (a service behind a reverse proxy at /ollama): kept, not editable here.
const joinUrl = (scheme, host, port, base = "") =>
  `${scheme}://${hostPart(host.trim())}${port && String(port) !== DEFAULT_PORT[scheme] ? `:${port}` : ""}${base}`;
function splitUrl(url) {
  const u = new URL(url);
  const scheme = u.protocol.replace(":", "");
  return { scheme, host: u.hostname.replace(/^\[|\]$/g, ""), port: u.port || DEFAULT_PORT[scheme] || "", path: u.pathname };
}
const basePath = (u) => (u.path === "/" ? "" : u.path.replace(/\/$/, ""));
// A URL pasted into the host field fills scheme, host and port (and the path, where the form has one).
function acceptPastedUrl(form, pathField) {
  const host = form.elements.host;
  host.addEventListener("change", () => {
    if (!/^[a-z]+:\/\//i.test(host.value.trim())) return;
    try {
      const u = splitUrl(host.value.trim());
      if (u.scheme === "http" || u.scheme === "https") form.elements.scheme.value = u.scheme;
      host.value = u.host;
      if (u.port) form.elements.port.value = u.port;
      // A pasted path fills the path field, and is also the base: which one it is depends on the adapter picked.
      form.dataset.pathPasted = pathField && u.path && u.path !== "/" ? "1" : "";
      if (form.dataset.pathPasted) form.elements[pathField].value = u.path;
      form.dataset.base = basePath(u); // a pasted URL replaces the path an edited entry had
      host.dispatchEvent(new Event("input", { bubbles: true }));
    } catch { /* not a URL after all: native validation says so */ }
  });
}

// ---------- validation feedback: native constraints, shown after interaction, ARIA in step ----------
// The error text sits beside each field and shows with :user-invalid (manage.css). aria-invalid follows that state,
// and the error is listed in aria-describedby only while shown, since a referenced hidden text is still read out.
const announcer = el("div", { class: "sr-only", "aria-live": "polite" });
document.body.append(announcer);
let announceTimer;
const fields = (root) => [...root.querySelectorAll(".manage-form input, .manage-form select")];
function linkError(f, shown) {
  const id = f.dataset.error;
  if (!id) return;
  const ids = (f.getAttribute("aria-describedby") || "").split(/\s+/).filter((x) => x && x !== id);
  if (shown) ids.push(id);
  if (ids.length) f.setAttribute("aria-describedby", ids.join(" "));
  else f.removeAttribute("aria-describedby");
}
const announced = new WeakSet();
function syncAria(f, announce = false) {
  if (!f.closest?.(".manage-form") || !f.matches("input, select")) return;
  const invalid = f.matches(":user-invalid");
  f.setAttribute("aria-invalid", String(invalid));
  linkError(f, invalid);
  if (!invalid) { announced.delete(f); return; }
  if (announce && !announced.has(f)) {
    announced.add(f);
    const err = document.getElementById(f.dataset.error);
    clearTimeout(announceTimer);
    announcer.textContent = "";
    const label = f.labels?.[0]?.textContent.trim();
    announceTimer = setTimeout(() => { announcer.textContent = `${label ? `${label}: ` : ""}${err?.textContent.trim() ?? ""}`; }, 500);
  }
}
document.addEventListener("blur", (e) => syncAria(e.target, true), true);
document.addEventListener("change", (e) => syncAria(e.target, true), true);
document.addEventListener("input", (e) => { if (e.target.hasAttribute?.("aria-invalid")) syncAria(e.target); });
document.addEventListener("invalid", (e) => { announced.add(e.target); syncAria(e.target); }, true);
for (const f of fields(document)) f.setAttribute("aria-invalid", "false");

// ---------- broker replies ----------
// A 422 from FastAPI carries a list of {loc, msg}; anything else a string.
function detailText(body, res) {
  const d = body?.detail;
  if (Array.isArray(d)) return d.map((e) => `${(e.loc ?? []).filter((x) => x !== "body").join(".") || "request"}: ${e.msg}`).join("; ");
  return typeof d === "string" ? d : `${res.status} ${res.statusText}`;
}
async function send(path, method, body, headers = {}) {
  const init = { method, headers };
  if (body !== undefined) Object.assign(init, { headers: { ...headers, "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const res = await authedFetch(api(path), init, OPERATOR);
  if (!res) return { cancelled: true };
  const json = await res.json().catch(() => ({}));
  return { ok: res.ok, status: res.status, json, error: res.ok ? null : detailText(json, res) };
}
function status(text, ok = true) {
  const s = $("#manage-status");
  s.className = `result ${ok ? "ok" : "err"}`;
  s.textContent = text;
}

// ---------- the probe ----------
// "Linux (ufw): sudo ufw …" reads better as a label and a command than as one sentence.
function tryItem(t) {
  const m = /^([^:]{2,40}): (.+)$/.exec(t);
  if (m && /^(sudo |New-NetFirewallRule|getent |nslookup )/.test(m[2])) {
    return el("li", {}, `${m[1]}: `, el("code", { text: m[2] }));
  }
  return el("li", { text: t });
}
function renderProbe(box, r) {
  const head = r.ok
    ? el("p", { class: "probe-head ok", text: `The broker reaches it${r.status ? ` (HTTP ${r.status})` : ""}.` })
    : el("p", { class: "probe-head err", text: "The broker cannot use this address yet." });
  const steps = el("ol", { class: "probe-steps" }, ...r.steps.map((s) => el("li", { class: s.ok ? "ok" : "err" },
    el("span", { class: "mark", "aria-hidden": "true", text: s.ok ? "✓" : "✗" }),
    el("span", { class: "sr-only", text: s.ok ? "Passed. " : "Failed. " }),
    el("strong", { text: `${STEP[s.step] ?? s.step}: ` }), s.detail)));
  const hints = r.hints.map((h) => el("div", { class: "probe-hint" },
    el("p", { text: h.problem }),
    h.try?.length ? el("ul", {}, ...h.try.map(tryItem)) : null));
  const where = r.broker_address ? el("p", { class: "meta", text: `The broker reaches it from ${r.broker_address}${r.in_container ? ", inside a container" : ""}.` })
    : r.in_container ? el("p", { class: "meta", text: "The broker runs inside a container." }) : null;
  const docs = r.ok ? null : el("p", { class: "meta" }, "More: ",
    ...r.docs.flatMap((d, i) => [i ? " · " : "", el("a", { href: d, target: "_blank", rel: "noopener", text: d.split("/").pop() })]));
  box.replaceChildren(...[head, steps, ...hints, where, docs].filter(Boolean)); // replaceChildren prints a null
  box.hidden = false;
}
async function runProbe(url, box, btn) {
  const label = btn.textContent;
  btn.disabled = true;
  btn.setAttribute("aria-busy", "true");
  btn.textContent = "Testing…";
  box.hidden = false;
  box.replaceChildren(el("p", { class: "meta", text: `Trying ${url} from the broker…` }));
  try {
    const r = await send("operator/probe", "POST", { url });
    if (r.cancelled) box.replaceChildren();
    else if (!r.ok) box.replaceChildren(el("p", { class: "probe-head err", text: r.error }));
    else renderProbe(box, r.json);
  } catch (e) {
    box.replaceChildren(el("p", { class: "probe-head err", text: String(e) }));
  } finally {
    btn.disabled = false;
    btn.removeAttribute("aria-busy");
    btn.textContent = label;
  }
}

// ---------- the service form ----------
const svcDlg = $("#service-dialog");
const svcForm = $("#service-form");
const svcPathed = () => !PROBE_PATH[svcForm.elements.adapter.value]; // argus-http and external name their health path
function svcBaseUrl() {
  const f = svcForm.elements;
  let base = svcForm.dataset.base ?? "";
  // With a health path field, a pasted path went there. With a fixed probe path it is a proxy's prefix, less the probe
  // path itself when that was pasted too.
  if (svcPathed() && svcForm.dataset.pathPasted) base = "";
  const fixed = PROBE_PATH[f.adapter.value];
  if (fixed && base.endsWith(fixed)) base = base.slice(0, -fixed.length);
  // The OpenAI base URL these servers print ends in /v1, which is no proxy prefix: their routes are under the root.
  if (fixed && f.adapter.value !== "comfyui" && svcForm.dataset.pathPasted) base = base.replace(/\/v1$/, "");
  return joinUrl(f.scheme.value, f.host.value, f.port.value, base);
}
function svcProbeUrl() {
  const path = svcPathed() ? (svcForm.elements.health_path.value || "/health") : PROBE_PATH[svcForm.elements.adapter.value];
  return svcBaseUrl() + path;
}
function syncAdapter() {
  const pathed = svcPathed();
  $("#svc-path-row").hidden = !pathed;
  svcForm.elements.health_path.disabled = !pathed;
}
svcForm.elements.adapter.addEventListener("change", syncAdapter);
acceptPastedUrl(svcForm, "health_path");

function openService(row = null) {
  svcForm.reset();
  svcForm.dataset.editing = row ? row.id : "";
  svcForm.dataset.base = "";
  svcForm.dataset.pathPasted = "";
  $("#service-title").textContent = row ? `Edit ${row.id}` : "Add a service";
  const f = svcForm.elements;
  f.id.readOnly = Boolean(row);
  f.node.replaceChildren(...view.nodes.map((n) => el("option", { value: n, text: n })));
  if (!view.nodes.length) f.node.append(el("option", { value: "", text: "no GPU host yet: add one first" }));
  if (row) {
    const u = splitUrl(row.base_url);
    svcForm.dataset.base = basePath(u);
    Object.assign(f.id, { value: row.id });
    f.node.value = row.node;
    f.adapter.value = row.adapter;
    f.scheme.value = u.scheme;
    f.host.value = u.host;
    f.port.value = u.port;
    f.health_path.value = row.health_path ?? "/health";
    f.container.value = row.container ?? "";
    f.warm_mb.value = row.warm_mb ?? "";
  }
  $("#svc-token-hint").textContent = row?.admin_token
    ? "A token is set. Leave this empty to keep it."
    : "Optional: sent as a bearer token on every request to the service. Never shown again.";
  $("#svc-token-clear-row").hidden = !row?.admin_token;
  svcForm.querySelector("details.more").open = Boolean(row?.container || row?.warm_mb != null); // show what is set
  syncAdapter();
  for (const x of fields(svcForm)) { x.setAttribute("aria-invalid", "false"); linkError(x, false); }
  $("#svc-probe").hidden = true;
  $("#svc-error").hidden = true;
  svcDlg.showModal();
}
$("#svc-test").addEventListener("click", () => {
  for (const name of ["host", "port"]) if (!svcForm.elements[name].reportValidity()) return;
  runProbe(svcProbeUrl(), $("#svc-probe"), $("#svc-test"));
});
svcForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = svcForm.elements;
  const id = f.id.value.trim();
  const old = view.data?.services.find((s) => s.id === svcForm.dataset.editing) ?? {};
  const body = Object.fromEntries(Object.entries(old).filter(([k]) => !DERIVED.includes(k)));
  Object.assign(body, {
    node: f.node.value,
    adapter: f.adapter.value,
    base_url: svcBaseUrl(),
    container: f.container.value.trim() || null,
    warm_mb: f.warm_mb.value === "" ? null : Number(f.warm_mb.value),
  });
  if (svcPathed()) body.health_path = f.health_path.value || "/health";
  if (f.token.value) body.token = f.token.value;
  else if (f.token_clear.checked) body.token = "";
  await save(`operator/services/${encodeURIComponent(id)}`, body, svcDlg, $("#svc-error"), `Saved ${id}.`, !svcForm.dataset.editing);
});

// ---------- the node form ----------
const nodeDlg = $("#host-dialog");
// Not submit buttons: Enter in a field presses the form's first one, which must be Save.
for (const dlg of [svcDlg, nodeDlg]) dlg.querySelector("[data-close]").addEventListener("click", () => dlg.close("cancel"));
const nodeForm = $("#host-form");
acceptPastedUrl(nodeForm, null);
const nodeAgentUrl = () =>
  joinUrl(nodeForm.elements.scheme.value, nodeForm.elements.host.value, nodeForm.elements.port.value, nodeForm.dataset.base ?? "");
function openNode(row = null) {
  nodeForm.reset();
  nodeForm.dataset.editing = row ? row.name : "";
  nodeForm.dataset.headroom = "";
  nodeForm.dataset.base = "";
  const f = nodeForm.elements;
  $("#host-title").textContent = row ? `Edit ${row.name}` : "Add a GPU host";
  f.name.readOnly = Boolean(row);
  if (row) {
    const u = splitUrl(row.agent_url);
    nodeForm.dataset.base = basePath(u);
    f.name.value = row.name;
    f.scheme.value = u.scheme;
    f.host.value = u.host;
    f.port.value = u.port;
    f.gpu.value = row.gpu ?? 0;
    f.reserve_mb.value = row.reserve_mb ?? "";
    f.same_machine.checked = Boolean(row.same_machine);
    nodeForm.dataset.headroom = row.headroom_mb ?? "";
  }
  for (const x of fields(nodeForm)) { x.setAttribute("aria-invalid", "false"); linkError(x, false); }
  $("#host-probe").hidden = true;
  $("#host-error").hidden = true;
  nodeDlg.showModal();
}
$("#host-test").addEventListener("click", () => {
  for (const name of ["host", "port"]) if (!nodeForm.elements[name].reportValidity()) return;
  runProbe(`${nodeAgentUrl()}/health`, $("#host-probe"), $("#host-test"));
});
nodeForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = nodeForm.elements;
  const name = f.name.value.trim();
  const body = { agent_url: nodeAgentUrl(), gpu: Number(f.gpu.value || 0), same_machine: f.same_machine.checked };
  if (f.reserve_mb.value !== "") body.reserve_mb = Number(f.reserve_mb.value);
  if (nodeForm.dataset.headroom !== "") body.headroom_mb = Number(nodeForm.dataset.headroom); // kept, not edited here
  await save(`operator/nodes/${encodeURIComponent(name)}`, body, nodeDlg, $("#host-error"), `Saved ${name}.`, !nodeForm.dataset.editing);
});

// `add`: a name already taken is refused (412), not replaced.
async function save(path, body, dlg, errBox, done, add) {
  const btn = dlg.querySelector("button[value=save]");
  btn.disabled = true;
  btn.setAttribute("aria-busy", "true");
  try {
    const r = await send(path, "PUT", body, add ? { "If-None-Match": "*" } : {});
    if (r.cancelled) return;
    if (!r.ok) {
      errBox.textContent = r.error;
      errBox.hidden = false;
      errBox.focus();
      return;
    }
    dlg.close("saved");
    status(done);
    await load();
  } catch (e) {
    errBox.textContent = String(e);
    errBox.hidden = false;
    errBox.focus();
  } finally {
    btn.disabled = false;
    btn.removeAttribute("aria-busy");
  }
}

// ---------- remove, with a confirmation ----------
const confirmDlg = $("#manage-confirm");
function confirmRemove(title, body) {
  $("#manage-confirm-title").textContent = title;
  $("#manage-confirm-body").textContent = body;
  confirmDlg.returnValue = "";
  confirmDlg.showModal();
  return new Promise((resolve) => confirmDlg.addEventListener("close", () => {
    resolve(confirmDlg.returnValue === "confirm");
    confirmDlg.returnValue = "";
  }, { once: true }));
}
async function remove(path, what, body) {
  if (!(await confirmRemove(`Remove ${what}?`, body))) return;
  let r;
  try {
    r = await send(path, "DELETE");
  } catch (e) {
    return status(`${what} was not removed: ${UNREACHABLE} (${e.message ?? e}).`, false);
  }
  if (r.cancelled) return;
  status(r.ok ? `Removed ${what}.` : r.error, r.ok);
  if (r.ok) await load();
}

// ---------- the lists ----------
const noRows = (cols, text) => [el("tr", {}, el("td", { colSpan: cols, class: "none", text }))];
const actions = (...btns) => el("td", { class: "manage-actions" }, ...btns);
const small = (text, onclick, extra = "") => el("button", { type: "button", class: `btn ghost small ${extra}`, text, onclick });
// A narrow table stacks into cards, and app.css prints each cell's column name from data-label.
function labelCells(table) {
  const heads = [...table.tHead.rows[0].cells].map((th) => th.textContent.trim());
  for (const row of table.tBodies[0].rows) {
    [...row.cells].forEach((td, i) => {
      if (td.localName === "td" && td.colSpan === 1 && heads[i] !== "Actions") td.dataset.label = heads[i];
    });
  }
}
function render() {
  const d = view.data;
  const svcRows = d.services.map((s) => el("tr", {},
    el("th", { scope: "row", text: s.id }),
    el("td", { text: s.node }),
    el("td", { text: s.adapter }),
    el("td", {}, el("code", { text: s.base_url })),
    el("td", { text: s.admin_token ? "set" : "none" }),
    actions(small("Edit", () => openService(s)),
      small("Remove", () => remove(`operator/services/${encodeURIComponent(s.id)}`, s.id,
        `vramstoker stops reading ${s.id} at ${s.base_url}. The service itself keeps running.`), "danger-text"))));
  $("#manage-services").replaceChildren(...(svcRows.length ? svcRows : noRows(6, "None added here yet.")));
  const nodeRows = d.nodes.map((n) => el("tr", {},
    el("th", { scope: "row", text: n.name }),
    el("td", {}, el("code", { text: n.agent_url })),
    el("td", { class: "num", text: String(n.gpu ?? 0) }),
    actions(small("Edit", () => openNode(n)),
      small("Remove", () => remove(`operator/nodes/${encodeURIComponent(n.name)}`, n.name,
        `vramstoker stops polling ${n.name}'s agent. Remove its services first.`), "danger-text"))));
  $("#manage-nodes").replaceChildren(...(nodeRows.length ? nodeRows : noRows(4, "None added here yet.")));
  for (const id of ["#manage-services", "#manage-nodes"]) labelCells($(id).closest("table"));
  const file = d.config_file;
  $("#manage-file").textContent = file.nodes.length || file.services.length
    ? `In vramstoker.yaml, so not editable here: ${[...file.nodes.map((n) => `host ${n}`), ...file.services.map((s) => `service ${s}`)].join(", ")}.`
    : "";
}

function show(which) {
  for (const id of ["manage-closed", "manage-locked", "manage-body"]) $(`#${id}`).hidden = id !== which;
}
let loading = null;
let failed = false; // the last load failed and #manage-status says so
const UNREACHABLE = "the broker did not answer";
async function load() {
  if (view.broker === false) return show("manage-closed");
  if (!hasToken("operator")) return show("manage-locked");
  loading ??= (async () => {
    try {
      const r = await send("operator", "GET").catch((e) => { throw new Error(`${UNREACHABLE} (${e.message ?? e})`); });
      if (r.cancelled || r.status === 401) return show("manage-locked");
      if (r.status === 403) return show("manage-closed");
      if (!r.ok) throw new Error(r.error);
      view.data = r.json;
      // A service goes on any node vramstoker knows, wherever it came from.
      const reg = await authedFetch(api("registry"), {}, OPERATOR).then((x) => (x?.ok ? x.json() : null)).catch(() => null);
      if (reg) view.nodes = reg.nodes?.map((n) => n.name) ?? []; // unread: offer the hosts known before
      show("manage-body");
      render();
      if (!reg) throw new Error("the list of GPU hosts could not be read");
      if (failed) status("");
      failed = false;
    } catch (e) {
      failed = true;
      show("manage-body");
      status(`Could not load everything: ${e.message ?? e}. Open this tab again to retry.`, false);
    } finally {
      loading = null;
    }
  })();
  return loading;
}

$("#manage-unlock").addEventListener("click", async () => { if (await askToken("operator")) load(); });
$("#add-service").addEventListener("click", () => openService());
$("#add-node").addEventListener("click", () => openNode());
onTokenChange(({ broker }) => {
  view.broker = broker;
  if (!panel.hidden) load();
}, "operator");
// Load when the tab is shown: app.js toggles the panel's hidden attribute.
new MutationObserver(() => { if (!panel.hidden) load(); }).observe(panel, { attributes: true, attributeFilter: ["hidden"] });
