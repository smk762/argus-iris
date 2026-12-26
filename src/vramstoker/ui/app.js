// vramstoker dashboard: a thin client over the broker's own API. /events sends every node's state and every active lease on
// connect and again on each change, so the GPU view needs no polling. The service registry (/services, /registry) is
// re-read when a node changes (debounced) and every 20 s. The broker decides; this page only shows, and asks for a
// warm, an evict or a forget.

import { brokerAddress } from "./address.js";
import { askToken, authedFetch, brokerAcceptsWrites, getToken, hasToken, onTokenChange, setBrokerToken, setProxied } from "./token.js";

const api = (path) => new URL(`../${path}`, location.href);
const $ = (sel, root = document) => root.querySelector(sel);
const TROUBLESHOOTING = "https://github.com/smk762/vramstoker/blob/dev/docs/operating.md#troubleshooting";
const SLOTS = 8; // dh categorical slots: 1-7 name a service, the last is "other", where an 8th service folds

const nodes = new Map(); // name -> NodeState (latest)
const leases = new Map(); // lease_id -> LeaseRecord, queued or granted only
const order = []; // node names in config order
const colours = new Map(); // node -> Map(service -> slot), grows only: colour follows the service, never its rank
let services = null; // GET /services: every service, configured and registered (null until first read)
let registry = null; // GET /registry: tenants (with placements) and nodes (with origin). `locked` without a token.
let directory = null; // GET /directory: every argus.peer-labelled container and configured peer, with health

// ---------- formatting ----------
const gb = (mb) => (mb >= 1024 ? `${(mb / 1024).toFixed(mb >= 10240 ? 0 : 1)} GB` : `${Math.round(mb)} MB`);
const pct = (part, whole) => (whole ? `${Math.round((part / whole) * 100)}%` : "–");
function dur(s) {
  if (s == null || !Number.isFinite(s)) return "–";
  s = Math.max(0, Math.round(s));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  return `${Math.floor(s / 86400)}d ${Math.floor((s % 86400) / 3600)}h`;
}
const since = (iso) => (iso ? (Date.now() - Date.parse(iso)) / 1000 : null);
function el(tag, props = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k === "class") n.className = v;
    else if (k === "text") n.textContent = v;
    else if (k === "style") for (const [p, val] of Object.entries(v)) n.style.setProperty(p, val);
    else if (k.startsWith("data-") || k.startsWith("aria-") || k === "role" || k === "tabindex") n.setAttribute(k, v);
    else n[k] = v;
  }
  n.append(...kids.filter((k) => k != null && k !== false));
  return n;
}
// A line only a touch screen shows, for an explanation a title tooltip gives a cursor (app.css .touch-hint).
const touchHint = (text) => el("span", { class: "svc-err touch-hint", text });
// The same, for a button's or a column's words, which repeat down a table: fill() prints each once per table.
const onceHint = (text) => el("span", { class: "svc-err touch-hint", "data-once": "", text });
const noRows = (cols, text) => [el("tr", {}, el("td", { colSpan: cols, class: "none", text }))];

// Narrow tables stack into cards; each cell carries its column's name for the label the CSS prints.
function labelCells(table) {
  const heads = [...table.tHead.rows[0].cells].map((th) => th.textContent.trim());
  for (const row of table.tBodies[0].rows) {
    // A button names itself: a card prints no "Actions:" before it, or before an empty cell whose button is hidden.
    [...row.cells].forEach((td, i) => {
      if (td.colSpan !== 1 || !heads[i] || heads[i] === "Actions") return;
      td.dataset.label = heads[i];
      if (td.textContent === "–") td.dataset.empty = ""; // a card leaves it out
    });
  }
}
function fill(tbody, rows) {
  tbody.replaceChildren(...rows);
  // A repeat stays in the page for a screen reader, out of sight (app.css .said).
  const said = new Set();
  for (const hint of tbody.querySelectorAll(".touch-hint[data-once]")) {
    if (said.has(hint.textContent)) hint.classList.add("said");
    said.add(hint.textContent);
  }
  labelCells(tbody.closest("table"));
}

// ---------- colour per service ----------
function slotFor(node, service) {
  let m = colours.get(node);
  if (!m) colours.set(node, (m = new Map()));
  if (!m.has(service)) m.set(service, m.size < SLOTS - 1 ? m.size + 1 : 0);
  return m.get(service);
}
const colourVar = (slot) => `var(--dh-cat-${slot || SLOTS})`; // slot 0 ("other") alone gets the last colour
const serviceList = () => services ?? [];
const serviceById = (id) => serviceList().find((s) => s.id === id);
function seedColours(state) {
  // Known services first, in their order, so a service keeps its colour whether or not it is loaded.
  for (const s of state.services) slotFor(state.name, s.id);
  for (const r of state.residents) slotFor(state.name, r.service);
}

// ---------- rendering: GPUs (cyberpunk StokerCard helpers) ----------
const UI_STORE_KEY = "vramstoker-ui-prefs-v1";
const collapsedGpus = new Set();
const collapsedItems = new Set();
const itemOrders = new Map(); // node -> [itemKey, ...]
const userTouchedCollapse = new Set();
let gpuSort = "custom";
let soloNode = null;
let dragState = null;

function readPrefs() {
  try {
    const raw = globalThis.localStorage?.getItem(UI_STORE_KEY);
    return raw ? JSON.parse(raw) : {};
  } catch { return {}; }
}
function savePrefs() {
  try {
    globalThis.localStorage?.setItem(UI_STORE_KEY, JSON.stringify({
      sort: gpuSort,
      order: order.slice(),
      collapsedGpus: [...collapsedGpus],
    }));
  } catch { /* ignore quota / private mode */ }
}
(() => {
  const p = readPrefs();
  if (typeof p.sort === "string") gpuSort = p.sort;
  if (Array.isArray(p.collapsedGpus)) {
    for (const id of p.collapsedGpus) { collapsedGpus.add(id); userTouchedCollapse.add(id); }
  }
})();

function isLightTheme() {
  const dt = document.documentElement?.dataset?.theme;
  if (dt === "light") return true;
  if (dt === "dark") return false;
  try { return Boolean(globalThis.matchMedia?.("(prefers-color-scheme: light)")?.matches); } catch { return false; }
}

// Smooth emerald -> amber -> crimson gradient based on 0..1 utilisation ratio.
function utilColor(ratio) {
  const t = Math.max(0, Math.min(1, Number(ratio) || 0));
  let hue;
  if (t <= 0.55) hue = 145 + (42 - 145) * (t / 0.55);
  else {
    hue = 42 + (-4 - 42) * ((t - 0.55) / 0.45);
    if (hue < 0) hue += 360;
  }
  const light = isLightTheme();
  return `hsl(${Math.round(hue)}, ${light ? 72 : 76}%, ${light ? 36 : 66}%)`;
}

function nodeIp(state) {
  if (!state?.agent_url) return "";
  try { return new URL(state.agent_url).hostname; } catch { return state.agent_url; }
}

function svgMarkup(width, height, content, viewBox = "0 0 16 16", filled = false) {
  const wrap = el("span", { class: "svg-ic", "aria-hidden": "true" });
  const attrs = filled ? `fill="currentColor"` : `fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"`;
  if ("innerHTML" in wrap) wrap.innerHTML = `<svg width="${width}" height="${height}" viewBox="${viewBox}" ${attrs}>${content}</svg>`;
  return wrap;
}
const gripIcon = () => svgMarkup(10, 14, `<circle cx="2.5" cy="2.5" r="1.2"/><circle cx="7.5" cy="2.5" r="1.2"/><circle cx="2.5" cy="7" r="1.2"/><circle cx="7.5" cy="7" r="1.2"/><circle cx="2.5" cy="11.5" r="1.2"/><circle cx="7.5" cy="11.5" r="1.2"/>`, "0 0 10 14", true);
const soloIcon = () => svgMarkup(13, 13, `<path d="M10 2h4v4M14 2L9.5 6.5M6 14H2v-4M2 14l4.5-4.5"/>`);
const tempIcon = () => svgMarkup(13, 13, `<path d="M10 9.5V4a2 2 0 10-4 0v5.5a3 3 0 104 0z"/><path d="M8 6v5"/>`);
const powerIcon = () => svgMarkup(13, 13, `<path d="M9 1.5L3.5 9H8l-1 5.5L12.5 7H8l1-5.5z"/>`);
const computeIcon = () => svgMarkup(13, 13, `<rect x="4" y="4" width="8" height="8" rx="1.5"/><path d="M6.5 1.5V4M9.5 1.5V4M6.5 12v2.5M9.5 12v2.5M1.5 6.5H4M1.5 9.5H4M12 6.5h2.5M12 9.5h2.5"/>`);
const vramIcon = () => svgMarkup(13, 13, `<rect x="1.5" y="4" width="13" height="7" rx="1.2"/><path d="M4.5 11v2M8 11v2M11.5 11v2M5 7.5h6"/>`);

function kindBadge(kind) {
  const map = {
    Resident: ["Resident (loaded in VRAM)", `<path d="M8 1.5L14 5l-6 3.5L2 5l6-3.5z"/><path d="M2 8l6 3.5L14 8"/><path d="M2 11l6 3.5 6-3.5"/>`],
    Lease: ["Lease (active VRAM reservation)", `<circle cx="5.5" cy="8" r="3"/><path d="M8.5 8H14M12 8v2.5M14 8v2"/>`],
    Service: ["Service (managed endpoint)", `<rect x="2" y="2.5" width="12" height="4.5" rx="1"/><rect x="2" y="9" width="12" height="4.5" rx="1"/><circle cx="4.5" cy="4.75" r=".7" fill="currentColor"/><circle cx="4.5" cy="11.25" r=".7" fill="currentColor"/>`],
  };
  const [title, path] = map[kind] ?? map.Service;
  return el("span", { class: "kind-badge", title, "aria-label": kind }, svgMarkup(12, 12, path));
}

function pcbMasterDataUri() {
  const light = isLightTheme();
  const c = light ? "#2a4a7a" : "#8eacdc";
  const viaFill = light ? "#f4f6fa" : "#171c24";
  const o = light ? 0.12 : 0.15;
  const oHi = light ? 0.2 : 0.25;
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="820" height="640" viewBox="0 0 820 640">
    <g fill="none" stroke="${c}" stroke-linecap="square" stroke-linejoin="miter">
      <rect x="255" y="195" width="170" height="170" rx="8" stroke-opacity="${oHi}" stroke-width="1.6"/>
      <rect x="275" y="215" width="130" height="130" rx="5" stroke-opacity="${o}" stroke-width="1.1"/>
      <rect x="302" y="242" width="76" height="76" rx="3" stroke-opacity="${oHi}" stroke-width="1"/>
      <rect x="262" y="128" width="44" height="36" rx="2" stroke-opacity="${oHi}" stroke-width="1.2"/>
      <rect x="318" y="128" width="44" height="36" rx="2" stroke-opacity="${oHi}" stroke-width="1.2"/>
      <rect x="374" y="128" width="44" height="36" rx="2" stroke-opacity="${oHi}" stroke-width="1.2"/>
      <rect x="458" y="205" width="38" height="46" rx="2" stroke-opacity="${oHi}" stroke-width="1.2"/>
      <rect x="458" y="262" width="38" height="46" rx="2" stroke-opacity="${oHi}" stroke-width="1.2"/>
      <rect x="458" y="319" width="38" height="46" rx="2" stroke-opacity="${oHi}" stroke-width="1.2"/>
      <rect x="262" y="396" width="44" height="36" rx="2" stroke-opacity="${oHi}" stroke-width="1.2"/>
      <rect x="318" y="396" width="44" height="36" rx="2" stroke-opacity="${oHi}" stroke-width="1.2"/>
      <rect x="374" y="396" width="44" height="36" rx="2" stroke-opacity="${oHi}" stroke-width="1.2"/>
      <rect x="92" y="150" width="34" height="34" rx="4" stroke-opacity="${oHi}" stroke-width="1.3"/>
      <rect x="92" y="198" width="34" height="34" rx="4" stroke-opacity="${oHi}" stroke-width="1.3"/>
      <rect x="92" y="246" width="34" height="34" rx="4" stroke-opacity="${oHi}" stroke-width="1.3"/>
      <rect x="92" y="294" width="34" height="34" rx="4" stroke-opacity="${oHi}" stroke-width="1.3"/>
      <rect x="92" y="342" width="34" height="34" rx="4" stroke-opacity="${oHi}" stroke-width="1.3"/>
      <rect x="92" y="390" width="34" height="34" rx="4" stroke-opacity="${oHi}" stroke-width="1.3"/>
      <rect x="572" y="170" width="38" height="38" rx="4" stroke-opacity="${oHi}" stroke-width="1.3"/>
      <rect x="572" y="222" width="38" height="38" rx="4" stroke-opacity="${oHi}" stroke-width="1.3"/>
      <rect x="572" y="274" width="38" height="38" rx="4" stroke-opacity="${oHi}" stroke-width="1.3"/>
      <rect x="572" y="326" width="38" height="38" rx="4" stroke-opacity="${oHi}" stroke-width="1.3"/>
      <rect x="572" y="378" width="38" height="38" rx="4" stroke-opacity="${oHi}" stroke-width="1.3"/>
      <rect x="656" y="248" width="58" height="58" rx="4" stroke-opacity="${oHi}" stroke-width="1.2"/>
      <g stroke-opacity="${o}" stroke-width="1">
        <path d="M182 140h32l24 24v78l17 17M182 148h28l22 22v78l23 23M182 424h32l24-24v-78l17-17M182 416h28l22-22v-78l23-23"/>
        <path d="M276 195v-31M284 195v-31M332 195v-31M340 195v-31M388 195v-31M396 195v-31"/>
        <path d="M276 365v31M284 365v31M332 365v31M340 365v31M388 365v31M396 365v31"/>
        <path d="M272 432v56l-28 28v124M282 432v62l-26 26v120M292 432v68l-24 24v116M364 432v58l26 26v124M374 432v52l28 28v128"/>
        <path d="M0 92h212l36 36M0 102h206l36 36M418 142h84l44-44h274M418 152h90l44-44h268"/>
        <path d="M496 226h76M496 284h76M496 340h76M610 264h46M610 284h46M685 306v94l48 48h87M695 306v88l48 48h77"/>
        <path d="M0 508h168l42 42v90M0 520h160l42 42v78M446 530h140l48-48h186M446 542h146l48-48h180"/>
        <path d="M220 0v68l22 22h178l24-24V0M518 0v44l32 32h168l38-38V0"/>
      </g>
      <circle cx="48" cy="48" r="14" stroke-opacity="${oHi}" stroke-width="1.3"/><circle cx="772" cy="48" r="14" stroke-opacity="${oHi}" stroke-width="1.3"/>
      <circle cx="48" cy="592" r="14" stroke-opacity="${oHi}" stroke-width="1.3"/><circle cx="772" cy="592" r="14" stroke-opacity="${oHi}" stroke-width="1.3"/>
    </g>
    <g fill="${viaFill}" stroke="${c}" stroke-width="1" stroke-opacity="${oHi}">
      <circle cx="242" cy="90" r="2.6"/><circle cx="428" cy="90" r="2.6"/><circle cx="516" cy="226" r="2.6"/><circle cx="516" cy="340" r="2.6"/>
      <circle cx="232" cy="280" r="2.6"/><circle cx="412" cy="492" r="2.6"/><circle cx="628" cy="264" r="2.6"/><circle cx="705" cy="400" r="2.6"/>
    </g>
    <g fill="${c}" fill-opacity="${light ? 0.16 : 0.18}" font-family="ui-monospace, monospace" font-size="9" letter-spacing="1.2">
      <text x="275" y="120">VRAM_BANK_A</text><text x="458" y="196">GDDR</text><text x="92" y="140">VRM_PWR</text><text x="656" y="239">CTRL_01</text><text x="312" y="284">VS-DIE</text>
    </g>
  </svg>`;
  return `url('data:image/svg+xml,${encodeURIComponent(svg)}')`;
}
const PCB_SLICES = [
  ["-180px", "-120px"], ["-390px", "-140px"], ["-40px", "-100px"], ["-230px", "-270px"],
  ["-420px", "-20px"], ["-110px", "-290px"], ["-300px", "-60px"], ["-20px", "-240px"],
];
function syncPcbTheme() {
  document.documentElement?.style?.setProperty("--vs-pcb-bg", pcbMasterDataUri());
}
syncPcbTheme();

function tile(label, value, sub, icon = null, color = null) {
  return el("div", { class: "tile", title: sub ? `${label}: ${value} (${sub})` : `${label}: ${value}` },
    el("div", { class: "label", "aria-label": label }, icon ?? label),
    el("div", { class: "value", text: value, style: color ? { color } : undefined }),
    sub ? el("div", { class: "sub", text: sub }) : null);
}

function segments(state) {
  const L = state.ledger;
  const parts = [];
  // Residents grouped by service, largest service first so the big blocks lead.
  const bySvc = new Map();
  for (const r of state.residents) {
    if (r.vram_mb <= 0) continue;
    const g = bySvc.get(r.service) ?? { mb: 0, models: [] };
    g.mb += r.vram_mb;
    if (r.model) g.models.push(r.model);
    bySvc.set(r.service, g);
  }
  [...bySvc.entries()].sort((a, b) => b[1].mb - a[1].mb).forEach(([svc, g]) => {
    const slot = slotFor(state.name, svc);
    parts.push({ key: svc, name: svc, mb: g.mb, cls: "", c: colourVar(slot), note: g.models.join(", ") });
  });
  const unattributed = Math.max(0, L.unattributed_mb);
  if (unattributed) parts.push({ key: "~unattributed", name: "unattributed", mb: unattributed, cls: "unattributed",
    note: "used VRAM no resident accounts for (CUDA contexts, display, other users)" });
  const admissible = Math.max(0, Math.min(L.free_mb, L.admissible_mb));
  const held = Math.max(0, L.free_mb - admissible);
  if (held) parts.push({ key: "~held", name: "held back", mb: held, cls: "held",
    note: `free VRAM kept back for the reserve (${gb(L.reserve_mb)}) and headroom (${gb(L.headroom_mb)}), less what used VRAM already covers` });
  if (admissible) parts.push({ key: "~free", name: "admissible", mb: admissible, cls: "free",
    note: "what a new lease could get without evicting" });
  return parts;
}

function renderBar(node, state) {
  const wrap = $(".vram", node);
  const L = state.ledger;
  if (!L || !L.total_mb) { wrap.hidden = true; return; }
  wrap.hidden = false;
  const bar = $(".seg-bar", wrap);
  const legend = $(".legend", wrap);
  const parts = segments(state);
  bar.replaceChildren();
  legend.replaceChildren();
  for (const p of parts) {
    const share = p.mb / L.total_mb;
    const label = `${p.name}: ${gb(p.mb)} (${pct(p.mb, L.total_mb)})${p.note ? `. ${p.note}` : ""}`;
    const seg = el("div", { class: `seg ${p.cls}`, tabindex: "0", "aria-label": label, style: { "--c": p.c ?? "", "flex-basis": `calc(${(share * 100).toFixed(3)}% - 2px)` } });
    seg.dataset.tipTitle = p.name;
    seg.dataset.tipBody = `${gb(p.mb)} · ${pct(p.mb, L.total_mb)} of ${gb(L.total_mb)}${p.note ? `\n${p.note}` : ""}`;
    seg.append(el("span", { class: "seg-label", text: gb(p.mb) }));
    bar.append(seg);
    // The legend carries each value too: a block a few pixels wide has no hover on a touch screen.
    legend.append(el("li", {}, el("span", { class: `sw ${p.cls}`, style: { "--c": p.c ?? "" } }), p.name,
      el("span", { class: "mb", text: gb(p.mb) })));
  }
  bar.setAttribute("aria-label", `${state.name} VRAM, ${gb(L.total_mb)} total: ` + parts.map((p) => `${p.name} ${gb(p.mb)}`).join(", "));
  const inline = $(".vram-inline-label span", wrap);
  if (inline) {
    const used = Math.max(0, L.total_mb - L.free_mb);
    inline.textContent = `${gb(used)} / ${gb(L.total_mb)}`;
  }
  requestAnimationFrame(() => fitLabels(bar));
}

// A block too narrow for its label prints none (hover, focus and the table still carry the value).
function fitLabels(bar) {
  for (const seg of bar.children) {
    const label = seg.firstElementChild;
    if (!label) continue;
    label.hidden = false;
    if (label.offsetWidth + 12 > seg.clientWidth) label.hidden = true;
  }
  inkFor(bar);
}

// The theme's background or text colour inside a fill, whichever contrasts more (re-run when the theme flips).
function inkFor(root) {
  const luminance = (css) => {
    const m = css.match(/[\d.]+/g);
    if (!m) return null;
    const [r, g, b] = m.slice(0, 3).map((v) => {
      v /= 255;
      return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const contrast = (x, y) => (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05);
  const page = getComputedStyle(document.body); // --dh-bg and --dh-text, resolved
  const bg = luminance(page.backgroundColor), text = luminance(page.color);
  for (const seg of root.querySelectorAll(".seg:not(.held):not(.free)")) {
    const fill = luminance(getComputedStyle(seg).backgroundColor);
    if (fill === null) continue;
    seg.dataset.ink = contrast(fill, bg) > contrast(fill, text) ? "bg" : "text";
  }
}

function renderResidents(node, state) {
  const tbody = $("table.residents tbody", node);
  const rows = [...state.residents].sort((a, b) => b.vram_mb - a.vram_mb);
  const age = since(state.last_seen) ?? 0;
  fill(tbody, rows.length ? rows.map((r) => {
    const slot = slotFor(state.name, r.service);
    const idle = r.idle_s == null ? null : r.idle_s + age;
    const modelState = r.detail?.model_state;
    // "gpu" is loaded, the ordinary case: it reads busy or idle like any other resident.
    let st = r.busy ? "busy" : "idle";
    if (modelState === "cpu") st = "on CPU";
    else if (modelState === "unloaded") st = "unloaded";
    const left = r.expires_at ? -since(r.expires_at) : null;
    const exp = left == null ? "" : left > 365 * 86400 ? " · pinned" : ` · expires ${dur(left)}`;
    const pol = policyText(r.policy);
    const tenantNote = r.tenant ? `tenant ${r.tenant}: its own leases count this memory as theirs` : null;
    return el("tr", {},
      el("td", {}, el("span", { class: "sw", style: { "--c": colourVar(slot) }, "aria-hidden": "true" }), r.service),
      el("td", { text: r.model ?? "–" }),
      el("td", { class: "meta", title: tenantNote },
        r.tenant && r.tenant !== r.service ? `${r.source} · ${r.tenant}` : r.source, tenantNote ? touchHint(tenantNote) : null),
      el("td", { class: "num", text: gb(r.vram_mb) }),
      el("td", { class: "num", "data-idle": idle ?? "", "data-at": Date.now(), text: dur(idle) }),
      el("td", { class: `state ${r.busy ? "busy" : ""}`, title: r.policy?.note ?? null }, st + exp,
        pol ? el("span", { class: `svc-err ${r.policy.enforce ? "" : "would"}`, text: pol }) : null,
        r.policy?.note && !pol?.includes(r.policy.note) ? touchHint(r.policy.note) : null),
      evictCell(r));
  }) : noRows(7, state.reachable ? "Nothing loaded on this GPU right now." : "Not known while the agent is unreachable."));
}

// What the residency policy says: pinned, when idle-kill is due, what vramstoker does next ("would" while not enforced).
function policyText(p) {
  if (!p) return null;
  if (p.pinned) return p.enforce || !p.next ? "policy: pinned" : "policy: pinned (would set keep_alive -1)";
  const verb = { evict: "idle-kill", unload: "unload from CPU", restart: "restart", extend: "extend keep_alive", pin: "pin" }[p.next];
  if (verb) return p.enforce ? `policy: ${verb} now` : `policy: would ${verb}`;
  if (p.due_in_s != null) return `policy: idle-kill in ${dur(p.due_in_s)}${p.enforce ? "" : " (report-only)"}`;
  return p.note ? `policy: ${p.note}` : null;
}

// Residents vramstoker can evict: those read through an adapter, while they hold VRAM. Observed processes have none, and
// an external service, vLLM, SGLang or a llama-server that is not a router only when it is configured to be stopped (evict_by: stop),
// or, for a vLLM or SGLang, put to sleep (evict_by: sleep: the adapter marks its resident sleepable).
function evictCell(r) {
  const cell = el("td", { class: "actions" });
  const freed = ["unloaded", "cpu"].includes(r.detail?.model_state);
  const sleeps = ["vllm", "sglang"].includes(r.source) && r.detail?.sleepable === true;
  const fixed = (["external", "vllm", "sglang"].includes(r.source) && !sleeps) || (r.source === "llama-cpp" && r.detail?.server_mode !== "router");
  const stop = fixed && serviceById(r.service)?.evict_by === "stop";
  if (r.source === "process" || (fixed && !stop)) return cell;
  resultsOf(r.id, cell); // also once it is freed and has no button: the message says what the evict did
  if (freed) return cell;
  const btn = el("button", { type: "button", class: "btn ghost small", "data-act": "evict", text: stop ? "Stop" : "Evict", disabled: r.busy,
    title: r.busy ? "busy: vramstoker never interrupts work"
      : stop ? "stop its container: its clients fall back elsewhere; Warm starts it again"
      : sleeps ? "put it to sleep: its weights move to host RAM and it answers nothing until a lease or Warm wakes it"
      : "free its VRAM (to CPU where the service can, else unload)" });
  btn.addEventListener("click", () => runAction(`residents/${r.id.split("/").map(encodeURIComponent).join("/")}/evict`, r.id,
    btn, cell, { busyLabel: stop ? "Stopping…" : "Evicting…", summary: evictSummary }));
  cell.prepend(actionButton(btn, r.id), onceHint(btn.title));
  return cell;
}
const evictSummary = (b) => `${{ evict: "moved to CPU", stop: "stopped" }[b.action] ?? "unloaded"}: ${gb(b.before_mb - b.after_mb)} freed`
  + (b.residual_mb ? `, ${gb(b.residual_mb)} still held (restart frees it)` : "") + (b.confirmed ? "" : " (not confirmed)");

function warmCell(id) {
  const c = serviceById(id);
  const cell = el("td", { class: "actions" });
  if (!c || !(c.warm_path || c.container)) return cell;
  const btn = el("button", { type: "button", class: "btn ghost small", "data-act": "warm", text: "Warm", title: warmHint(c) });
  btn.addEventListener("click", () => runAction(`services/${encodeURIComponent(id)}/warm`, `warm:${id}`, btn, cell,
    { busyLabel: "Warming…", summary: warmSummary }));
  cell.append(actionButton(btn, `warm:${id}`), onceHint(btn.title));
  resultsOf(`warm:${id}`, cell);
  return cell;
}
const warmHint = (c) => [c.container && `starts ${c.container} if it is down${c.managed === false ? " (if its agent allows it)" : ""}`,
  c.warm_path && `then calls ${c.warm_path}`].filter(Boolean).join(", ");

const CROWDED = "the rest is held by what vramstoker cannot evict: pinned models, processes it does not manage, leftovers of unloaded ones";

function renderServices(node, state) {
  const tbody = $("table.services tbody", node);
  fill(tbody, state.services.length ? state.services.map((s) => {
    const c = serviceById(s.id);
    const q = s.queue_running == null && s.queue_pending == null ? "–" : `${s.queue_running ?? 0} / ${s.queue_pending ?? 0}`;
    const status = el("td", {}, el("span", { class: s.up ? "status-up" : "status-down", text: s.up ? "up" : "down" }),
      s.error ? el("span", { class: "svc-err", text: s.error }) : null,
      s.crowded_out ? el("span", { class: "svc-err alert", title: CROWDED, text: `needs ${gb(s.need_mb)}, only ${gb(s.room_mb)} can ever be free` }) : null,
      s.crowded_out ? onceHint(CROWDED) : null);
    return el("tr", {},
      el("td", {}, s.id, c?.origin === "tenant" ? el("span", { class: "sub", text: `registered by ${c.tenant}` }) : null),
      el("td", { class: "meta", text: s.adapter }), status,
      el("td", { class: "num", title: "running / pending", text: q }, q === "–" ? null : onceHint("running / pending")),
      warmCell(s.id));
  }) : noRows(5, "No services on this node. List ComfyUI, Ollama or others under services in vramstoker.yaml."));
}

function nodePressureRatio(state) {
  const L = state?.ledger;
  if (!L || !L.total_mb) return 0;
  return Math.max(0, Math.min(1, (L.total_mb - L.free_mb) / L.total_mb));
}

function buildItemCard(nodeName, item) {
  const isCollapsed = collapsedItems.has(item.key);
  const card = el("div", {
    class: "stoker-item",
    style: { "--item-edge": item.color },
    draggable: "true",
    "data-item-key": item.key,
    "data-node": nodeName,
  });
  const handle = el("span", { class: "drag-handle", title: "Drag to reorder item", "aria-hidden": "true" }, gripIcon());
  const toggleBtn = el("button", {
    type: "button", class: "icon-btn", "aria-label": isCollapsed ? "Expand item" : "Collapse item",
    title: isCollapsed ? "Expand details" : "Collapse details", text: isCollapsed ? "▸" : "▾",
  });
  const titleBtn = el("button", {
    type: "button", class: "stoker-item-title", text: item.name,
    title: `${item.name} (${item.kind})${item.detail ? ` — ${item.detail}` : ""}`,
  });
  const flip = () => {
    if (collapsedItems.has(item.key)) collapsedItems.delete(item.key);
    else collapsedItems.add(item.key);
    const st = nodes.get(nodeName);
    const nodeEl = document.getElementById(`node-${nodeName}`);
    if (st && nodeEl) renderStokerDeck(nodeEl, st);
  };
  toggleBtn.addEventListener("click", flip);
  titleBtn.addEventListener("click", flip);

  const head = el("div", { class: "stoker-item-head" },
    handle,
    el("span", { class: "stoker-dot", "data-s": item.status, title: `Status: ${item.status}` }),
    titleBtn,
    isCollapsed ? el("span", { class: "stoker-item-mb", text: item.mbLabel }) : null,
    toggleBtn);
  card.append(head);

  if (!isCollapsed) {
    const end = el("div", { class: "end" });
    if (item.actionEl) end.append(item.actionEl);
    card.append(resultsOf(item.actionKey, el("div", { class: "stoker-item-body" },
      el("div", { class: "stoker-item-detail", text: item.detail || "–", title: item.detail || "" }),
      el("div", { class: "stoker-item-foot" },
        el("span", { class: "stoker-item-mb", text: item.mbLabel }),
        el("div", { class: "mid" }, kindBadge(item.kind)),
        end))));
  }

  // Drag-and-drop reorder within the same GPU card
  card.addEventListener?.("dragstart", (e) => {
    e.stopPropagation?.();
    dragState = { kind: "item", node: nodeName, key: item.key };
    card.classList?.add("dragging");
  });
  card.addEventListener?.("dragend", () => {
    card.classList?.remove("dragging");
    document.querySelectorAll?.(".drop-target").forEach((n) => n.classList?.remove("drop-target"));
    dragState = null;
  });
  card.addEventListener?.("dragover", (e) => {
    if (dragState?.kind === "item" && dragState.node === nodeName && dragState.key !== item.key) {
      e.preventDefault?.();
      e.stopPropagation?.();
      card.classList?.add("drop-target");
    }
  });
  card.addEventListener?.("dragleave", () => card.classList?.remove("drop-target"));
  card.addEventListener?.("drop", (e) => {
    if (dragState?.kind !== "item" || dragState.node !== nodeName || dragState.key === item.key) return;
    e.preventDefault?.();
    e.stopPropagation?.();
    card.classList?.remove("drop-target");
    const list = itemOrders.get(nodeName) ?? [];
    const from = list.indexOf(dragState.key);
    const to = list.indexOf(item.key);
    if (from > -1 && to > -1) {
      const [moved] = list.splice(from, 1);
      list.splice(to, 0, moved);
      itemOrders.set(nodeName, list);
      const st = nodes.get(nodeName);
      const nodeEl = document.getElementById(`node-${nodeName}`);
      if (st && nodeEl) renderStokerDeck(nodeEl, st);
    }
  });
  return card;
}

function collectNodeItems(state) {
  const items = [];
  const age = since(state.last_seen) ?? 0;
  for (const r of [...state.residents].sort((a, b) => b.vram_mb - a.vram_mb)) {
    const slot = slotFor(state.name, r.service);
    const modelState = r.detail?.model_state;
    const st = modelState === "cpu" || modelState === "unloaded" ? "idle" : r.busy ? "busy" : "ok";
    const idle = r.idle_s == null ? null : r.idle_s + age;
    const detail = [r.source, r.tenant && r.tenant !== r.service ? `tenant ${r.tenant}` : null,
      idle != null ? `idle ${dur(idle)}` : null, st === "busy" ? "busy" : modelState].filter(Boolean).join(" · ");
    const freed = ["unloaded", "cpu"].includes(modelState);
    const sleeps = ["vllm", "sglang"].includes(r.source) && r.detail?.sleepable === true;
    const fixed = (["external", "vllm", "sglang"].includes(r.source) && !sleeps) || (r.source === "llama-cpp" && r.detail?.server_mode !== "router");
    const stop = fixed && serviceById(r.service)?.evict_by === "stop";
    let actionEl = null;
    if (r.source !== "process" && (!fixed || stop) && !freed) {
      const btn = el("button", {
        type: "button", class: "icon-btn bordered evict", "data-act": "evict", disabled: r.busy,
        title: r.busy ? "busy: vramstoker never interrupts work" : stop ? "Stop container" : sleeps ? "Put to sleep" : "Evict from VRAM",
        "aria-label": stop ? "Stop" : "Evict",
      }, svgMarkup(13, 13, `<path d="M8 2.5L3 8h10L8 2.5z"/><path d="M3 11.5h10"/>`));
      btn.addEventListener("click", () => runAction(`residents/${r.id.split("/").map(encodeURIComponent).join("/")}/evict`, r.id,
        btn, btn.parentElement, { busyLabel: "…", summary: evictSummary }));
      actionEl = actionButton(btn, r.id);
    }
    items.push({
      key: `r:${r.id}`, actionKey: r.id, kind: "Resident", name: r.model ? `${r.model}` : r.service,
      mbLabel: r.vram_mb > 0 ? gb(r.vram_mb) : "idle", color: colourVar(slot),
      status: st, detail, actionEl,
    });
  }
  for (const s of state.services) {
    const slot = slotFor(state.name, s.id);
    const c = serviceById(s.id);
    const q = s.queue_running == null && s.queue_pending == null ? null : `queue ${s.queue_running ?? 0}/${s.queue_pending ?? 0}`;
    const detail = [s.adapter, s.up ? "up" : "down", q, s.error || null, s.crowded_out ? `needs ${gb(s.need_mb)}` : null].filter(Boolean).join(" · ");
    let actionEl = null;
    if (c && (c.warm_path || c.container)) {
      const btn = el("button", {
        type: "button", class: "icon-btn bordered warm", "data-act": "warm",
        title: warmHint(c) || "Warm service", "aria-label": "Warm",
      }, powerIcon());
      btn.addEventListener("click", () => runAction(`services/${encodeURIComponent(s.id)}/warm`, `warm:${s.id}`,
        btn, btn.parentElement, { busyLabel: "…", summary: warmSummary }));
      actionEl = actionButton(btn, `warm:${s.id}`);
    }
    items.push({
      key: `s:${s.id}`, actionKey: `warm:${s.id}`, kind: "Service", name: s.id,
      mbLabel: s.up ? "up" : "down", color: colourVar(slot),
      status: !s.up ? "bad" : s.crowded_out ? "warn" : "ok", detail, actionEl,
    });
  }
  for (const l of leases.values()) {
    if (l.node !== state.name) continue;
    const from = l.granted_at ?? l.created_at;
    const stalled = l.state === "granted" && Boolean(l.stalled_at);
    const flags = [
      stalled ? `stalled (${dur(since(l.active_at ?? l.granted_at))} idle)` : null,
      l.yield_requested ? "asked to yield" : null,
      l.fits === false ? "over limit" : null,
    ];
    const detail = [`${l.priority}`, dur(since(from)), ...flags, l.reason || null].filter(Boolean).join(" · ");
    items.push({
      key: `l:${l.lease_id}`, kind: "Lease", name: `${l.tenant} · ${l.target}`,
      mbLabel: l.vram_mb ? gb(l.vram_mb) : l.state, color: "var(--dh-success)",
      status: stalled || l.yield_requested || l.fits === false ? "warn" : l.state === "queued" ? "idle" : "busy",
      detail, actionEl: null,
    });
  }
  const existing = itemOrders.get(state.name) ?? [];
  const keySet = new Set(items.map((i) => i.key));
  const merged = [...existing.filter((k) => keySet.has(k)), ...items.map((i) => i.key).filter((k) => !existing.includes(k))];
  itemOrders.set(state.name, merged);
  const byKey = new Map(items.map((i) => [i.key, i]));
  return merged.map((k) => byKey.get(k));
}

function renderStokerDeck(node, state) {
  const deck = $(".stoker-deck", node);
  if (!deck) return;
  const items = collectNodeItems(state);
  if (!items.length) {
    deck.replaceChildren(el("div", { class: "stoker-empty", text: state.reachable ? "Nothing loaded on this GPU right now." : "Not known while the agent is unreachable." }));
    return;
  }
  deck.replaceChildren(...items.map((it) => buildItemCard(state.name, it)));
}

function sortedNodeNames() {
  const present = order.filter((n) => nodes.has(n));
  if (gpuSort === "vram-free") present.sort((a, b) => (nodes.get(b).ledger?.free_mb ?? -1) - (nodes.get(a).ledger?.free_mb ?? -1));
  else if (gpuSort === "pressure") present.sort((a, b) => nodePressureRatio(nodes.get(b)) - nodePressureRatio(nodes.get(a)));
  else if (gpuSort === "name") present.sort((a, b) => a.localeCompare(b));
  return present;
}

function applyGpuSort() {
  const main = $("#nodes");
  if (!main) return;
  const names = sortedNodeNames();
  const count = names.length;
  main.dataset.count = count <= 1 ? "1" : count <= 4 ? String(count) : "more";
  const tb = $("#gpu-toolbar");
  if (tb) tb.hidden = count === 0;
  for (const name of names) {
    const elNode = document.getElementById(`node-${name}`);
    if (elNode) main.append(elNode);
  }
}

function syncNodeCollapse(node, name) {
  const collapsed = collapsedGpus.has(name);
  node.dataset.collapsed = String(collapsed);
  const t = $(".node-toggle", node);
  if (t) {
    t.textContent = collapsed ? "▸" : "▾";
    t.title = collapsed ? "Expand card" : "Collapse card";
    t.setAttribute("aria-label", collapsed ? "Expand card" : "Collapse card");
  }
  $(".node-title-btn", node)?.setAttribute("aria-expanded", String(!collapsed));
}

function openSoloModal(name) {
  soloNode = name;
  renderSoloModal();
  const dlg = $("#solo-dialog");
  if (dlg && !dlg.open) dlg.showModal?.();
}

function renderSoloModal() {
  const dlg = $("#solo-dialog");
  if (!dlg || !soloNode) return;
  const state = nodes.get(soloNode);
  if (!state) return;
  const names = sortedNodeNames();
  const idx = names.indexOf(soloNode);
  const prevName = names[(idx - 1 + names.length) % names.length];
  const nextName = names[(idx + 1) % names.length];
  const L = state.ledger;
  const used = L ? Math.max(0, L.total_mb - L.free_mb) : 0;
  const pressure = nodePressureRatio(state);
  const card = el("article", { class: "node solo-card", "data-reachable": String(state.reachable), "data-pressure": pressure >= 0.9 ? "bad" : pressure >= 0.78 ? "warn" : "ok" });
  const nav = el("div", { class: "solo-nav" });
  if (names.length > 1) {
    const prevBtn = el("button", { type: "button", class: "icon-btn bordered", text: "← Prev", title: `Previous GPU: ${prevName}` });
    const nextBtn = el("button", { type: "button", class: "icon-btn bordered", text: "Next →", title: `Next GPU: ${nextName}` });
    prevBtn.addEventListener("click", () => { soloNode = prevName; renderSoloModal(); });
    nextBtn.addEventListener("click", () => { soloNode = nextName; renderSoloModal(); });
    nav.append(prevBtn, nextBtn);
  }
  const closeBtn = el("button", { type: "button", class: "icon-btn bordered", text: "✕", "aria-label": "Close solo view", title: "Close (Esc)" });
  closeBtn.addEventListener("click", () => { soloNode = null; dlg.close?.(); });
  nav.append(closeBtn);

  card.append(el("div", { class: "io-bracket", "aria-hidden": "true" }, el("span"), el("span")));
  card.append(el("header", { class: "solo-head" },
    el("div", { style: { display: "flex", "align-items": "center", gap: ".65rem", "min-width": "0" } },
      el("div", { class: "die-badge", "aria-hidden": "true" }),
      el("div", { style: { "min-width": "0" } },
        el("h2", { id: "solo-title", class: "node-name", text: state.name, title: state.name }),
        el("div", { class: "node-sub", text: [nodeIp(state), state.gpu?.name, `${idx + 1} / ${names.length}`].filter(Boolean).join(" · ") }))),
    nav));

  const body = el("div", { class: "pcb-well solo-body", style: { "--pcb-x": "-110px", "--pcb-y": "-70px" } });
  if (L?.total_mb) {
    const bar = el("div", { class: "seg-bar", role: "img" });
    for (const p of segments(state)) {
      const share = p.mb / L.total_mb;
      bar.append(el("div", { class: `seg ${p.cls}`, style: { "--c": p.c ?? "", "flex-basis": `calc(${(share * 100).toFixed(3)}% - 2px)` }, title: `${p.name}: ${gb(p.mb)}` }));
    }
    body.append(el("div", { class: "seg-wrap" }, bar, el("div", { class: "vram-inline-label", "aria-hidden": "true" }, el("span", { text: `${gb(used)} / ${gb(L.total_mb)} (${pct(used, L.total_mb)})` }))));
  }
  const tiles = el("div", { class: "tiles four" });
  if (L?.total_mb) tiles.append(tile("Free VRAM", gb(L.free_mb), null, vramIcon(), utilColor(pressure)));
  if (state.gpu?.temp_c != null) tiles.append(tile("Temp", `${Math.round(state.gpu.temp_c)}°C`, null, tempIcon(), utilColor((state.gpu.temp_c - 35) / 50)));
  if (state.gpu?.power_w != null) tiles.append(tile("Power", `${Math.round(state.gpu.power_w)} W`, null, powerIcon(), utilColor(state.gpu.power_w / 350)));
  if (state.gpu?.util_pct != null) tiles.append(tile("Compute", `${state.gpu.util_pct}%`, null, computeIcon(), utilColor(state.gpu.util_pct / 100)));
  if (tiles.childNodes.length) body.append(tiles);

  const deck = el("div", { class: "stoker-deck" });
  const prevCollapsed = new Set(collapsedItems);
  const items = collectNodeItems(state);
  for (const it of items) collapsedItems.delete(it.key);
  deck.append(...(items.length ? items.map((it) => buildItemCard(state.name, it)) : [el("div", { class: "stoker-empty", text: "Nothing loaded on this GPU right now." })]));
  collapsedItems.clear();
  for (const k of prevCollapsed) collapsedItems.add(k);
  body.append(deck);
  card.append(body);
  dlg.replaceChildren(card);
}

function wireNodeControls(node, name) {
  const handle = $(".drag-handle", node);
  if (handle && !handle.childNodes.length) handle.append(gripIcon());
  const soloBtn = $(".node-solo", node);
  if (soloBtn) { soloBtn.replaceChildren(soloIcon()); soloBtn.addEventListener("click", (e) => { e.stopPropagation?.(); openSoloModal(name); }); }
  const soloFoot = $(".node-solo-foot", node);
  if (soloFoot) { soloFoot.replaceChildren(soloIcon()); soloFoot.addEventListener("click", (e) => { e.stopPropagation?.(); openSoloModal(name); }); }
  const toggle = () => {
    userTouchedCollapse.add(name);
    if (collapsedGpus.has(name)) collapsedGpus.delete(name);
    else collapsedGpus.add(name);
    syncNodeCollapse(node, name);
    savePrefs();
  };
  $(".node-toggle", node)?.addEventListener("click", (e) => { e.stopPropagation?.(); toggle(); });
  $(".node-title-btn", node)?.addEventListener("click", toggle);
  node.addEventListener?.("dragstart", () => { dragState = { kind: "gpu", name }; node.classList?.add("dragging"); });
  node.addEventListener?.("dragend", () => {
    node.classList?.remove("dragging");
    document.querySelectorAll?.(".drop-target").forEach((n) => n.classList?.remove("drop-target"));
    dragState = null;
  });
  node.addEventListener?.("dragover", (e) => {
    if (dragState?.kind === "gpu" && dragState.name !== name) { e.preventDefault?.(); node.classList?.add("drop-target"); }
  });
  node.addEventListener?.("dragleave", () => node.classList?.remove("drop-target"));
  node.addEventListener?.("drop", (e) => {
    if (dragState?.kind !== "gpu" || dragState.name === name) return;
    e.preventDefault?.();
    node.classList?.remove("drop-target");
    const from = order.indexOf(dragState.name);
    const to = order.indexOf(name);
    if (from > -1 && to > -1) {
      const [moved] = order.splice(from, 1);
      order.splice(to, 0, moved);
      gpuSort = "custom";
      const sel = $("#gpu-sort");
      if (sel) sel.value = "custom";
      savePrefs();
      applyGpuSort();
    }
  });
}

function renderNode(state) {
  let node = document.getElementById(`node-${state.name}`);
  if (!node) {
    node = $("#card-tpl").content.firstElementChild.cloneNode(true);
    node.id = `node-${state.name}`;
    for (const wrap of node.querySelectorAll(".table-wrap")) {
      wrap.setAttribute("aria-label", `${state.name} ${$("caption", wrap).textContent.toLowerCase()}`);
    }
    wireNodeControls(node, state.name);
    placeNode(node, state.name);
  }
  seedColours(state);
  const pressure = nodePressureRatio(state);
  node.dataset.reachable = String(state.reachable);
  node.dataset.pressure = pressure >= 0.9 ? "bad" : pressure >= 0.78 ? "warn" : "ok";
  const [pcbX, pcbY] = PCB_SLICES[Math.max(0, order.indexOf(state.name)) % PCB_SLICES.length];
  const well = $(".pcb-well", node);
  if (well?.style?.setProperty) { well.style.setProperty("--pcb-x", pcbX); well.style.setProperty("--pcb-y", pcbY); }

  const nameEl = $(".node-name", node);
  nameEl.textContent = state.name;
  nameEl.title = state.name;
  const ip = nodeIp(state);
  const ipEl = $(".node-ip", node);
  if (ipEl) { ipEl.textContent = ip; ipEl.title = state.agent_url ?? ip; }
  const gpuEl = $(".gpu", node);
  gpuEl.textContent = state.gpu ? `${state.gpu.name} · ${gb(state.gpu.total_mb)}` : "";
  gpuEl.title = gpuEl.textContent;
  const reach = $(".reach", node);
  reach.dataset.state = state.reachable ? "ok" : "bad";
  reach.textContent = state.reachable ? "agent up" : "agent unreachable";
  $(".origin", node).hidden = nodeOrigin(state.name) !== "agent";
  const seen = $(".seen", node);
  seen.dataset.since = state.last_seen ?? "";
  seen.textContent = state.last_seen ? `seen ${dur(since(state.last_seen))} ago` : "never seen";
  const idFoot = $(".node-id", node);
  if (idFoot) { idFoot.textContent = state.name; idFoot.title = [state.name, ip].filter(Boolean).join(" · "); }
  const problems = agentProblems(state);
  const err = $(".node-error", node);
  err.hidden = !problems.length;
  err.replaceChildren(...problems.map((p) => el("p", {}, el("strong", { text: p.what }), ` ${p.fix} `,
    el("a", { href: TROUBLESHOOTING, target: "_blank", rel: "noopener", text: "Troubleshooting" }),
    el("code", { class: "raw", text: p.raw }))));

  // Auto-collapse healthy cards when user has 7+ GPUs (never overrides manual choice)
  if (nodes.size >= 7 && !userTouchedCollapse.has(state.name)) {
    if (state.reachable && pressure < 0.78) collapsedGpus.add(state.name);
    else collapsedGpus.delete(state.name);
  }
  syncNodeCollapse(node, state.name);

  // Centered LCD telemetry tiles (Temp, Power, Compute — with utilisation color gradient)
  const L = state.ledger;
  const tiles = [];
  if (state.gpu?.temp_c != null) tiles.push(tile("Temp", `${Math.round(state.gpu.temp_c)}°C`, null, tempIcon(), utilColor((state.gpu.temp_c - 35) / 50)));
  if (state.gpu?.power_w != null) tiles.push(tile("Power", `${Math.round(state.gpu.power_w)} W`, null, powerIcon(), utilColor(state.gpu.power_w / 350)));
  if (state.gpu?.util_pct != null) tiles.push(tile("Compute", `${state.gpu.util_pct}%`, null, computeIcon(), utilColor(state.gpu.util_pct / 100)));
  if (!tiles.length && L) {
    const used = L.total_mb - L.free_mb;
    tiles.push(tile("VRAM used", gb(used), `${pct(used, L.total_mb)}`, vramIcon(), utilColor(pressure)));
    tiles.push(tile("Admissible", gb(L.admissible_mb), null, null, utilColor(pressure)));
    tiles.push(tile("Residents", String(state.residents.length), null));
  }
  $(".tiles", node).replaceChildren(...tiles);

  renderBar(node, state);
  renderResidents(node, state);
  renderServices(node, state);
  renderLeases(state.name);
  renderStokerDeck(node, state);
  applyGpuSort();
  if (soloNode === state.name) renderSoloModal();
}

// What the node's agent cannot do, worded as what to check. The raw error stays visible for a bug report.
// An older broker sends only `error` (unreachable, else NVML's), never nvml_error or docker_error.
function agentProblems(s) {
  const out = [];
  if (!s.reachable) {
    out.push({ what: `The broker cannot reach this node's agent at ${s.agent_url}.`,
      fix: "Check that the agent is running and listens on an address the broker can reach.", raw: s.error ?? "unreachable" });
    return out;
  }
  const nvml = s.nvml_error ?? s.error;
  if (nvml) {
    out.push(/LibraryNotFound|DriverNotLoaded|NoPermission|NotSupported/.test(nvml)
      ? { what: "The agent cannot see the NVIDIA driver, so there is no GPU reading.",
        fix: "Check that nvidia-smi works on the host; in Docker, that the NVIDIA Container Toolkit is installed and the agent gets the GPU.", raw: nvml }
      : { what: "The agent could not read the GPU through NVML.", fix: "Its next poll retries; if this stays, check the driver.", raw: nvml });
  }
  if (s.docker_error) {
    out.push({ what: "The agent cannot reach Docker, so GPU processes show by PID and containers cannot be started or stopped.",
      fix: "Mount /var/run/docker.sock into the agent, or ignore this if nothing on this host runs in Docker.", raw: s.docker_error });
  }
  return out;
}

// Progress is what the caller reports with its heartbeat (cortex GpuLease.report_progress); the broker only relays it.
function progressCell(l) {
  if (l.state !== "granted" || (l.progress == null && !l.stage)) return el("td", { class: "meta", text: "–" });
  const p = l.progress;
  const elapsed = since(l.granted_at);
  // Linear ETA from the grant: rough, and only once there is enough done to extrapolate from.
  const left = p != null && p >= 0.05 && p < 1 && elapsed != null ? (elapsed * (1 - p)) / p : null;
  const label = [p != null ? `${Math.round(p * 100)}%` : null, left != null ? `~${dur(left)} left` : null]
    .filter(Boolean).join(" · ");
  return el("td", { class: "progress-cell" },
    p != null ? el("div", { class: "progress", role: "progressbar", "aria-valuemin": 0, "aria-valuemax": 100,
      "aria-valuenow": Math.round(p * 100), "aria-label": `${l.tenant} progress` },
      el("div", { class: "fill", style: { width: `${(p * 100).toFixed(1)}%` } })) : null,
    label ? el("span", { class: "sub", text: label }) : null,
    l.stage ? el("span", { class: "svc-err", text: l.stage, title: l.stage }) : null);
}

/** The leases on node *name*, on its card; those on no node (null) in a table of their own, shown while there are any. */
function renderLeases(name) {
  const node = name == null ? $("#unplaced") : document.getElementById(`node-${name}`);
  if (!node) return;
  // Granted first, by arrival; then the queued ones in the order the broker says it will serve them (`position`).
  const rows = [...leases.values()].filter((l) => (l.node ?? null) === (name ?? null)).sort((a, b) =>
    (a.state === "queued") - (b.state === "queued") || (a.position ?? Infinity) - (b.position ?? Infinity)
      || Date.parse(a.created_at) - Date.parse(b.created_at));
  fill($("table.leases tbody", node), rows.length ? rows.map((l) => {
    const from = l.granted_at ?? l.created_at;
    // fits=false: admission would have refused it. Observe-only grants it anyway; the row says so.
    const over = l.fits === false;
    // stalled_at: heartbeating, yet no GPU work under the lease for lease_stall_s (a keepalive that outlived its job).
    const stalled = l.state === "granted" && l.stalled_at;
    const st = l.state === "queued" ? "queued" : stalled ? "granted · stalled" : over ? "granted · over" : "granted";
    const stall = stalled
      ? [`no GPU activity for ${dur(since(l.active_at ?? l.granted_at))}`, l.yield_requested && "asked to yield"]
        .filter(Boolean).join(" · ")
      : null;
    const room = l.admissible_mb != null && `${gb(l.admissible_mb)} admissible at grant`;
    const why = [l.reason, l.caller && `caller ${l.caller}`, room].filter(Boolean).join(" · ");
    // What the row does not already print: the caller is under the tenant, and a queued lease prints its reason.
    const unsaid = [l.state !== "queued" && l.reason, room].filter(Boolean).join(" · ");
    // Size: weights the service keeps after the lease vs the working set held only while it runs, and what the
    // caller says it really peaked at (heartbeats), so a manifest that over- or under-asks shows.
    const split = l.model_mb ? `${gb(l.model_mb)} model · ${gb(l.vram_mb - l.model_mb)} work` : null;
    // peak_source "broker": the caller could not say (a container cannot see its host PID), so vramstoker filled in what its
    // tenant's own processes held on the node during the lease: the process total, shared by concurrent leases.
    const peak = l.peak_vram_mb != null ? `peak ${gb(l.peak_vram_mb)}${l.peak_source === "broker" ? " (seen by vramstoker)" : ""}` : null;
    return el("tr", {},
      el("td", {}, `${l.tenant} · `, el("span", { class: "meta", text: l.kind }),
        l.caller ? el("span", { class: "svc-err", text: l.caller, title: l.caller }) : null),
      el("td", { text: l.target }),
      el("td", { class: "meta", text: l.priority + (l.preemptible ? " · preemptible" : "") }),
      el("td", { class: "num" }, l.vram_mb ? gb(l.vram_mb) : "–",
        split || peak ? el("span", { class: "sub", text: [split, peak].filter(Boolean).join(" · ") }) : null),
      el("td", { class: "num", "data-idle": since(from) ?? "", "data-at": Date.now(), text: dur(since(from)) }),
      progressCell(l),
      el("td", { class: `state ${over || stalled ? "busy" : ""}`, title: why || null }, st,
        stall ? el("span", { class: "svc-err", text: stall }) : null,
        l.state === "queued" && l.position != null ? el("span", { class: "svc-err", text: `#${l.position + 1} in queue` }) : null,
        // A queued lease says what it waits for (evicting X, waiting for N MB): the point of looking at the queue.
        l.state === "queued" && l.reason ? el("span", { class: "svc-err", text: l.reason }) : null,
        unsaid ? touchHint(unsaid) : null));
  }) : noRows(7, "No leases. A job that asks vramstoker for GPU memory before it starts shows up here."));
  if (name == null) {
    node.hidden = !rows.length;
    return;
  }
  renderSummary();
  const st = nodes.get(name);
  if (st) renderStokerDeck(node, st);
}

function showNoNodes() {
  let p = $("#placeholder");
  if (!p) $("#nodes").append((p = el("p", { class: "empty", id: "placeholder" })));
  p.classList.add("first-run");
  p.replaceChildren(
    el("strong", { text: "No GPU hosts yet." }),
    " vramstoker watches GPUs through an agent on each host. List a node in vramstoker.yaml, or start an agent with this broker's URL and it announces itself. ",
    el("a", { href: "#connect", class: "btn", "data-show": "add-host", text: "Add a GPU host" }));
}

function placeNode(node, name) {
  const main = $("#nodes");
  $("#placeholder")?.remove();
  const idx = order.indexOf(name);
  const after = order.slice(idx + 1).map((n) => document.getElementById(`node-${n}`)).find(Boolean);
  main.insertBefore(node, after ?? null);
}

// One card per node above the detail: how full it is, its leases, and anything that needs a look. Links to the node.
function renderSummary() {
  const cards = order.filter((n) => nodes.has(n)).map((name) => {
    const s = nodes.get(name);
    const L = s.ledger;
    const mine = [...leases.values()].filter((l) => l.node === name);
    const granted = mine.filter((l) => l.state === "granted").length;
    const queued = mine.length - granted;
    const crowded = s.services.filter((x) => x.crowded_out).map((x) => x.id);
    const down = s.services.filter((x) => !x.up).map((x) => x.id);
    const mini = el("div", { class: "mini", "aria-hidden": "true" });
    if (L?.total_mb) {
      for (const p of segments(s)) {
        if (p.cls === "free" || p.cls === "held") continue;
        mini.append(el("span", { class: p.cls, style: { "--c": p.c ?? "", "flex-basis": `${(p.mb / L.total_mb) * 100}%` } }));
      }
    }
    const used = L ? L.total_mb - L.free_mb : null;
    const notes = [
      granted || queued ? `${granted} granted${queued ? `, ${queued} queued` : ""}` : "no leases",
      down.length ? el("span", { class: "alert", text: `down: ${down.join(", ")}` }) : null,
      crowded.length ? el("span", { class: "alert", text: `crowded out: ${crowded.join(", ")}` }) : null,
    ].filter(Boolean).flatMap((n, i) => (i ? [" · ", n] : [n]));
    return el("a", { class: "sum", href: `#node-${name}`, "data-reachable": String(s.reachable),
      "aria-label": `${name}: ${s.reachable ? (L ? `${gb(used)} of ${gb(L.total_mb)} used` : "up") : "agent unreachable"}` },
      el("div", { class: "top" }, el("span", { class: "name", text: name }),
        s.reachable ? null : el("span", { class: "pill", "data-state": "bad", text: "unreachable" }),
        el("span", { class: "meta", text: L ? `${gb(used)} / ${gb(L.total_mb)}` : "–" })),
      mini, el("div", { class: "notes" }, ...notes));
  });
  $("#summary").replaceChildren(...cards);
  const alerts = [...nodes.values()].some((s) => !s.reachable || s.services.some((x) => x.crowded_out));
  const count = $("#count-gpus");
  count.textContent = nodes.size ? String(nodes.size) : "";
  count.toggleAttribute("data-alert", alerts);
}

function renderAgents() {
  const all = [...nodes.values()];
  const up = all.filter((n) => n.reachable).length;
  const pill = $("#agents");
  pill.textContent = `${up}/${all.length || order.length} agents`;
  pill.dataset.state = !all.length ? "unknown" : up === all.length ? "ok" : up ? "warn" : "bad";
}

// ---------- rendering: services, tenants, nodes (the registry) ----------
const nodeOrigin = (name) => registry?.nodes?.find((n) => n.name === name)?.origin;
const serviceState = (s) => nodes.get(s.node)?.services.find((x) => x.id === s.id);

const NO_CONTAINERS = "the agent has not listed its containers (unreachable, or older than this broker)";
const APPROVE_HINT = "let its services have their tenants' admin tokens";
const FORGET_TENANT_HINT = "drop its registration and services now; a running client registers again on its next renewal";

function renderRegistry() {
  if (!services || !registry) return;
  const cnt = $("#count-services");
  cnt.textContent = String(services.length);
  cnt.toggleAttribute("data-alert", services.some((s) => s.approved === false) || registry.tenants.some((t) => t.placements.some((p) => p.reason))
    || registry.nodes.some((n) => n.refused));

  fill($("table.services-all tbody"), services.length ? services.map((s) => {
    const st = serviceState(s);
    const origin = s.origin === "tenant"
      ? el("td", {}, el("span", { class: "chip tenant", text: "registered" }),
        el("span", { class: "sub", text: s.tenant }), s.lapsed ? el("span", { class: "svc-err alert", text: "lapsed: kept while its container exists" }) : null)
      : el("td", {}, el("span", { class: "chip", text: s.origin === "operator" ? "added here" : "config" }));
    const status = s.approved === false
      ? el("td", {}, el("span", { class: "svc-err alert", text: "awaiting an operator's approval" }))
      : st
      ? el("td", {}, el("span", { class: st.up ? "status-up" : "status-down", text: st.up ? "up" : "down" }),
        st.crowded_out ? el("span", { class: "svc-err alert", text: `crowded out: needs ${gb(st.need_mb)}` }) : null)
      : el("td", { class: "meta", text: "not polled yet" });
    const control = [
      s.managed === true ? "agent can start it" : s.managed === false ? "agent won't start it" : null,
      s.admin_token === true ? "admin token" : s.admin_token === false ? "no admin token" : null,
    ].filter(Boolean);
    return el("tr", {},
      el("td", {}, s.id, s.serves?.length ? el("span", { class: "sub", text: `also answers ${s.serves.join(", ")}` }) : null),
      el("td", { text: s.node }),
      origin,
      el("td", {}, el("code", { text: s.base_url }), s.container ? el("span", { class: "sub", text: `container ${s.container}` }) : null),
      status,
      el("td", { class: "meta" }, s.adapter, ...control.map((t) => el("span", { class: "sub", text: t }))),
      warmCell(s.id));
  }) : noRows(7, "No services yet. List one in vramstoker.yaml, or add one on the Manage tab."));

  fill($("table.tenants tbody"), registry.tenants.length ? registry.tenants.map((t) => {
    const cell = el("td", { class: "actions" });
    const btn = el("button", { type: "button", class: "btn ghost small", text: "Forget", title: FORGET_TENANT_HINT });
    btn.addEventListener("click", () => forget(`tenants/${encodeURIComponent(t.tenant)}?purge=true`, `tenant:${t.tenant}`, btn, cell,
      `Forget ${t.tenant}?`, `Its registration and the ${t.placements.filter((p) => p.service).length} service(s) it brought go now. If it is still running it registers again within five minutes.`));
    cell.append(btn, onceHint(btn.title));
    const pending = t.placements.filter((p) => p.approved === false);
    if (pending.length) {
      // The ids on these rows: the broker refuses if a service has changed since (ADR-0025).
      const ok = el("button", { type: "button", class: "btn small", "data-needs": "operator", text: "Approve",
        title: "let vramstoker send requests to the services listed, at these addresses and paths, and give them the leases named" });
      ok.addEventListener("click", () => approveTenant(t.tenant, pending, ok, cell));
      const hint = onceHint(ok.title);
      hint.dataset.needs = "operator"; // hidden with its button (app.css)
      cell.prepend(ok, hint);
    }
    const prevApproval = lastResult.get(`approve:${t.tenant}`);
    if (prevApproval) cell.append(prevApproval.cloneNode(true));
    return el("tr", {},
      el("td", {}, t.tenant, t.repo ? el("span", { class: "sub", text: t.repo }) : null),
      el("td", {}, t.placements.length
        ? el("ul", { class: "placements" }, ...t.placements.map((p) => el("li", {},
          el("strong", { text: p.resident }), " → ",
          p.service ? `${p.node}/${p.service}` : p.covered_by ? `${p.node}: read by config's ${p.covered_by}` : el("span", { class: "why", text: p.reason }),
          p.approved === false ? approvalDetail(p) : null)))
        : el("span", { class: "meta", text: "no residents (leases only)" })),
      el("td", { class: "meta", text: t.kinds.join(", ") || "–" }),
      el("td", { class: "num" }, `${dur(since(t.seen_at))} ago`,
        t.lapsed ? el("span", { class: "sub", text: "lapsed" }) : null,
        t.needs_admin_token && !t.admin_token ? el("span", { class: "sub alert", text: "no admin token: its admin routes will refuse vramstoker" }) : null),
      cell);
  }) : registry.locked ? [lockedRow(5)]
    : noRows(5, "No tenant has registered yet. Services register when their cortex client starts, or with their first lease."));

  fill($("table.node-list tbody"), registry.nodes.length ? registry.nodes.map((n) => {
    const cell = el("td", { class: "actions" });
    if (n.origin === "agent") {
      if (n.approved === false) {
        // For the address on this row: the broker refuses if another agent has taken the name since (ADR-0021).
        const ok = el("button", { type: "button", class: "btn small", "data-needs": "operator", text: "Approve",
          title: APPROVE_HINT });
        ok.addEventListener("click", () => approveNode(n, ok, cell));
        const hint = onceHint(APPROVE_HINT);
        hint.dataset.needs = "operator"; // hidden with its button (app.css)
        cell.append(ok, hint);
      }
      // The operator's: a forgotten name is free for any agent to announce elsewhere (ADR-0020).
      const btn = el("button", { type: "button", class: "btn ghost small", "data-needs": "operator", text: "Forget" });
      btn.addEventListener("click", () => forget(`nodes/${encodeURIComponent(n.name)}`, `node:${n.name}`, btn, cell,
        `Forget node ${n.name}?`, "vramstoker stops polling it and its services. If its agent is still running it announces itself again within a minute.", "operator"));
      cell.append(btn);
      // Kept across the reload approveNode does, so a 409 (the node moved) stays beside the new address it names.
      const prev = lastResult.get(`node:${n.name}`);
      if (prev) cell.append(prev.cloneNode(true));
    }
    const st = nodes.get(n.name);
    return el("tr", {},
      el("td", {}, n.name, st?.gpu ? el("span", { class: "sub", text: st.gpu.name }) : null),
      el("td", {}, registry.locked ? el("span", { class: "meta", text: "–" })
        : el("span", { class: n.origin === "agent" ? "chip tenant" : "chip",
          text: { agent: "announced", operator: "added here" }[n.origin] ?? "config" })),
      el("td", {}, el("code", { text: n.agent_url }),
        st ? el("span", { class: `sub ${st.reachable ? "status-up" : "status-down"}`, text: st.reachable ? "up" : "unreachable" }) : null,
        n.approved === false ? el("span", { class: "sub alert", text: "not approved: its services get no admin token" }) : null,
        n.refused ? refusedNote(n.refused) : null),
      // Locked rows come from /nodes, which carries no container count: that says nothing about the agent.
      el("td", { class: "num", text: n.containers ?? "–", title: n.containers == null && !registry.locked ? NO_CONTAINERS : null },
        n.containers == null && !registry.locked ? onceHint(NO_CONTAINERS) : null),
      cell);
  }) : noRows(5, "No GPU hosts yet. Add one on the Connect tab."));
}

// The last agent that asked for this node's name from another address (/registry `refused`), kept until a Forget.
const refusedNote = (r) => el("span", { class: "sub alert" }, "refused an announcement from ", el("code", { text: r.agent_url }),
  ` ${dur(since(r.at))} ago${r.count > 1 ? ` (${r.count} refused in all)` : ""}. If this node moved there, Forget it; if not, give that agent another name.`);

// Everything Approve allows, from the same /registry row as the id it sends, never from another read.
function approvalDetail(p) {
  const t = p.target ?? {};
  const paths = ["health_path", "warm_path", "evict_path", "unload_path"].filter((k) => t[k])
    .map((k) => `${k.replace("_path", "")} ${t[k]}`);
  const what = [t.container ? `container ${t.container}` : "no container", `${t.adapter} adapter`, ...paths,
    ...(t.adapter === "ollama" || t.adapter === "comfyui" ? [`and ${t.adapter}'s own routes`] : []),
    ...(t.admin_auth ? ["SENDS IT THE TENANT'S ADMIN TOKEN"] : [])];
  return el("span", { class: "sub alert" }, "not approved: vramstoker sends it nothing. ",
    el("code", { text: t.base_url }), ` ${what.join(" · ")}`,
    el("span", { class: "sub" }, `takes leases for ${(t.lease_targets ?? []).join(", ")}`));
}

function lockedRow(cols) {
  const btn = el("button", { type: "button", class: "btn ghost small", text: "Enter a token" });
  btn.addEventListener("click", () => askToken(brokerAcceptsWrites() ? "caller" : "operator",
    { label: "Registered tenants and where nodes came from need the broker or the operator token." }));
  return el("tr", {}, el("td", { colSpan: cols, class: "none" }, "Needs a token. ", btn));
}

// GET /registry with whichever token this tab holds. Without one (or with a wrong one) the page still shows the nodes,
// from the open /nodes, and says the rest needs a token. Behind ingress the proxy adds the token.
async function readRegistry() {
  let res = null;
  for (const token of [...[getToken("operator"), getToken("caller")].filter(Boolean), null]) {
    res = await fetch(api("registry"), token ? { headers: { Authorization: `Bearer ${token}` } } : {});
    if (res.ok) return res.json();
    if (res.status !== 401 && res.status !== 403) throw new Error(`HTTP ${res.status}`);
    if (!token) break;
  }
  const open = await fetch(api("nodes"));
  if (!open.ok) throw new Error(`HTTP ${open.status}`);
  return { locked: true, tenants: [], nodes: (await open.json()).map((n) => ({ name: n.name, agent_url: n.agent_url })) };
}

// The Suite view: one row per labelled service, healthiest problems first so a failing one is at the top.
const HEALTH_RANK = { down: 0, starting: 1, degraded: 2, ok: 3 };
function renderSuite() {
  const tbody = $("table.suite tbody");
  const cnt = $("#count-suite");
  if (!directory) { fill(tbody, noRows(6, "This broker has no service directory.")); cnt.textContent = ""; return; }
  const status = (e) => (!e.running ? "stopped" : !e.url ? "unreachable" : e.health?.status ?? "unchecked");
  const rank = (e) => HEALTH_RANK[status(e)] ?? -1;
  const rows = [...directory].sort((a, b) => rank(a) - rank(b) || a.peer.localeCompare(b.peer) || (a.node ?? "").localeCompare(b.node ?? ""));
  const bad = rows.filter((e) => e.running && ["down", "degraded", "unreachable"].includes(status(e))).length;
  cnt.textContent = rows.length ? String(rows.length) : "";
  cnt.toggleAttribute("data-alert", bad > 0);
  fill(tbody, rows.length ? rows.map((e) => {
    const h = e.health;
    const st = status(e);
    const cls = st === "ok" ? "status-up" : ["down", "unreachable"].includes(st) ? "status-down" : "";
    const failing = Object.entries(h?.checks ?? {}).filter(([, c]) => !c.ok);
    return el("tr", {},
      el("td", {}, e.peer, e.origin === "config" ? el("span", { class: "sub", text: "from the broker config" }) : null),
      el("td", {}, e.service ?? el("span", { class: "meta", text: "–" }),
        h?.version ? el("span", { class: "sub", text: `v${h.version}${h.contract ? "" : " (not the Argus health format)"}` })
          : h && !h.contract ? el("span", { class: "sub", text: "no version or health details" }) : null),
      el("td", { text: e.node ?? "–" }),
      el("td", {}, e.url ? el("code", { text: e.url }) : el("span", { class: "svc-err alert", text: e.reason ?? "not reachable" }),
        e.container ? el("span", { class: "sub", text: `container ${e.container}` }) : null),
      el("td", {}, el("span", { class: cls, text: st }),
        h?.error ? el("span", { class: "svc-err", text: h.error }) : null,
        ...failing.map(([name, c]) => el("span", { class: "svc-err alert", text: `${name}: ${c.detail ?? "failing"}` })),
        h?.capabilities?.length ? el("span", { class: "sub", text: h.capabilities.join(", ") }) : null),
      el("td", { class: "num", "data-idle": h ? since(h.checked_at) : "", "data-at": Date.now(), text: h ? dur(since(h.checked_at)) : "–" }));
  }) : noRows(6, "Nothing labelled yet. Add labels: {argus.peer: <name>} to a service's compose file."));
}

let registryTimer = null;
let registryRead = 0; // the latest read: an older one that answers later is ignored
let nodeEvents = 0;
const nodeHeard = new Map(); // node -> nodeEvents at its last event
async function loadRegistry() {
  const read = ++registryRead;
  const asOf = nodeEvents;
  try {
    const [s, rBody, d] = await Promise.all([fetch(api("services")), readRegistry(), fetch(api("directory"))]);
    if (!s.ok) throw new Error(`HTTP ${s.status}`);
    const [sBody, dBody] = await Promise.all([s.json(), d.ok ? d.json() : null]);
    if (read !== registryRead) return;
    [services, registry] = [sBody, rBody];
    directory = dBody; // an older broker has no directory: the Suite tab says so
  } catch (e) {
    if (read === registryRead && !services) fill($("table.services-all tbody"), noRows(7, `Could not read the registry: ${e.message}`));
    return;
  }
  // A forgotten node: drop its card and summary. One heard from since this read began may be newer than it.
  const known = new Set(registry.nodes.map((n) => n.name));
  for (const name of [...nodes.keys()]) {
    if (known.has(name) || (nodeHeard.get(name) ?? 0) > asOf) continue;
    nodes.delete(name);
    nodeHeard.delete(name);
    order.splice(order.indexOf(name), 1);
    document.getElementById(`node-${name}`)?.remove();
  }
  renderRegistry();
  renderSuite();
  renderAgents();
  renderSummary(); // even with no node left to render it through renderNode
  if (!nodes.size && !registry.nodes.length) showNoNodes();
  for (const s of nodes.values()) renderNode(s); // origins, warm buttons and colours follow the registry
}
function scheduleRegistry(ms = 1500) {
  clearTimeout(registryTimer);
  registryTimer = setTimeout(loadRegistry, ms);
}

// A poll that changes nothing sends no event (docs/read-surface.md), and load, power, free RAM and when the agent was
// last seen do not count as a change. Read those here, or a quiet node's card would show old ones and an ever older
// "seen". The event stream says which nodes there are: a node it has not named yet, or named since this read began, is
// left to it.
async function refreshNodes() {
  if (document.hidden) return;
  const asOf = nodeEvents;
  let read;
  try {
    const res = await fetch(api("nodes"));
    if (!res.ok) return;
    read = await res.json();
  } catch {
    return; // the event stream says when the broker is gone
  }
  for (const state of read) {
    if (!nodes.has(state.name) || (nodeHeard.get(state.name) ?? 0) > asOf) continue;
    nodes.set(state.name, state);
    renderNode(state);
  }
}
setInterval(refreshNodes, 10000);

// Ages tick locally between events.
setInterval(() => {
  for (const s of document.querySelectorAll(".seen[data-since]")) {
    if (s.dataset.since) s.textContent = `seen ${dur(since(s.dataset.since))} ago`;
  }
  for (const td of document.querySelectorAll("td[data-idle]")) {
    if (td.dataset.idle === "") continue;
    td.textContent = dur(Number(td.dataset.idle) + (Date.now() - Number(td.dataset.at)) / 1000);
  }
}, 1000);
setInterval(loadRegistry, 20000);

// ---------- actions ----------
const lastResult = new Map(); // action key -> result element (kept across re-renders)
const warmSummary = (b) => (b.up ? "" : "still down: ")
  + (b.detail ?? [b.started_container && "container started", b.warmed && "warmed", Number.isFinite(b.waited_s) && `up after ${b.waited_s.toFixed(1)}s`].filter(Boolean).join(", "));
async function runAction(path, key, btn, cell, { method = "POST", json, busyLabel, summary, kind = "caller" }) {
  if (!hasToken(kind) && !(await askToken(kind))) return null; // the token dialog was cancelled
  if (inFlight.has(key) && btn.dataset?.actionKey) return null; // sent from another copy while the token was typed
  inFlight.set(key, busyLabel);
  for (const b of [btn, ...marked("actionKey", key)]) setBusy(b, busyLabel);
  let msg, ok = false;
  try {
    const res = await authedFetch(api(path), json === undefined ? { method }
      : { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(json) }, { kind });
    if (!res) return null;
    const body = await res.json().catch(() => ({}));
    ok = res.ok && body.up !== false && body.confirmed !== false;
    msg = el("span", { class: `result ${ok ? "ok" : "err"}`, role: "status",
      text: res.ok ? summary(body) : `${res.status}: ${body.detail ?? res.statusText}` });
  } catch (e) {
    msg = el("span", { class: "result err", role: "status", text: String(e) });
  } finally {
    inFlight.delete(key);
    for (const b of [btn, ...marked("actionKey", key)]) setIdle(b);
  }
  lastResult.set(key, msg);
  // An event may have drawn the page again since the click, so *cell* may be gone: use the places there are now.
  const places = marked("resultKey", key);
  for (const place of places.length ? places : [cell]) {
    place.querySelector(".result")?.remove();
    place.append(msg.cloneNode(true));
  }
  return ok;
}

// A warm or evict can take minutes, and any event draws its buttons again meanwhile. There are several copies of each:
// the table's, the card's and the single-GPU view's. So what is running is kept here by action key, a new button starts
// out busy when its action is, and the result goes to every place marked for it.
const inFlight = new Map(); // action key -> the label its buttons show
const idleLook = new WeakMap(); // busy button -> what it held (a label or an icon) and whether it was disabled
const marked = (mark, key) => [...document.querySelectorAll(mark === "actionKey" ? "[data-action-key]" : "[data-result-key]")]
  .filter((n) => n.dataset[mark] === key);
function actionButton(btn, key) {
  btn.dataset.actionKey = key;
  if (inFlight.has(key)) setBusy(btn, inFlight.get(key));
  return btn;
}
function resultsOf(key, place) {
  if (!key) return place; // a lease's card: nothing to do to it
  place.dataset.resultKey = key;
  const prev = lastResult.get(key);
  if (prev) place.append(prev.cloneNode(true));
  return place;
}
function setBusy(btn, label) {
  if (!idleLook.has(btn)) idleLook.set(btn, { kids: [...btn.childNodes], disabled: btn.disabled });
  btn.disabled = true;
  btn.setAttribute("aria-busy", "true");
  btn.replaceChildren(label);
}
function setIdle(btn) {
  const was = idleLook.get(btn);
  if (!was) return;
  idleLook.delete(btn);
  btn.disabled = was.disabled;
  btn.removeAttribute("aria-busy");
  btn.replaceChildren(...was.kids);
}

const confirmDlg = $("#confirm-dialog");
function confirmForget(title, body) {
  $("#confirm-title").textContent = title;
  $("#confirm-body").textContent = body;
  confirmDlg.returnValue = "";
  confirmDlg.showModal();
  return new Promise((resolve) => confirmDlg.addEventListener("close", () => {
    resolve(confirmDlg.returnValue === "confirm");
    confirmDlg.returnValue = "";
  }, { once: true }));
}
async function forget(path, key, btn, cell, title, body, kind = "caller") {
  if (!(await confirmForget(title, body))) return;
  const ok = await runAction(path, key, btn, cell, { method: "DELETE", busyLabel: "Forgetting…", summary: () => "forgotten", kind });
  if (ok) loadRegistry();
}
async function approveNode(n, btn, cell) {
  const ok = await runAction(`operator/nodes/${encodeURIComponent(n.name)}/approve`, `node:${n.name}`, btn, cell,
    { json: { agent_url: n.agent_url }, busyLabel: "Approving…", summary: () => "approved", kind: "operator" });
  // A 409 says the node is at another address now: show that one, so the operator checks it before approving.
  if (ok !== null) loadRegistry();
}

async function approveTenant(tenant, pending, btn, cell) {
  const ok = await runAction(`operator/tenants/${encodeURIComponent(tenant)}/approve`, `approve:${tenant}`, btn, cell,
    { json: { approvals: pending.map((p) => p.approval) }, busyLabel: "Approving…", summary: () => "approved", kind: "operator" });
  if (ok !== null) loadRegistry();
}

// ---------- token ----------
// A broker with no caller token refuses every write: say so once and hide the buttons (CSS, body[data-writes]).
$("#token-btn").addEventListener("click", () => askToken());
onTokenChange(({ token, broker, proxied }) => {
  document.body.dataset.writes = broker === false ? "off" : "on";
  $("#readonly").hidden = broker !== false;
  $("#token-btn").hidden = broker === false || proxied; // behind a proxy that adds the token there is none to type
  $("#token-btn").textContent = token ? "Broker token ✓" : "Broker token";
  $("#token-state").textContent = token ? "set for this tab" : "not set";
});

onTokenChange(({ broker }) => { document.body.dataset.operator = broker ? "on" : "off"; }, "operator");

// A token typed or cleared changes what /registry shows.
let heldTokens = `${getToken("caller")} ${getToken("operator")}`;
for (const kind of ["caller", "operator"]) {
  onTokenChange(() => {
    const now = `${getToken("caller")} ${getToken("operator")}`;
    if (now === heldTokens) return;
    heldTokens = now;
    scheduleRegistry(0);
  }, kind);
}

// ---------- tabs ----------
// Selection follows focus (arrow keys, Home, End). Hidden panels stay findable with find-in-page where supported.
const tabs = [...document.querySelectorAll('[role="tab"]')];
const panelOf = (tab) => document.getElementById(tab.id.replace("tab-", "panel-"));
function select(tab, focus = false) {
  for (const t of tabs) {
    const on = t === tab;
    t.setAttribute("aria-selected", String(on));
    t.tabIndex = on ? 0 : -1;
    const panel = panelOf(t);
    if (on) panel.removeAttribute("hidden");
    else panel.hidden = "until-found";
  }
  if (focus) tab.focus();
  tab.scrollIntoView({ block: "nearest", inline: "nearest" });
  try { sessionStorage.setItem("vramstoker-tab", tab.id); } catch { /* storage blocked: the tab is not remembered */ }
  if (tab.id === "tab-gpus") requestAnimationFrame(() => { for (const b of document.querySelectorAll(".seg-bar")) fitLabels(b); });
}
for (const tab of tabs) {
  tab.addEventListener("click", () => select(tab));
  tab.addEventListener("keydown", (e) => {
    const i = tabs.indexOf(tab);
    const next = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1 }[e.key];
    if (next == null) return;
    e.preventDefault();
    select(tabs[(next + tabs.length) % tabs.length], true);
  });
  panelOf(tab).addEventListener("beforematch", () => select(tab));
}
for (const t of tabs) if (t.getAttribute("aria-selected") !== "true") panelOf(t).hidden = "until-found";
// A summary card links to its node: show the GPUs view first. A link to a view (#connect) opens that view.
document.addEventListener("click", (e) => {
  const a = e.target.closest?.("a[href^='#']");
  if (!a) return;
  if (a.getAttribute("href").startsWith("#node-")) return select(tabs[0]);
  const tab = tabs.find((t) => `#${t.id.replace("tab-", "")}` === a.getAttribute("href"));
  if (!tab) return;
  e.preventDefault();
  select(tab, true);
  const card = a.dataset.show && document.getElementById(a.dataset.show);
  if (card) { card.scrollIntoView({ block: "start" }); card.focus({ preventScroll: true }); }
});
{
  let saved = null;
  try { saved = sessionStorage.getItem("vramstoker-tab"); } catch { /* ignore */ }
  // A link to /ui/#services or #connect opens that view; otherwise the one this tab last showed.
  const linked = tabs.find((t) => `#${t.id.replace("tab-", "")}` === location.hash);
  const tab = linked ?? tabs.find((t) => t.id === saved);
  if (tab) select(tab);
}

// ---------- copy buttons ----------
const copyTimers = new WeakMap();
let lastCopyMessage = "";
function legacyCopy(text) {
  // The dashboard is usually plain http on the LAN, where navigator.clipboard does not exist.
  const field = Object.assign(document.createElement("textarea"), { value: text });
  field.setAttribute("readonly", "");
  field.style.cssText = "position:fixed;inset-block-start:0;opacity:0";
  document.body.append(field);
  field.select();
  try { return document.execCommand("copy"); } finally { field.remove(); }
}
async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return legacyCopy(text);
  }
}
document.addEventListener("click", async (e) => {
  const btn = e.target.closest?.("button[data-copy]");
  if (!btn) return;
  const ok = await copyText(document.getElementById(btn.dataset.copy).innerText.trim());
  const tip = btn.nextElementSibling;
  clearTimeout(copyTimers.get(btn));
  btn.removeAttribute("data-copied");
  btn.removeAttribute("data-failed");
  btn.setAttribute(ok ? "data-copied" : "data-failed", "");
  let message = ok ? "Copied" : "Copy failed: select the text instead";
  if (message === lastCopyMessage) message += " "; // VoiceOver skips a repeat of the same message
  lastCopyMessage = message;
  tip.textContent = "";
  requestAnimationFrame(() => (tip.textContent = message));
  copyTimers.set(btn, setTimeout(() => {
    btn.removeAttribute("data-copied");
    btn.removeAttribute("data-failed");
    tip.textContent = "";
  }, 2000));
});
/** *health* is /health's body: its `pairing_url` beats this page's own guess, as in pair.js, and "none" means that no
 * other machine can reach the broker yet. */
function renderSnippets({ ingress = false, pairing_url: told = null } = {}) {
  const { origin, pathname } = api("");
  const closed = told === "none";
  const known = closed ? "" : told || brokerAddress(location.href, ingress);
  const unknown = !known && (closed || ingress); // Home Assistant's own address is never the broker's
  // On localhost the page's address is right for a service on this machine. A path prefix is part of the address.
  const broker = known || (unknown ? "http://BROKER-ADDRESS:8120" : origin + pathname.replace(/\/+$/, ""));
  // argus-cortex 0.20+ sends no token over plain http to a host that is not loopback unless it is allowed by name:
  // without this line the service never reaches the broker and runs every lease on its fallback.
  const { protocol, host, hostname } = new URL(broker);
  const loopback = hostname === "localhost" || /^127\./.test(hostname) || hostname === "[::1]";
  $("#snippet-env").textContent = [
    ...(closed || (ingress && !told) ? ["# first open port 8120 in the Home Assistant add-on's Configuration, under Network"] : []),
    `ARGUS_GPU_BROKER_URL=${broker}`,
    ...(protocol === "http:" && !loopback ? ["# argus-cortex 0.20+: allow the token over plain http to this host", `ARGUS_PLAIN_HTTP_KEY_HOSTS=${unknown ? "BROKER-ADDRESS:8120" : host}`] : []),
    "ARGUS_GPU_BROKER_TOKEN=<the broker's ARGUS_GPU_BROKER_TOKEN>",
    "# only if its manifest has admin_auth residents (usually already set):",
    "ARGUS_ADMIN_TOKEN=<the service's own admin token>",
  ].join("\n");
  const node = order[0] ?? "gpu0";
  $("#snippet-yaml").textContent = [
    "services:",
    `  - { id: comfyui, node: ${node}, adapter: comfyui, base_url: "http://127.0.0.1:8188", container: comfyui }`,
    `  - { id: ollama, node: ${node}, adapter: ollama, base_url: "http://127.0.0.1:11434" }`,
  ].join("\n");
}
renderSnippets();

// ---------- tooltip (hover and keyboard focus) ----------
const tip = $("#tip");
function showTip(target, x, y) {
  tip.replaceChildren(el("strong", { text: target.dataset.tipTitle }), ...target.dataset.tipBody.split("\n").flatMap((l, i) => (i ? [el("br"), l] : [l])));
  tip.hidden = false;
  const r = tip.getBoundingClientRect();
  tip.style.left = `${Math.min(window.innerWidth - r.width - 8, Math.max(8, x - r.width / 2))}px`;
  tip.style.top = `${Math.max(8, y - r.height - 10)}px`;
}
document.addEventListener("pointerover", (e) => { const t = e.target.closest?.("[data-tip-title]"); if (t) showTip(t, e.clientX, t.getBoundingClientRect().top); });
document.addEventListener("pointermove", (e) => { const t = e.target.closest?.("[data-tip-title]"); if (t) showTip(t, e.clientX, t.getBoundingClientRect().top); });
document.addEventListener("pointerout", (e) => { if (e.target.closest?.("[data-tip-title]")) tip.hidden = true; });
document.addEventListener("focusin", (e) => { const t = e.target.closest?.("[data-tip-title]"); if (t) { const r = t.getBoundingClientRect(); showTip(t, r.left + r.width / 2, r.top); } });
document.addEventListener("focusout", () => (tip.hidden = true));
document.addEventListener("keydown", (e) => { if (e.key === "Escape") tip.hidden = true; });

// ---------- data ----------
// dh-theme dispatches its change event on document, and it does not bubble to window.
document.addEventListener("dh-theme-change", () => requestAnimationFrame(() => {
  syncPcbTheme();
  inkFor(document);
  for (const st of nodes.values()) renderNode(st);
}));
$("#gpu-sort")?.addEventListener("change", (e) => {
  gpuSort = e.target.value;
  savePrefs();
  applyGpuSort();
});
$("#gpu-expand-all")?.addEventListener("click", () => {
  collapsedGpus.clear();
  collapsedItems.clear();
  for (const n of nodes.keys()) {
    userTouchedCollapse.add(n);
    const nodeEl = document.getElementById(`node-${n}`);
    if (nodeEl) { syncNodeCollapse(nodeEl, n); renderStokerDeck(nodeEl, nodes.get(n)); }
  }
  savePrefs();
});
$("#gpu-collapse-all")?.addEventListener("click", () => {
  for (const n of nodes.keys()) {
    userTouchedCollapse.add(n);
    collapsedGpus.add(n);
    const nodeEl = document.getElementById(`node-${n}`);
    if (nodeEl) syncNodeCollapse(nodeEl, n);
  }
  savePrefs();
});
$("#solo-dialog")?.addEventListener("click", (e) => {
  if (e.target === $("#solo-dialog")) { soloNode = null; $("#solo-dialog").close?.(); }
});
$("#solo-dialog")?.addEventListener("close", () => { soloNode = null; });
const sortSel = $("#gpu-sort");
if (sortSel) sortSel.value = gpuSort;
window.addEventListener("resize", () => { for (const b of document.querySelectorAll(".seg-bar")) fitLabels(b); });

// The browser retries a dropped stream by itself, but gives up for good (CLOSED) on an answer that is not an event
// stream, such as a proxy's 502 while the broker restarts: then open a new one, backing off up to 30 s.
let stream = null;
let retry = null; // the reconnect waiting to happen, so leaving the page can cancel it
function connectEvents(setLive, handlers, delay = 1000) {
  const es = stream = new EventSource(api("events"));
  for (const [name, fn] of Object.entries(handlers)) es.addEventListener(name, fn);
  es.addEventListener("open", () => { delay = 1000; });
  es.addEventListener("error", () => {
    if (es.readyState !== EventSource.CLOSED) return setLive("warn", "reconnecting");
    es.close();
    setLive("bad", `disconnected: retrying in ${Math.round(delay / 1000)}s`);
    retry = setTimeout(() => connectEvents(setLive, handlers, Math.min(delay * 2, 30000)), delay);
  });
}

// A page the browser keeps for Back (the back/forward cache) comes back as it was left: a token cleared since still
// shows its views (Manage's entries), and its stream would keep holding one of the six connections a browser opens to
// a host. Close the stream on the way out, and load the page fresh when it comes back. Both found by Bombadil (#110).
window.addEventListener("pagehide", () => { clearTimeout(retry); stream?.close(); });
window.addEventListener("pageshow", (e) => { if (e.persisted) location.reload(); });

// What the broker is and allows, read once. While it does not answer (it is restarting) this is tried again: the event
// stream reconnects by itself, but says none of this, and the controls stay hidden until it is known.
async function readBroker() {
  try {
    const read = async (path) => {
      const r = await fetch(api(path));
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      return r.json();
    };
    const [h, known] = await Promise.all([read("health"), read("nodes")]);
    order.push(...known.map((n) => n.name).filter((n) => !order.includes(n)));
    const admission = h.mode === "admission" ? "enforce" : "observe";
    $("#version").textContent = `v${h.version}`;
    setProxied(h.ingress);
    setBrokerToken(h.caller_token);
    setBrokerToken(h.operator_token, "operator");
    renderSnippets(h);
    $("#report-only").hidden = !h.report_only;
    $("#report-note").hidden = !h.report_only;
    $("#report-note").textContent = `report-only: ${$("#report-only").title}`;
    document.body.toggleAttribute("data-report-only", Boolean(h.report_only)); // warm and evict answer 403: no buttons
    document.body.toggleAttribute("data-booted", true); // what the broker allows is known: static write controls may show
    // No node in the config: the first one comes from an agent announcing itself, which may never happen. Say how.
    if (!order.length) showNoNodes();
    const mode = $("#mode");
    mode.textContent = admission === "enforce" ? "admission · enforce" : "observe-only";
    mode.dataset.mode = admission;
    mode.title = admission === "enforce" ? "admission enforced: leases queue, spill and evict" : "observe-only: every lease is granted, and whether it would have fit is recorded";
    $("#mode-note").textContent = mode.title;
  } catch (e) {
    $("#placeholder")?.replaceChildren(`Could not reach the broker, trying again: ${e.message ?? e}`);
    setTimeout(readBroker, 5000);
  }
}

async function boot() {
  await readBroker();
  loadRegistry();
  const live = $("#live");
  const setLive = (state, text) => { live.dataset.state = state; live.lastElementChild.textContent = text; };
  connectEvents(setLive, {
    open: () => {
      setLive("ok", "live");
      // The stream resends every active lease on connect; drop what we had so leases that ended meanwhile go.
      const had = new Set([...leases.values()].map((l) => l.node));
      leases.clear();
      for (const name of had) renderLeases(name);
    },
    lease: (e) => {
      const l = JSON.parse(e.data);
      const was = leases.get(l.lease_id);
      if (l.state === "queued" || l.state === "granted") leases.set(l.lease_id, l);
      else leases.delete(l.lease_id);
      if (was && was.node !== l.node) renderLeases(was.node);
      renderLeases(l.node);
    },
    node: (e) => {
      const state = JSON.parse(e.data);
      nodeHeard.set(state.name, ++nodeEvents);
      if (!order.includes(state.name)) { order.push(state.name); scheduleRegistry(0); }
      const was = nodes.get(state.name);
      nodes.set(state.name, state);
      renderNode(state);
      renderAgents();
      // A service appearing or going on a node is a registry change: re-read it soon.
      const ids = (s) => s?.services.map((x) => x.id).join() ?? "";
      if (ids(was) !== ids(state)) scheduleRegistry();
      else if (services) renderRegistry();
    },
  });
}
boot();
