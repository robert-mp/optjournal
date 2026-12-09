/* The Portfolio destination's two leaves as the reader meets them, run by
 * `node --test`: Holdings (the option book and the allocation) and Portfolio (net
 * liquidation against the money put in).
 */

import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

import { render } from "./dom.mjs";
import { setClock } from "../../src/optjournal/static/format.js";
import { R } from "../../src/optjournal/static/replay-view.js";
import { S } from "../../src/optjournal/static/state.js";
import { portfolio, positions } from "../../src/optjournal/static/portfolio-view.js";

const mo = (base, native = null, ccy = null) => ({ base, native, ccy });
const USD = { code: "USD", per_base: 1.13, source: "position snapshot", as_of: "2026-09-30" };

/* A row as the server sends it, its replay its own unless an open card holds it. */
function pos(key, over = {}) {
  return {
    position_key: key, replay_key: "pos:" + key, underlying_symbol: "SPY", underlying: "SPY",
    symbol: "SPY 590P",
    put_call: "P", strike: 590,
    expiry: "2026-12-18", side: "Short", position: -1, mark_price: 2.1, currency: "USD",
    value: mo(-186, -210, "USD"), cost_basis: mo(-221, -250, "USD"),
    unrealized: mo(35.4, 40, "USD"), report_date: "2026-09-30", record: "complete",
    held: true, ...over,
  };
}
function lc(anchor, over = {}) {
  return { anchor, underlying: "SPY", label: "Strangle", opened_at: "2026-09-01 10:00:00",
    held: true, value: mo(-372, -420, "USD"), ...over };
}
/* The sentences `history.RECORD_MEANS` ships, stood in for. */
const RECORDS = { "snapshot only": "has no fill on record.", "entry missing": "lacks its open." };
/* A replay with no bar stored, as the server sends one for every row's key. */
const unbarred = (key) => ({ key, underlying: "SPY", currency: "USD", bars: "no", intraday: false,
  points: [], strikes: [], band: [], marks: [], fills: [], events: [],
  opened_ts: null, closed_ts: null });
let doc;
function hold(ps, { holdings = [], replay = null, ccy = null,
  replays = Object.fromEntries(ps.map((p) => [p.replay_key, unbarred(p.replay_key)])),
  book = { value: mo(ps.reduce((n, p) => n + p.value.base, 0)) } } = {}) {
  Object.assign(S, { tab: "positions", ccy });
  R.replay = replay;
  S.state = { positions: ps, book, holdings, replays, history: { records: RECORDS },
    allocation: { as_of: null, nav: null, cash: null, cash_share: null, other: null,
      other_share: null, rows: [] },
    fx: { base: "EUR", quotes: [USD] }, scheduler: { scheduled: true, jobs: [{ job: "bars_daily",
      role: "prices", label: "daily prices", schedule: "Tuesday to Saturday at 12:30 Dublin time" }] } };
  doc = render(positions());
  return doc;
}
const one = (sel) => doc.querySelector(sel);
const said = (el) => el.textContent.replace(/\s+/g, " ").trim();
const $$ = (sel) => doc.querySelectorAll(sel);
const cells = (tr) => tr.querySelectorAll("td").map((td) => td.textContent.replace(/\s+/g, " ").trim());
const axis = (svg) => svg.querySelectorAll("text.axis").map((t) => t.textContent);

beforeEach(() => {
  setClock({ now: Date.parse("2026-10-15T15:00:00Z") / 1000, today: "2026-10-15", zone: "America/New_York" });
});

test("a strangle's two rows sit under its position, and the first of them alone draws its replay", () => {
  const only = { record: "snapshot only" };
  hold([pos("put", { replay_key: "S" }), pos("call", { put_call: "C", strike: 640, replay_key: "S" }),
    pos("solo", only), pos("bare", only)], { holdings: [lc("S")], replay: "S" });
  assert.deepEqual($$("tr.trgrp").map((tr) => cells(tr)[0]), [
    "SPY · Strangle, opened 1 Sep", "Ungrouped (no opening fill in the archive)",
    "Ungrouped (no opening fill in the archive)"]);
  assert.deepEqual($$("tr[data-replay]").map((tr) => tr.dataset.replay), ["S", "S", "pos:solo", "pos:bare"],
    "a row opens the replay its key names");
  assert.deepEqual($$("tr[data-replay]").map((tr) => tr.getAttribute("aria-expanded")),
    ["true", "false", "false", "false"]);
  assert.equal($$("tr.rpanel").length, 1, "two charts of one position");
  assert.equal(Number(one("tr.rpanel td").getAttribute("colspan")), $$("thead th").length,
    "the replay under a row spans every column the header draws");
});

test("a position opened before the archive is grouped as opened pre-archive", () => {
  hold([pos("put", { replay_key: "S" })], { holdings: [lc("S", { opened_at: null })] });
  assert.deepEqual($$("tr.trgrp").map((tr) => cells(tr)[0]), ["SPY · Strangle, opened pre-archive"]);
});

test("a row the fills have closed since its snapshot is grouped under the card that closed it", () => {
  hold([pos("put", { replay_key: "S", held: false })], { holdings: [lc("S", { held: false })] });
  assert.deepEqual($$("tr.trgrp").map((tr) => cells(tr)[0]),
    ["SPY · Strangle, closed since the snapshot"]);
  assert.deepEqual($$("tbody tr[data-replay]").map((tr) => cells(tr).at(-1)), ["complete"],
    "the heading says it of every row, so no row says it again");
});

test("a row the fills have closed since its snapshot says so, under a card that still holds another", () => {
  hold([pos("put", { replay_key: "S", held: false }), pos("call", { put_call: "C", strike: 640,
    replay_key: "S" })], { holdings: [lc("S")] });
  assert.deepEqual($$("tr.trgrp").map((tr) => cells(tr)[0]), ["SPY · Strangle, opened 1 Sep"]);
  assert.deepEqual($$("tbody tr[data-replay]").map((tr) => cells(tr).at(-1)),
    ["complete · closed since the snapshot", "complete"]);
});

test("the side reads as IBKR states it, coloured by its own rule, and the subtotal sits under value", () => {
  hold([pos("a", { replay_key: "S" }),
    pos("b", { side: "Long", position: 1, value: mo(90), replay_key: "S" })],
    { holdings: [lc("S", { value: mo(-96) })] });
  const heads = $$("thead th").map((th) => th.textContent);
  assert.equal(heads[1], "side");
  assert.deepEqual($$("td.side").map((td) => [td.className, td.textContent]),
    [["side sell", "Short"], ["side buy", "Long"]]);
  const valueAt = heads.indexOf("value");
  const grp = one("tr.trgrp").querySelectorAll("td");
  assert.deepEqual(grp.map((td) => Number(td.getAttribute("colspan") ?? 1)), [valueAt, 1, heads.length - valueAt - 1]);
  assert.equal(grp[1].textContent, "−€96.00", "the subtotal is not the sum of its rows' value");
});

test("the book value and a position's subtotal print as charged, as their rows do", () => {
  hold([pos("put", { replay_key: "S" }), pos("call", { put_call: "C", strike: 640, replay_key: "S" }),
    pos("solo")], { holdings: [lc("S")], ccy: "USD",
      book: { value: mo(-558, -630, "USD") } });
  assert.equal(said(one(".pills .pill b")), "−$630.00", "the book's base restated, not its dollars");
  assert.deepEqual($$("tr.trgrp").map((tr) => cells(tr)[1]), ["−$420.00", "−$210.00"]);
});

test("a row's value, cost basis and unrealised print as charged, through the one money rule", () => {
  hold([pos("a")], { ccy: "USD" });
  const row = cells($$("tbody tr").find((tr) => tr.className !== "trgrp"));
  assert.deepEqual(row.slice(3, 7), ["$2.10", "−$210.00", "−$250.00", "+$40.00"]);
});

test("the record is the row's own, as the server words it for optjournal history too", () => {
  /* `d` is a row the snapshot still holds whose episode fills have closed since. */
  hold([pos("a"), pos("b", { record: "entry missing" }), pos("c", { record: "snapshot only" }),
    pos("d", { record: "entry missing" })]);
  assert.deepEqual($$("tbody tr[data-replay]").map((tr) => cells(tr).at(-1)),
    ["complete", "entry missing", "snapshot only", "entry missing"]);
});

test("each record short of complete that a row shows is explained once, in the server's words", () => {
  const note = () => $$(".note").map(said).join(" | ");
  hold([pos("a"), pos("b", { record: "entry missing" }), pos("d", { record: "entry missing" })]);
  assert.equal(note(), "A position marked entry missing lacks its open.");
  hold([pos("b", { record: "entry missing" }), pos("c", { record: "snapshot only" })]);
  assert.equal(note(), "A position marked snapshot only has no fill on record. "
    + "A position marked entry missing lacks its open.");
  assert.equal(one(".note b").textContent, "snapshot only");
  hold([pos("a")]);
  assert.equal(note(), "");
});

test("the option book is dated by the book's own date, not by its first row's", () => {
  hold([pos("a", { report_date: "2026-09-30" })],
    { book: { value: mo(-186), as_of: "2026-10-02" } });
  assert.equal(said($$(".card .sub")[0]), "From the 2 Oct snapshot.");
});

test("the allocation is each name's share of net liquidation, drawn on a fixed scale, cash included", () => {
  hold([]);
  S.state.allocation = { as_of: "2026-09-30", nav: 25000, cash: 5000, cash_share: 0.2,
    other: null, other_share: null, rows: [{ holding: "TSLA", stock: 20000, options: -1500, net: 18500, share: 0.74 },
      { holding: "SPY", stock: 0, options: 1500, net: 1500, share: -1.2 }] };
  doc = render(positions());
  const rows = one("table.alloc").querySelectorAll("tbody tr");
  assert.deepEqual(rows.map((tr) => cells(tr).slice(0, 5)), [
    ["TSLA", "+€20,000.00", "−€1,500.00", "+€18,500.00", "74.0%"],
    ["SPY", "—", "+€1,500.00", "+€1,500.00", "−120.0%"],
    ["Cash", "", "", "+€5,000.00", "20.0%"]]);
  assert.deepEqual(rows.map((tr) => tr.querySelector(".abfill").getAttribute("width")), ["74.00", "100.00", "20.00"]);
  assert.equal(rows[1].querySelector(".abfill").className, "abfill neg");
  S.state.allocation.rows = [];
  assert.equal(render(positions()).querySelectorAll("table.alloc").length, 0);
});

test("what net liquidation holds beyond the rows and cash is a line of its own", () => {
  hold([]);
  S.state.allocation = { as_of: "2026-09-30", nav: 14012.34, cash: 10000, cash_share: 0.7137,
    other: 12.34, other_share: 0.00088,
    rows: [{ holding: "TSLA", stock: 4000, options: 0, net: 4000, share: 0.2855 }] };
  doc = render(positions());
  assert.deepEqual(one("table.alloc").querySelectorAll("tbody tr").map((tr) => cells(tr)[0]),
    ["TSLA", "Cash", "Accruals and other"]);
});

function worth(days, months, ccy = null) {
  Object.assign(S, { tab: "portfolio", ccy });
  S.state = { fx: { base: "EUR", quotes: [USD] }, portfolio: {
    days, months,
    total: { start: days[0].day, end: days.at(-1).day, nav: days.at(-1).nav, put_in: days.at(-1).put_in,
      start_nav: days[0].nav, deposits: days.at(-1).put_in - days[0].put_in, gain: days.at(-1).nav - days.at(-1).put_in },
  } };
  doc = render(portfolio());
  return doc;
}
const month = (m, over = {}) => ({ month: m, nav: 5200, deposits: 0, gain: 200, cash: 1000, stock: 4000,
  options: 200, other: 0, ...over });

test("net liquidation is drawn against the money put in, its axis in the currency on screen", () => {
  worth([{ day: "2026-09-01", nav: 5000, put_in: 5000 }, { day: "2026-09-02", nav: 5200, put_in: 5000 }],
    [month("2026-09")], "USD");
  assert.deepEqual(axis(one("svg.chart")), ["$5,700", "$5,800", "1 Sep", "2 Sep"]);
  assert.deepEqual($$(".stat .v").map((v) => v.textContent), ["$5,876.00", "$5,650.00", "+$226.00"]);
  worth([{ day: "2025-12-29", nav: 1, put_in: 1 }, { day: "2026-01-05", nav: 2, put_in: 1 }], [month("2026-01")]);
  assert.deepEqual(axis(one("svg.chart")).filter((t) => !t.startsWith("€")), ["29 Dec '25", "5 Jan '26"]);
  worth([{ day: "2026-09-01", nav: 5000, put_in: 5000 }], [month("2026-09")]);
  assert.equal($$("svg.chart").length, 0, "one session is not a line");
});

test("each legend key is a run of the line it names, wearing that line's class", () => {
  worth([{ day: "2026-09-01", nav: 5000, put_in: 5000 }, { day: "2026-09-02", nav: 5200, put_in: 5000 }],
    [month("2026-09")]);
  const keys = $$(".plegend svg").map((svg) =>
    svg.querySelectorAll("line").map((line) => line.getAttribute("class")).join(" "));
  assert.deepEqual(keys, ["pnav", "pput"]);
  const drawn = one("svg.chart").querySelectorAll("path").map((path) => path.getAttribute("class"));
  for (const key of keys) assert.ok(drawn.includes(key), `no ${key} line on the chart`);
});

test("the month table adds an other column only where the broker's total ever needs one", () => {
  const days = [{ day: "2026-08-31", nav: 5000, put_in: 5000 }, { day: "2026-09-30", nav: 5200, put_in: 5000 }];
  worth(days, [month("2026-08"), month("2026-09")]);
  assert.equal($$("table.pmon thead th").length, 7);
  assert.deepEqual($$("table.pmon tbody tr").map((tr) => cells(tr)[0]), ["Sep 2026", "Aug 2026"], "newest first");
  worth(days, [month("2026-08", { other: 12.5 }), month("2026-09")]);
  assert.equal($$("table.pmon thead th").at(-1).textContent, "other");
  assert.deepEqual($$("table.pmon tbody tr").map((tr) => cells(tr).at(-1)), ["€0.00", "€12.50"]);
});
