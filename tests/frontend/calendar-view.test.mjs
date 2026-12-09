/* The Calendar tab as the reader meets it, run by `node --test`: the month's grid,
 * its pills, and the day a reader picks.
 */

import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

import { render } from "./dom.mjs";
import { setClock } from "../../src/optjournal/static/format.js";
import { S } from "../../src/optjournal/static/state.js";
import { C, calendar, calendarView } from "../../src/optjournal/static/calendar-view.js";

const mo = (base, native = null, ccy = null) => ({ base, native, ccy });
/* A leg row as the Calendar gets it: one trade date's fills, and that date. */
const leg = (conid, tradeDate, fills) => ({ conid, symbol: conid, underlying_symbol: null,
  underlying: conid,
  buy_sell: "BUY", action: "open", strike: null, expiry: null, put_call: null, quantity: 1,
  avg_price: 10, currency: "USD", fills, trade_date: tradeDate,
  money: { proceeds: mo(-10) } });
const day = (d, base, over = {}) => ({ day: d, trades: 1, pnl_estimated: false,
  realized: mo(base), green: base > 0, red: base < 0, ...over });
/* What `stats_data` sends for each month the days fall in. */
function tally(days) {
  const out = {};
  for (const dy of days) {
    const m = (out[dy.day.slice(0, 7)] ??= { realized: mo(0), green_days: 0, red_days: 0 });
    m.realized = mo(m.realized.base + dy.realized.base);
    m.green_days += dy.green;
    m.red_days += dy.red;
  }
  return out;
}

let doc, draws, loads;
const ctx = { draw: () => draw() };
function draw() { draws++; doc = render(calendar(), { actions: [calendarView.actions], ctx }); }
function show(days, { month = "2026-09", ccy = null, calday = null, strategies = [],
  months = tally(days) } = {}) {
  Object.assign(S, { tab: "calendar", type: null, ccy });
  C.calday = calday;
  S.state = {
    stats: { month, days, months }, strategies, month_range: ["2026-10", "2026-09", "2026-08", "2026-07"],
    selected_month: month === "ALL" ? null : month, current_month: "2026-10",
    months: ["2026-09", "2026-08", "2026-07"],
    fx: { base: "EUR", quotes: [{ code: "USD", per_base: 1.0125, source: "position snapshot", as_of: "2026-09-30" }] },
  };
  /* The shell heals the URL's keys against the payload before it renders. */
  calendarView.url.heal();
  draw();
  draws = 0;
  return doc;
}
const one = (sel) => doc.querySelector(sel);
const $$ = (sel) => doc.querySelectorAll(sel);
const pill = (name) => $$(".pills .pill").find((p) => p.textContent.startsWith(name))
  .querySelector("b").textContent;

beforeEach(() => {
  draws = 0; loads = 0;
  ctx.load = async () => { loads++; };
  setClock({ now: Date.parse("2026-10-15T15:00:00Z") / 1000, today: "2026-10-15", zone: "America/New_York" });
});

test("the month's total is the one it is sent, as charged, in the currency on screen", () => {
  const usd = (d) => day(d, 99.3827, { realized: mo(99.3827, 100, "USD") });
  show([usd("2026-09-01"), usd("2026-09-02")], { ccy: "USD",
    months: { "2026-09": { realized: mo(198.7654, 200, "USD"), green_days: 2, red_days: 0 } } });
  assert.equal(pill("Month P/L"), "+$200.00");
  show([], { months: {} });
  assert.deepEqual([pill("Month P/L"), pill("Green days"), pill("Red days")], ["€0.00", "0", "0"],
    "a month with no day booked nothing");
});

test("under All time the grid lands on the newest month with a day, and its pills count that month", () => {
  show([day("2026-07-03", 50), day("2026-07-06", -10), day("2026-08-11", 20), day("2026-08-12", 5),
    day("2026-08-13", -1)], { month: "ALL" });
  assert.match(one("h2").textContent, /^Aug 2026/);
  assert.deepEqual([pill("Month P/L"), pill("Green days"), pill("Red days")], ["+€24.00", "2", "1"]);
  assert.match(one(".note").textContent.replace(/\s+/g, " "), /^Showing Aug 2026, the most recent month with activity/);
});

test("a day from the URL picks the grid it is on, and is the one cell selected", () => {
  show([day("2026-07-24", 50), day("2026-08-11", 20)], { month: "ALL", calday: "2026-07-24" });
  assert.match(one("h2").textContent, /^Jul 2026/);
  assert.deepEqual($$(".day.selected").map((d) => d.dataset.calday), ["2026-07-24"]);
});

test("a day carries its figure whole and compact, and names the exact one for a screen reader", () => {
  show([day("2026-09-03", -1729.42)]);
  const cell = one("[data-calday='2026-09-03']");
  assert.equal(cell.querySelector(".dplw").textContent, "−€1,729.42");
  assert.equal(cell.querySelector(".dpln").textContent, "−1.7k");
  assert.equal(cell.getAttribute("aria-label"), "3 Sep: 1 fill, −€1,729.42");
  assert.equal(cell.getAttribute("role"), "button");
  assert.equal($$("[data-calday]").length, 1, "a day with no fills is a drill-down target");
});

test("a day is picked and unpicked with a redraw, from the pointer or the keyboard, never a load", () => {
  show([day("2026-09-03", 10), day("2026-09-04", 20)], {
    strategies: [{ label: "Long stock", orders: [{ legs: [leg("S1", "2026-09-04", 1)] }] }] });
  one("[data-calday='2026-09-03']").fire("click");
  assert.deepEqual([C.calday, draws, loads], ["2026-09-03", 1, 0]);
  let held = false;
  one("[data-calday='2026-09-03']").fire("keydown", { key: "Enter", preventDefault() { held = true; } });
  assert.deepEqual([C.calday, held], [null, true]);
  one("[data-calday='2026-09-04']").fire("click");
  one("[data-calday-clear]").fire("click");
  assert.deepEqual([C.calday, draws, loads], [null, 4, 0]);
});

test("a picked day lists the legs traded on it with their strategy, and a day it cannot show heals", () => {
  /* A leg filled over two days arrives as a row for each, with that day's fills. */
  const strategies = [{ label: "Long stock", orders: [{ legs: [
    leg("S1", "2026-09-03", 1), leg("S1", "2026-09-04", 2)] }] }];
  show([day("2026-09-03", 0), day("2026-09-04", 0), day("2026-09-07", 0)], { calday: "2026-09-04", strategies });
  assert.equal(one(".grp .gl").textContent, "4 Sep · 2 fills");
  assert.deepEqual($$(".grp .leg .kchips .mono").map((m) => m.textContent), ["S1"]);
  assert.equal($$(".grp .leg .lbl-sm")[0].textContent, "Long stock");
  show([day("2026-09-03", 0), day("2026-09-04", 0)], { calday: "2026-09-03", strategies });
  assert.equal(one(".grp .gl").textContent, "3 Sep · 1 fill");
  show([day("2026-09-07", 0)], { calday: "2026-09-07", strategies });
  assert.equal(one(".note").textContent, "No trades to list for 7 Sep.");
  show([day("2026-09-07", 0)], { calday: "2026-09-08", strategies });
  assert.equal(C.calday, null);
});
