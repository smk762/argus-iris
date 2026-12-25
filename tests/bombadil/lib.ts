// What the dashboard specs share: one snapshot of the page per state, the fixture's tokens, and the actions.
import { extract, registerCustomAction } from "@antithesishq/bombadil/browser";
import { isAction } from "@antithesishq/bombadil/actions";
import { clicks as defaultClicks } from "@antithesishq/bombadil/browser/defaults/actions";

export {
  noUncaughtExceptions,
  noUnhandledPromiseRejections,
} from "@antithesishq/bombadil/browser/defaults/properties";

// serve.py's fixture tokens: the spec signs in with them, and checks the page never shows them.
export const CALLER_TOKEN = "bombadil-caller-7f3a9c";
export const OPERATOR_TOKEN = "bombadil-operator-2d8e41";
const TOKEN_KEYS = { caller: "vramstoker-broker-token", operator: "vramstoker-operator-token" };

// What the broker was started as (run.sh passes it as a cookie; the broker never reads cookies).
export type Mode = "full" | "locked" | "report-only";

// "8.8 GB", "620 MB", as app.js's gb() writes them, with half the step it was rounded to.
function parseSize(text: string): { mb: number; slack: number } | null {
  const m = /([\d.]+)\s*(GB|MB)/.exec(text);
  if (!m) return null;
  if (m[2] === "MB") return { mb: Number(m[1]), slack: 0.5 };
  const decimals = m[1].includes(".") ? m[1].split(".")[1].length : 0;
  return { mb: Number(m[1]) * 1024, slack: decimals ? 51.2 : 512 };
}

function visible(el: Element | null): boolean {
  return !!el && (el as HTMLElement).checkVisibility({ checkVisibilityCSS: true });
}

export const page = extract((state) => {
  const doc = state.document;
  const win = state.window;
  const onDashboard = win.location.pathname.startsWith("/ui");
  const cookie = /(?:^|;\s*)vramstoker-fixture=([^;]+)/.exec(doc.cookie)?.[1] ?? "full";
  const all = (sel: string) => [...doc.querySelectorAll(sel)];
  let stored = { caller: null as string | null, operator: null as string | null };
  try {
    stored = { caller: win.sessionStorage.getItem(TOKEN_KEYS.caller), operator: win.sessionStorage.getItem(TOKEN_KEYS.operator) };
  } catch {
    /* storage blocked */
  }

  const tabs = all('[role="tab"]').map((t) => ({
    id: t.id,
    selected: t.getAttribute("aria-selected") === "true",
    panelVisible: visible(doc.getElementById(t.id.replace("tab-", "panel-"))),
  }));

  const rows = (sel: string) => all(`${sel} tbody tr`).filter((tr) => !tr.querySelector("td.none")).length;
  const count = (id: string) => {
    const text = doc.getElementById(id)?.textContent?.trim() ?? "";
    return text === "" ? null : Number(text);
  };

  // Each node's VRAM bar: its aria-label is "<node> VRAM, <total> total: <part> <size>, …".
  const bars = all(".seg-bar[aria-label]").map((bar) => {
    const label = bar.getAttribute("aria-label") ?? "";
    const [head, tail = ""] = label.split(" total: ");
    const total = parseSize(head);
    const parts = tail.split(", ").map(parseSize).filter((p) => p !== null);
    return { label, total, parts };
  });
  // The summary cards: "<used> / <total>".
  const usage = all("#summary .meta")
    .map((m) => m.textContent ?? "")
    .filter((t) => t.includes(" / "))
    .map((t) => {
      const [used, total] = t.split(" / ").map(parseSize);
      return { text: t, used, total };
    });

  const shown = (sel: string) => all(sel).filter(visible);
  const html = doc.documentElement.outerHTML;
  const plainInputs = all("input")
    .filter((i) => (i as HTMLInputElement).type !== "password")
    .map((i) => (i as HTMLInputElement).value);

  return {
    onDashboard,
    mode: cookie as Mode,
    booted: (doc.getElementById("version")?.textContent ?? "") !== "",
    stored,
    tabs,
    counts: {
      gpus: { badge: count("count-gpus"), items: all("#summary > *").length },
      services: { badge: count("count-services"), items: rows("table.services-all") },
      suite: { badge: count("count-suite"), items: rows("table.suite") },
    },
    live: doc.getElementById("live")?.getAttribute("data-state") ?? null,
    agents: doc.getElementById("agents")?.getAttribute("data-state") ?? null,
    tokenInputs: all("#token-input, #svc-token").map((i) => (i as HTMLInputElement).type),
    tokenInPage:
      [CALLER_TOKEN, OPERATOR_TOKEN].some((t) => html.includes(t) || (doc.body?.innerText ?? "").includes(t)) ||
      plainInputs.some((v) => v.includes(CALLER_TOKEN) || v.includes(OPERATOR_TOKEN)),
    bars,
    usage,
    writeButtons: shown("button[data-act], td.actions button").map((b) => b.textContent?.trim() ?? ""),
    warmEvict: shown("button[data-act]").map((b) => b.textContent?.trim() ?? ""),
    readonlyNotice: visible(doc.getElementById("readonly")),
    reportOnlyChip: visible(doc.getElementById("report-only")),
    manage: {
      panel: visible(doc.getElementById("panel-manage")),
      body: visible(doc.getElementById("manage-body")),
      closed: visible(doc.getElementById("manage-closed")),
      controls: shown("#panel-manage button").map((b) => b.textContent?.trim() ?? ""),
    },
    coarse: win.matchMedia("(pointer: coarse)").matches,
    small: shown('button, [role="tab"]')
      .filter((b) => b.getBoundingClientRect().height < 44)
      .map((b) => b.id || b.textContent?.trim() || b.tagName),
  };
});

// Only this origin: the docs links go to GitHub.
export const localClicks = defaultClicks.filter((action) => {
  if (!isAction(action, "Click")) return true;
  const href = action.Click.fingerprint.href;
  return !href || (href.startsWith("/") && !href.startsWith("//")) || href.startsWith("#") || href.startsWith("?");
});

// Enter the tokens the way a person does once per tab, without having to guess them: sessionStorage, then reload.
export const signIn = registerCustomAction("signIn", async (_document, window, which: string) => {
  if (which === "caller" || which === "both") window.sessionStorage.setItem(TOKEN_KEYS.caller, CALLER_TOKEN);
  if (which === "operator" || which === "both") window.sessionStorage.setItem(TOKEN_KEYS.operator, OPERATOR_TOKEN);
  window.location.reload();
});

export const signOut = registerCustomAction("signOut", async (_document, window) => {
  window.sessionStorage.clear();
  window.location.reload();
});

export const goto = registerCustomAction("goto", async (_document, window, path: string) => {
  window.location.assign(path);
});
