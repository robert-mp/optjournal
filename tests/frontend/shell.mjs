/* The whole page booted in node: the real shell (app.js) over the real page.html, its
 * requests answered by a scripted server and its timers by a clock that moves only
 * when a test says so (`advance`). For what only the shell decides: when it reads,
 * what it holds on screen across a redraw, what a press sends.
 *
 * ES modules are evaluated once per process, so a test file boots one page and tells
 * one story; `node --test` runs each file in a process of its own.
 */
import { readFileSync } from "node:fs";
import { clock, doc, location, onWindow, turn } from "./browser.mjs";

const STATIC = new URL("../../src/optjournal/static/", import.meta.url);
/* The version the page is written for, which a payload of the same release names. */
const PAGE_VERSION = readFileSync(new URL("app.js", STATIC), "utf8")
  .match(/^const PAGE_VERSION='([^']*)';$/m)[1];

/* A jobs-block row, as `/api/state` sends it. */
export const job = (name, role, label, spends) => ({ job: name, role, label, spends_request: spends,
  schedule: "every weekday", why_not: null, last_run: null, last_status: null,
  consecutive_failures: 0 });
/* A payload the shell draws the Journal tab and the Settings panel from, keyed
   as `/api/state` sends it; a story spreads what it is about over it. */
export const PAYLOAD = {
  stamp: "1", version: PAGE_VERSION, code_changed: false, db: "journal.db", dev: false,
  archive: "/j/raw", generated_at: "now", statements: [],
  clock: { now: 1792000000, today: "2026-10-21", zone: "America/New_York" },
  collection: {}, install: { restartable: false, supervised: false },
  sync: { cooldown_ends: null, cooldown_s: 900, last_fetch: null },
  scheduler: { scheduled: true, ever_ran: false, jobs: [job("sync", "sync", "statement sync", true),
    job("history", "history", "history import", true)] },
  history_plan: { chunks: [], floor: "2021-01-01", runs: "", pause_s: 10 },
  settings: { query_id: "1234567", query_id_writable: true, query_id_length: 12,
    confirm_query_id: null, confirm_query_id_writable: true, token_page: "Client Portal",
    tiles: null, tile_default: ["net_pnl"], tile_keys: ["net_pnl"], tile_step: 1 },
  logbook: { day: null }, controls: { month: [], type: [], home: [] },
  month_range: [], months: [], selected_month: null, current_month: "2026-10",
  trade_types: [{ key: "all", label: "All trades" }], trade_type: "all",
  trade_type_label: "All trades", account_count: 1, fx: { base: "EUR", quotes: [] },
  stats: { days: [], net_pnl: null }, odte: { context: null }, broker_costs: { options: [] },
  journal: { review: { closed: 0 } },
};

/* The months the account has lived, newest first, as `month_range` sends them. */
const RANGE = ["2026-10", "2026-09", "2026-08", "2026-07", "2026-06", "2026-05",
  "2026-04", "2026-03", "2026-02", "2026-01"];
const TYPES = [
  { key: "all", label: "All trades", category: "OPT", offerable: true, note: "Every option." },
  { key: "odte", label: "0DTE", category: "OPT", offerable: true, note: "Same-day expiries." },
  { key: "equities", label: "Equities", category: "STK", offerable: true, note: "Shares." }];
const COSTS = ["OPT", "STK", "0DTE"].map((key) => ({ key, label: key, subset: key === "0DTE",
  offerable: true, note: "" }));
/** The payload as `build_state` scopes it to a read's `query` (URLSearchParams), for
    the tabs the period drives (Dashboard, Calendar) and Costs: the month asked for,
    or all time for one outside `RANGE`, with a fill on the 3rd of each month in
    scope; the trade type, or all trades for one it has not; the cost keys asked for,
    or options, and any key it offers none for read as a category. */
export function scoped(query) {
  const asked = query.get("month") ?? "current";
  const month = asked === "current" ? RANGE[0] : asked;
  const selected = RANGE.includes(month) ? month : null;
  const type = TYPES.find((t) => t.key === query.get("type")) ?? TYPES[0];
  const cost = query.getAll("cost");
  const categories = cost.filter((c) => c !== "0DTE");
  return { ...PAYLOAD, month_range: RANGE, months: RANGE, selected_month: selected,
    current_month: RANGE[0], trade_types: TYPES, trade_type: type.key, trade_type_label: type.label,
    controls: { month: ["dashboard", "calendar"], type: ["dashboard", "calendar", "trades", "review"],
      home: ["positions", "costs", "annual", "odte"] },
    settings: { ...PAYLOAD.settings, tiles: ["trades", "wins", "losses", "orders"] },
    stats: { ...PAYLOAD.stats, closes: 0, wins: 0, losses: 0, orders: 0, total_trades: 0,
      open_positions: 0, open_episodes: 0, open_premium: { base: 0, native: null, ccy: null },
      asset_category: type.category, months: {}, days: (selected ? [selected] : RANGE).map((mo) =>
        ({ day: `${mo}-03`, trades: 1, green: false, red: false, realized: null,
          cumulative: { base: 0, native: null, ccy: null } })) },
    strategies: [], pnl_rule: "", close_rule: "",
    broker_costs: { options: COSTS, empty: true, totals: { friction: {} }, fees: [], withholding: [],
      notes: {}, scope: { categories: categories.length ? categories : ["OPT"],
        subset: cost.includes("0DTE") ? "0DTE" : null, is_subset: cost.includes("0DTE") } } };
}

/** Run what falls due in the next `ms`: each timer at its time, and each interval
    (the shell's ticker) at its own period, an interval first when both are due. */
export async function advance(ms) {
  const end = clock.now + ms;
  for (;;) {
    for (let i = 0; i < 20; i++) await turn();
    const due = [...clock.timers].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
    const tick = clock.intervals.filter((iv) => iv.next <= end).sort((a, b) => a.next - b.next)[0];
    if (!due && !tick) { clock.now = end; for (let i = 0; i < 20; i++) await turn(); return; }
    if (tick && (!due || tick.next <= due[1].at)) {
      clock.now = tick.next;
      tick.next += tick.every;
      tick.fn(...tick.args);
      continue;
    }
    clock.now = due[1].at;
    clock.timers.delete(due[0]);
    due[1].fn(...due[1].args);
  }
}

/* ---- the server */
const asked = [], queries = [];
let route = () => undefined;
/** How the server answers, ahead of `answer`'s defaults: a function of the method,
    the path, the body sent and the query (URLSearchParams), returning a reply,
    `[status, reply]`, a promise of one (a reply held until it settles),
    "unreachable", or undefined for the default. */
export const serve = (how) => { route = how; };
/** How many times the page asked `what`, as "GET /api/state". */
export const count = (what) => asked.filter((a) => a === what).length;
/** The query of every request to `path`, in the order sent, as "month=2026-08". */
export const asks = (path) => queries.filter(([p]) => p === path).map(([, q]) => q);
function answer(method, path) {
  if (path === "/api/state") return PAYLOAD;
  if (path === "/api/pulse") return { stamp: PAYLOAD.stamp, clock: PAYLOAD.clock, collection: {} };
  if (path === "/api/update") return [503, { ok: false, kind: "offline", message: "offline." }];
  if (path === "/api/install/import") return { ok: true, previous: [] };
  return [404, { ok: false, kind: "missing", message: `nothing is served at ${path}.` }];
}
globalThis.fetch = async (path, init = {}) => {
  const method = (init.method ?? "GET").toUpperCase(), url = new URL(path, "http://127.0.0.1:1");
  asked.push(`${method} ${url.pathname}`);
  queries.push([url.pathname, url.searchParams.toString()]);
  await turn();
  const body = init.body ? JSON.parse(init.body) : null;
  let reply = await route(method, url.pathname, body, url.searchParams);
  if (reply === undefined) reply = answer(method, url.pathname);
  if (reply === "unreachable") throw new TypeError("fetch failed");
  const [status, sent] = Array.isArray(reply) ? reply : [200, reply];
  return { ok: status >= 200 && status < 300, status, json: async () => sent };
};

/* ---- the browser around the page, beyond browser.mjs's */
/** The browser starting to leave the page: whether the page asked it to confirm
    (`beforeunload`). */
export function leave() {
  const ev = { defaultPrevented: false, preventDefault() { ev.defaultPrevented = true; } };
  (onWindow.beforeunload ?? new Set()).forEach((listen) => listen(ev));
  return ev.defaultPrevented;
}
/* A reload leaves the page, so `asked` is whether the page asked to confirm the last one.
   The page stays in the harness after it, as it does when the reader answers Stay. */
Object.assign(location, { hash: "#tab=review", reloads: 0, asked: null,
  reload() { this.reloads++; this.asked = leave(); } });
export { location };

export const $ = (sel) => doc.querySelector(sel);
/** An element's text, its whitespace run together. */
export const text = (sel) => ($(sel)?.textContent ?? "").replace(/\s+/g, " ").trim();
/** A click on what `sel` finds now, as the shell's one listener hears it. */
export const press = (sel) => $(sel).fire("click");
/** `value` typed into the field `sel` finds now, as its input listener hears it. */
export const type = (sel, value) => { $(sel).value = value; return $(sel).fire("input"); };
/** The tab shown again, as the browser tells the page. */
export const showTab = () => (doc.listeners.visibilitychange ?? []).forEach((listen) => listen({}));

/** Load the page, as the browser does once its markup has parsed. */
export async function boot() {
  await import(new URL("app.js", STATIC));
  await advance(0);
}
