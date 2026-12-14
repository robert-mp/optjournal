/* The URL is the view. A link's scope is read before the first load, a typed hash
 * reads again only when it moves what the server answers, every key the payload can
 * show round-trips and a key it cannot show heals out, a tab press is the one
 * history entry, and the month stepper walks the account's range through a read.
 * Booted from a link naming a month and a trade type, over a server that scopes
 * its payload to each read (`scoped`).
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { $, PAYLOAD, advance, asks, boot, count, location, press, scoped, serve, text } from "./shell.mjs";

const USD = { code: "USD", per_base: 1.13, source: "trade", as_of: "2026-10-20" };
const VIEWS = { positions: [], holdings: [], replays: { 7: {} }, history: { records: {} },
  book: { value: null, as_of: null }, allocation: { rows: [] }, watchlist: [{ symbol: "DELL" }],
  market: [{ key: "" }, { key: "next" }, { key: "after-next" }],
  odte: { context: { fresh: true, spx_prev_close: 7706.03, vix: 18.25 } } };
let stamp = 1, over = (st) => st;
serve((method, path, body, query) => (path === "/api/pulse"
  ? { stamp: String(stamp), clock: PAYLOAD.clock, collection: {} }
  : path === "/api/state"
    ? over({ ...scoped(query), ...VIEWS, stamp: String(stamp), fx: { base: "EUR", quotes: [USD] } })
    : undefined));
location.hash = "#month=2026-08&type=odte";
await boot();

const go = async (hash) => { location.hash = hash; window.onhashchange(); await advance(0); };
/* The server's data moves: the next minute's pulse finds a new stamp and reads again. */
const reread = async (patch = (st) => st) => { over = patch; stamp++; await advance(65000); };
const reads = () => count("GET /api/state");
const lastAsk = () => asks("/api/state").at(-1);
const tab = () => $('#rail [aria-current="page"]').dataset.tab;
const stepper = () => ["Previous period", "Next period"].map((label) => {
  const b = $(`[aria-label="${label}"]`);
  return [b.dataset.month, b.disabled];
});

test("a link's month and trade type are read before the first load, which is the only one", () => {
  assert.deepEqual([reads(), asks("/api/state")[0], location.hash],
    [1, "month=2026-08&type=odte", "#type=odte&month=2026-08"]);
});

test("a tab press is a history entry; a month step and a currency press replace the one in force", async () => {
  const moved = [], { pushState, replaceState } = history;
  history.pushState = (...a) => { moved.push("push"); pushState(...a); };
  history.replaceState = (...a) => { moved.push("replace"); replaceState(...a); };
  const entries = async (sel) => { moved.length = 0; await press(sel); await advance(0); return [...moved]; };
  assert.deepEqual(await entries('#rail [data-tab="calendar"]'), ["push"]);
  assert.deepEqual(await entries('[aria-label="Previous period"]'), ["replace"]);
  assert.deepEqual(await entries('[data-ccy="USD"]'), ["replace"]);
  assert.deepEqual(await entries('#rail [data-tab="calendar"]'), [], "the tab in force adds none");
  Object.assign(history, { pushState, replaceState });
});

test("the currency toggle says the rate each button restates at, and the caption names it", () => {
  assert.deepEqual($("#vpop").querySelectorAll("[data-ccy]").map((b) => b.getAttribute("title")), [
    "EUR is the account base currency — IBKR's own conversions, unrestated.",
    "Totals restated from EUR at 1.1300 USD per EUR (trade 20 Oct). Contract prices stay in their own currency."]);
  assert.equal(text(".ccynote"), "restated at 1.1300 USD/EUR · 20 Oct");
});

test("beside the stepper is the month's net P&L as charged, in the currency on screen", async () => {
  await reread((st) => ({ ...st, stats: { ...st.stats, net_pnl: { base: 100, native: 123.45, ccy: "USD" } } }));
  assert.deepEqual([text("#period .ppl"), $("#period .ppl").classList.contains("pos")], ["+$123.45", true]);
});

test("a currency with no symbol is named once, on its button and on the options button", async () => {
  await reread((st) => ({ ...st, fx: { base: "CHF", quotes: [{ ...USD, code: "CAD" }] } }));
  assert.deepEqual([$("#vpop").querySelectorAll("[data-ccy]").map((b) => b.textContent), text("#vbtn")],
    [["CHF", "CAD"], "0DTE · CHF ▾"]);
});

test("the view options' account line counts the accounts the statements name", async () => {
  const said = [];
  for (const n of [0, 1, 2]) {
    await reread((st) => ({ ...st, account_count: n }));
    said.push(text(".vacct"));
  }
  assert.deepEqual(said, ["No statements", "Single account", "2 accounts"]);
});

test("the kicker is the log day, since the first one, and the names carried, the overflow counted", async () => {
  const said = [];
  for (const logbook of [{ day: 348, opened: "2025-08-28", carrying: ["TSLA", "GOOG", "META", "PLTR", "SPY"] },
    { day: 2, opened: "2026-10-20", carrying: [] }, { day: null }]) {
    await reread((st) => ({ ...st, logbook }));
    said.push(text("#kicker"));
  }
  assert.deepEqual(said, ["Log day 348 · since 28 Aug 2025 · carrying TSLA GOOG META PLTR +1 more",
    "Log day 2 · since 20 Oct 2026 · flat", "Bitácora"]);
  over = (st) => st;
});

test("a tab the hash names is drawn only where it exists, and a hash naming none draws the Dashboard", async () => {
  const drawn = [];
  for (const hash of ["#tab=costs", "#tab=bogus", "#tab=costs", "#tab=constructor", "#tab=costs",
    "#month=all", "#tab=positions"]) {
    await go(hash);
    drawn.push(tab());
  }
  assert.deepEqual(drawn, ["costs", "dashboard", "costs", "dashboard", "costs", "dashboard", "positions"]);
});

test("a typed hash reads again only when it moves what the server would answer", async () => {
  const read = [];
  for (const [from, to] of [["#tab=costs&cost=OPT", "#tab=costs&cost=STK"],
    ["#tab=calendar", "#tab=calendar&calday=2026-08-03"], ["#month=2026-09&type=odte", "#month=2026-09"],
    ["#tab=calendar", "#tab=dashboard"], ["#tab=costs&cost=OPT", "#tab=costs&cost=OPT&theme=ledger"],
    ["#month=2026-08&calday=2026-08-03", "#month=2026-08&calday=2026-08-04"],
    ["#tab=calendar", "#tab=calendar&wsym=DELL"]]) {
    await go(from);
    const before = reads();
    await go(to);
    read.push(reads() - before);
  }
  assert.deepEqual(read, [1, 1, 1, 0, 0, 0, 0]);
});

test("every key a view writes survives the draw, and one naming what the payload cannot show heals out", async () => {
  await go("#tab=calendar&type=odte&month=2026-08&ccy=usd&theme=ledger&cost=opt&calday=2026-08-03&"
    + "replay=7&spx=7700&vix=19&call=7780&put=7600&strikes=all&strikesort=desc&week=next&wsym=dell");
  assert.equal(location.hash, "#tab=calendar&type=odte&month=2026-08&ccy=USD&theme=ledger&"
    + "calday=2026-08-03&replay=7&cost=OPT&spx=7700&vix=19&call=7780&put=7600&strikes=all&"
    + "strikesort=desc&week=next&wsym=DELL");
  await go("#tab=bogus&ccy=sek&theme=bogus&calday=2026-08-04&replay=8&spx=7706.03&vix=18.25&"
    + "week=fortnight&wsym=amd");
  assert.equal(location.hash, "#month=2026-08", "a day's month stays, since the figures are that month's");
});

test("a month step reads its month, leaves the day, and stops at All time and at the newest", async () => {
  await go("#tab=calendar&month=2026-01&calday=2026-01-03");
  assert.deepEqual(stepper(), [["all", false], ["2026-02", false]]);
  const before = reads();
  await press('[aria-label="Previous period"]');
  await advance(0);
  assert.deepEqual([reads() - before, lastAsk(), location.hash, text("#period .plabel")],
    [1, "month=all", "#tab=calendar&month=all", "All time"], "the day holds fills under All time too");
  assert.deepEqual(stepper(), [["", true], ["2026-01", false]]);
  await go("#tab=calendar&month=2026-09");
  await press('[aria-label="Next period"]');
  await advance(0);
  assert.deepEqual([lastAsk(), location.hash], ["month=current", "#tab=calendar"],
    "a step onto the current month is the default again");
  assert.deepEqual(stepper(), [["2026-09", false], ["", true]]);
});

test("the month picker offers every browsable month and loads the one pressed", async () => {
  await go("#tab=calendar&month=2026-09");
  const picker = () => $("#mpop").querySelectorAll("[data-month]");
  assert.deepEqual(picker().map((b) => b.dataset.month), ["all", "2026-01", "2026-02", "2026-03",
    "2026-04", "2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10"],
    "a month outside the range is a gap rather than a button");
  assert.deepEqual(picker().filter((b) => b.getAttribute("aria-pressed") === "true")
    .map((b) => b.dataset.month), ["2026-09"]);
  await press('#mpop [data-month="2026-01"]');
  await advance(0);
  assert.deepEqual([lastAsk(), location.hash, text("#period .plabel")],
    ["month=2026-01", "#tab=calendar&month=2026-01", "Jan 2026"]);
});

test("a linked day's month is kept when the same link is followed again and when the day is cleared", async () => {
  await go("#tab=calendar");
  await go("#tab=calendar&calday=2026-08-03");
  assert.equal(location.hash, "#tab=calendar&month=2026-08&calday=2026-08-03");
  const before = reads();
  await go("#tab=calendar&calday=2026-08-03");
  assert.deepEqual([reads() - before, location.hash], [0, "#tab=calendar&month=2026-08&calday=2026-08-03"]);
  await press('[data-calday="2026-08-03"]');
  assert.equal(location.hash, "#tab=calendar&month=2026-08");
  await press('[data-type="odte"]');
  await advance(0);
  assert.equal(lastAsk(), "month=2026-08&type=odte");
});

test("a typed month outside the account heals to the All time the server answered it with", async () => {
  await go("#month=2026-08");
  await go("#month=1999-01");
  assert.deepEqual([text("#period .plabel"), location.hash, stepper()[0]], ["All time", "#month=all", ["", true]]);
  await press('[data-type="odte"]');
  await advance(0);
  assert.equal(lastAsk(), "month=all&type=odte", "the next read asks for the figures on screen");
});

test("a cost key no option has drops out of the hash and the read, alone or among known ones", async () => {
  await go("#tab=costs");
  await go("#tab=costs&cost=BOGUS");
  assert.deepEqual([location.hash, asks("/api/state").slice(-2)], ["#tab=costs", ["month=current&cost=BOGUS",
    "month=current"]]);
  await go("#tab=costs&cost=opt&cost=BOGUS&cost=0DTE");
  assert.deepEqual([location.hash, lastAsk()], ["#tab=costs&cost=OPT&cost=0DTE", "month=current&cost=OPT&cost=0DTE"]);
});
