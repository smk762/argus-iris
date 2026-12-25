// Connect → "Add a GPU host": two lines to paste that start an agent which announces itself to this broker (ADR-0019).
// The page fills in what it knows and the person checks it. The address is the one this page was opened at, which is
// a guess when that is this machine (localhost) or Home Assistant's ingress. The agent token goes in only when asked
// for, with the operator token; it is kept in this page's memory and nowhere else. The caller and operator tokens are
// never part of the command.

import { authedFetch, onTokenChange } from "./token.js";

const api = (path) => new URL(`../${path}`, location.href);
const $ = (sel) => document.querySelector(sel);

const LOOPBACK = /^(localhost|127\.[\d.]+|\[::1\])$/;
const SAFE_TOKEN = /^[A-Za-z0-9._~+/=-]+$/;

/** This broker's address as another machine would use it, or "" when the page's own address cannot say. */
function brokerAddress(href, ingress) {
  const here = new URL("../", href);
  if (LOOPBACK.test(here.hostname)) return "";
  if (ingress) return `http://${here.hostname}:8120`; // the add-on's port, not Home Assistant's
  return here.origin + here.pathname.replace(/\/+$/, "");
}

/** The first gpu0, gpu1… no node has. */
function freeName(taken) {
  for (let i = 0; ; i++) if (!taken.includes(`gpu${i}`)) return `gpu${i}`;
}

/** Two lines, each a whole command, so they paste into bash, PowerShell and cmd alike: the first saves the token in a
 * volume, so that `docker inspect` on the agent does not show it (ADR-0029). A missing part shows as a capitalised
 * placeholder. `name`, `address` and `broker` must have passed their fields' patterns: nothing else is quoted. */
function pairCommand({ name, address, broker, token, version }) {
  // The agent of this broker's own release; a development build has no image of its own.
  const tag = /^\d+\.\d+\.\d+$/.test(version) ? version : "latest";
  const image = `ghcr.io/smk762/vramstoker:${tag}`;
  const save = [
    "docker run --rm --user root --cap-drop ALL --network none -v vramstoker-agent-token:/etc/vramstoker-agent",
    `${image} vramstoker agent-token -- ${token && SAFE_TOKEN.test(token) ? token : "PASTE-THE-AGENT-TOKEN"}`,
  ].join(" ");
  const run = [
    "docker run -d --name vramstoker-agent --restart unless-stopped",
    "--user root --gpus all --pid host --cgroupns host",
    "--read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges",
    // One address, never all of them: the agent holds the Docker socket, and Docker's ports bypass ufw.
    `-p ${address || "GPU-MACHINE-ADDRESS"}:9110:9110`,
    "-v /var/run/docker.sock:/var/run/docker.sock -v /sys/fs/cgroup:/sys/fs/cgroup:ro",
    "-e NVIDIA_DRIVER_CAPABILITIES=utility,compute",
    `-e VRAMSTOKER_AGENT_NODE=${name || "NAME-FOR-THIS-GPU"}`,
    "-v vramstoker-agent-token:/etc/vramstoker-agent:ro -e VRAMSTOKER_AGENT_TOKEN_FILE=/etc/vramstoker-agent/token",
    `-e "VRAMSTOKER_BROKER_URL=${broker || "http://BROKER-ADDRESS:8120"}"`,
    // The broker would otherwise poll the address the announcement came from, which need not be the published one.
    `-e VRAMSTOKER_AGENT_URL=http://${address || "GPU-MACHINE-ADDRESS"}:9110`,
    `${image} vramstoker agent`,
  ].join(" ");
  return `${save}\n${run}`;
}

const form = $("#pair-form");
const { node: nameField, address: addressField, broker: brokerField } = form.elements;
const state = { version: "", token: null, proxied: false, pairingUrl: null };
const typed = new Set(); // fields the person changed: never filled in again

function render() {
  const valid = (f) => (f.validity.valid ? f.value.trim() : "");
  $("#snippet-agent").textContent = pairCommand({
    name: valid(nameField), address: valid(addressField), broker: valid(brokerField).replace(/\/+$/, ""), token: state.token, version: state.version,
  });
}
function suggest(field, value) {
  if (!typed.has(field)) field.value = value;
}

/** The broker's address field and the notes about it. What the broker says (`pairing_url`) beats this page's guess. */
function broker() {
  const told = state.pairingUrl;
  const closed = told === "none";
  suggest(brokerField, closed ? "" : told || brokerAddress(location.href, state.proxied));
  $("#pair-closed").hidden = !closed;
  $("#pair-run").hidden = closed; // no command that cannot work
  $("#pair-ingress").hidden = Boolean(told) || !state.proxied;
  $("#pair-loopback").hidden = Boolean(told) || state.proxied || !LOOPBACK.test(location.hostname);
}
form.addEventListener("input", (e) => { typed.add(e.target); render(); });
form.addEventListener("submit", (e) => e.preventDefault());

onTokenChange(({ proxied }) => {
  state.proxied = proxied;
  broker();
  render();
}, "operator");

async function refresh() {
  const read = (path) => fetch(api(path)).then((r) => (r.ok ? r.json() : null)).catch(() => null);
  const [health, nodes] = await Promise.all([read("health"), read("nodes")]);
  if (health) {
    state.version = health.version ?? "";
    state.pairingUrl = health.pairing_url ?? null;
    broker();
  }
  if (Array.isArray(nodes)) suggest(nameField, freeName(nodes.map((n) => n.name)));
  if (health || Array.isArray(nodes)) render();
}

$("#pair-token").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  const say = (text, ok) => Object.assign($("#pair-status"), { textContent: text, className: `result ${ok ? "ok" : "err"}` });
  btn.disabled = true;
  try {
    const res = await authedFetch(api("operator/pairing"), { method: "POST" }, { kind: "operator" });
    if (!res) return;
    const body = await res.json().catch(() => ({}));
    if (!res.ok) return say(typeof body.detail === "string" ? body.detail : `${res.status} ${res.statusText}`, false);
    state.token = body.token;
    render();
    if (body.token) say("The agent token is in the command. Treat the command as a secret.", true);
    else say("This broker's agent token was set by hand, so it is not shown. Put the broker's VRAMSTOKER_AGENT_TOKEN in place of PASTE-THE-AGENT-TOKEN.", true);
  } catch (err) {
    say(String(err), false);
  } finally {
    btn.disabled = false;
  }
});

// Read the node names when the tab is shown: app.js toggles the panel's hidden attribute.
const panel = $("#panel-connect");
new MutationObserver(() => { if (!panel.hidden) refresh(); }).observe(panel, { attributes: true, attributeFilter: ["hidden"] });
render();
if (!panel.hidden) refresh();
