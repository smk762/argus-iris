// The dashboard's properties (#110), checked in every state Bombadil reaches by clicking, typing, signing in and out,
// reloading and jumping between the broker's pages. serve.py runs the broker on a fake world; run.sh starts it once
// per mode (full, locked, report-only) and tells the spec which through the vramstoker-fixture cookie.
import { always } from "@antithesishq/bombadil";
import { actions, weighted } from "@antithesishq/bombadil/browser";
import { back, inputs, reload, scroll } from "@antithesishq/bombadil/browser/defaults/actions";
import { goto, localClicks, page, signIn, signOut } from "./lib.ts";

export { noUncaughtExceptions, noUnhandledPromiseRejections } from "./lib.ts";

const on = (check: (p: typeof page.current) => boolean) => always(() => !page.current.onDashboard || check(page.current));

// Exactly one tab is selected, and only its panel shows.
export const oneTabSelected = on((p) => {
  if (!p.tabs.length) return true;
  return p.tabs.filter((t) => t.selected).length === 1 && p.tabs.every((t) => t.panelVisible === t.selected);
});

// Each count badge is the number of rows or cards it counts (no badge: none).
export const countsMatchRows = on((p) =>
  Object.values(p.counts).every(({ badge, items }) => (badge === null ? items === 0 : badge === items)),
);

// The live and agents pills only ever show a state the CSS styles.
export const pillStatesKnown = on(
  (p) =>
    [null, "connecting", "ok", "warn", "bad"].includes(p.live) && [null, "unknown", "ok", "warn", "bad"].includes(p.agents),
);

// Tokens are typed into password fields and never shown: not in the page, its attributes or any other input.
export const tokensStayHidden = on((p) => p.tokenInputs.every((t) => t === "password") && !p.tokenInPage);

// A card never claims more VRAM used than it has, and its bar's parts add up to its total.
export const vramAddsUp = on(
  (p) =>
    p.usage.every((u) => !u.used || !u.total || u.used.mb - u.used.slack <= u.total.mb + u.total.slack) &&
    p.bars.every((b) => {
      if (!b.total) return true;
      const sum = b.parts.reduce((s, x) => s + (x?.mb ?? 0), 0);
      const slack = b.total.slack + b.parts.reduce((s, x) => s + (x?.slack ?? 0), 0);
      return Math.abs(sum - b.total.mb) <= slack;
    }),
);

// A broker without a caller token refuses every write: no warm, evict, stop or forget button, and the notice says
// why once the page knows (after /health).
export const noWritesWithoutCallerToken = on(
  (p) => p.mode !== "locked" || (p.writeButtons.length === 0 && (!p.booted || p.readonlyNotice)),
);

// A report-only broker refuses warm and evict (forget is housekeeping, and still works): no such button, and the
// chip says so.
export const noWarmOrEvictWhenReportOnly = on(
  (p) => p.mode !== "report-only" || (p.warmEvict.length === 0 && (!p.booted || p.reportOnlyChip)),
);

// Without an operator token on the broker, the Manage tab offers nothing to add, edit or remove.
export const manageClosedWithoutOperatorToken = on(
  (p) => p.mode !== "locked" || (!p.manage.body && p.manage.controls.every((c) => !/^(Add|Edit|Remove)/.test(c))),
);

// The Manage tab's entries show only to a tab that holds an operator token.
export const manageNeedsOperatorToken = on((p) => !p.manage.body || !!p.stored.operator);

// Under a coarse pointer (a touch screen) every visible button and tab is at least 44px tall. Bombadil 0.7 cannot
// emulate a touch screen, so on a desktop runner this holds trivially; it bites when run on one.
export const touchTargets = on((p) => !p.coarse || p.small.length === 0);

const PAGES = ["/ui/", "/ui/#manage", "/ui/index.html", "/health", "/ui/missing"];

const jump = actions(() => PAGES.map((path) => goto(path)));
const tokens = actions(() => [signIn("caller"), signIn("operator"), signIn("both"), signOut()]);

export const explore = weighted([
  [45, localClicks],
  [20, inputs],
  [3, tokens],
  [8, scroll],
  [2, jump],
  [3, back],
  [3, reload],
]);
