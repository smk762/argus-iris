// Broker tokens, for every view that changes something.
//
// Two kinds, each entered once per browser tab and kept in that tab's sessionStorage only:
//   caller   — ARGUS_GPU_BROKER_TOKEN: warm, evict, forget a registration (and the lease routes).
//   operator — VRAMSTOKER_OPERATOR_TOKEN: the Manage tab's /operator routes, and forgetting or approving a node. The caller token cannot edit config.
// Whether the broker has each one comes from /health (`caller_token`, `operator_token`): without it the routes of that
// kind answer 403, so views hide their actions instead of offering buttons that cannot work.

const KINDS = {
  caller: {
    key: "vramstoker-broker-token",
    title: "Broker token",
    help: "Manual actions (warm, evict, forget) send <code>ARGUS_GPU_BROKER_TOKEN</code> as a bearer token " +
      "(on a standalone install, <code>vramstoker token</code> prints it).",
  },
  operator: {
    key: "vramstoker-operator-token",
    title: "Operator token",
    help: "Changing or forgetting nodes and services sends <code>VRAMSTOKER_OPERATOR_TOKEN</code> as a bearer token " +
      "(<code>vramstoker token --operator</code> prints it).",
  },
};
const STORED = " It is kept in this tab's session storage only.";

const kindOf = (kind) => {
  if (!KINDS[kind]) throw new Error(`unknown token kind: ${kind}`);
  return KINDS[kind];
};
const listeners = { caller: new Set(), operator: new Set() };
const brokerHas = { caller: null, operator: null }; // null until /health says

const read = (kind) => {
  const { key } = kindOf(kind); // outside the try: an unknown kind is a bug, not blocked storage
  try { return sessionStorage.getItem(key); } catch { return null; }
};
const write = (kind, v) => {
  const { key } = kindOf(kind);
  try { v ? sessionStorage.setItem(key, v) : sessionStorage.removeItem(key); } catch { /* storage blocked */ }
};
// A proxy in front of the broker adds the tokens (/health `ingress`, the Home Assistant add-on): nothing is asked for
// up front and requests go out without one. A 401 still means what it says, and a token typed after one is sent.
let proxied = false;
const stateOf = (kind) => ({ kind, token: proxied || Boolean(read(kind)), broker: brokerHas[kind], proxied });
const notify = (kind) => { for (const fn of listeners[kind]) fn(stateOf(kind)); };

/** The token of `kind` this tab holds, or null. */
export const getToken = (kind = "caller") => read(kind) || null;

/** Whether a write of `kind` can go out without asking: this tab holds the token, or a proxy adds it. */
export const hasToken = (kind = "caller") => (kindOf(kind), proxied || Boolean(read(kind)));

/** Record /health's `ingress`: a proxy in front adds the tokens. */
export function setProxied(on) {
  proxied = Boolean(on);
  for (const kind of Object.keys(KINDS)) notify(kind);
}

/** Forget this tab's token of `kind`. */
export function clearToken(kind = "caller") { write(kind, null); notify(kind); }

/** Whether the broker has a token of `kind`: true, false, or null while unknown. */
export const brokerAcceptsWrites = (kind = "caller") => (kindOf(kind), brokerHas[kind]);

/**
 * Record what /health said about one kind (`caller_token` or `operator_token`). An older broker that does not say
 * counts as true for the caller token (its routes predate the flag) and false for the operator token (no such routes).
 */
export function setBrokerToken(has, kind = "caller") {
  kindOf(kind);
  brokerHas[kind] = has ?? kind === "caller";
  notify(kind);
}

/** Call `fn({kind, token, broker})` now and whenever either changes for `kind`. Returns an unsubscribe function. */
export function onTokenChange(fn, kind = "caller") {
  kindOf(kind);
  listeners[kind].add(fn);
  fn(stateOf(kind));
  return () => listeners[kind].delete(fn);
}

// ---------- the dialog (index.html #token-dialog), shared by both kinds ----------
const dlg = document.getElementById("token-dialog");
const input = document.getElementById("token-input");
let pending = null; // { kind, resolve, promise }

/**
 * Open the token dialog for `kind`. `label` replaces the default explanation (HTML from this codebase, never from a
 * response). Resolves to the saved token, or null if it was cancelled or cleared.
 * A second ask of the same kind while the dialog is open shares the first promise, so concurrent callers all
 * receive the token the person saves. A different kind replaces the first ask, which resolves null.
 */
export function askToken(kind = "caller", { label } = {}) {
  const k = kindOf(kind);
  if (pending) {
    if (pending.kind === kind && label == null) return pending.promise;
    pending.resolve(null); // a different kind, or a custom label, replaces the first
  }
  document.getElementById("token-title").textContent = k.title;
  document.getElementById("token-help").innerHTML = (label ?? k.help) + STORED;
  input.value = read(kind) ?? "";
  dlg.returnValue = "";
  if (!dlg.open) dlg.showModal();
  let resolve;
  const promise = new Promise((r) => (resolve = r));
  pending = { kind, resolve, promise };
  return promise;
}

document.getElementById("token-clear").addEventListener("click", () => {
  input.value = "";
  if (pending) clearToken(pending.kind);
  dlg.close("");
});
// Not a submit button: Enter in the field presses the form's first one, which must be Save.
document.getElementById("token-cancel").addEventListener("click", () => dlg.close(""));
document.getElementById("token-form").addEventListener("submit", (e) => {
  if (e.submitter?.value !== "save" || !pending) return;
  const v = input.value.trim();
  write(pending.kind, v || null);
});
dlg.addEventListener("close", () => {
  if (!pending) return;
  const { kind, resolve } = pending;
  pending = null;
  const v = dlg.returnValue === "save" ? read(kind) : null;
  dlg.returnValue = "";
  resolve(v);
  notify(kind);
});

/**
 * fetch() with the bearer token of `kind`. Asks for it first when this tab has none, and forgets it on a 401 (wrong
 * token). Resolves to the Response, or null when the person cancelled the dialog. Behind a proxy that adds the token
 * it asks for nothing and sends none, unless this tab was given one.
 */
export async function authedFetch(url, init = {}, { kind = "caller" } = {}) {
  const token = read(kind) || (proxied ? null : await askToken(kind));
  if (!token && !proxied) return null;
  const headers = new Headers(init.headers);
  if (token) headers.set("Authorization", `Bearer ${token}`);
  const res = await fetch(url, { ...init, headers });
  if (res.status === 401 && token) clearToken(kind);
  return res;
}
