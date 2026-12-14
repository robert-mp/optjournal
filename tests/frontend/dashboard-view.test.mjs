/* The Dashboard as the reader meets it, run by `node --test`: its tiles over a
 * period's stats, the caption over them, and the performance curve under them.
 */

import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

import { render } from "./dom.mjs";
import { setClock } from "../../src/optjournal/static/format.js";
import { S, TILE_LABELS } from "../../src/optjournal/static/state.js";
import { dashboard } from "../../src/optjournal/static/dashboard-view.js";

const mo = (base, native = null, ccy = null) => ({ base, native, ccy });
const day = (d, base, over = {}) => ({ day: d, trades: 1, pnl_estimated: false,
  realized: mo(base, base, "EUR"), ...over });
/* Each day's running total, as `stats_data` sends it, unless the day states one. */
const run = (days) => {
  let total = 0;
  return days.map((dy) => ({ cumulative: mo(total += dy.realized.base), ...dy }));
};
const USD = { code: "USD", per_base: 1.13, source: "position snapshot", as_of: "2026-09-30" };

function stats(over = {}) {
  return {
    month: "2026-09", asset_category: "OPT", total_trades: 9, orders: 6,
    net_pnl: mo(120.5), commissions: mo(9.72, 11, "USD"), closes: 4, open_episodes: 5,
    open_positions: 3, wins: 3, losses: 1, win_rate: 75, avg_win: mo(50), avg_loss: mo(-29.5),
    avg_pnl: mo(30.1), profit_factor: 5.08, largest_win: mo(80), largest_loss: mo(-29.5),
    best_strategy: { label: "Short put", pnl: mo(150), decided: 3 },
    worst_strategy: { label: "Strangle", pnl: mo(-29.5), decided: 1 },
    open_premium: mo(210, 240, "USD"), open_premium_unknown: 0, net_liq_base: 25000, net_liq_date: "2026-09-30",
    gain_pct_of_net_liq: 0.48, green_days: 3, red_days: 1,
    ...over, days: run(over.days ?? [day("2026-09-01", 100), day("2026-09-02", 20.5)]),
  };
}
/* Every tile, in the order the server sends them, and the default it sends. */
const KEYS = Object.keys(TILE_LABELS);
const DEFAULT = KEYS.slice(0, 12);
let doc;
function show(over = {}, { tiles = null, ccy = null, says = null } = {}) {
  Object.assign(S, { tab: "dashboard", type: null, ccy });
  S.state = {
    stats: { ...stats(over), same_session: says },
    settings: { tiles, tile_keys: KEYS, tile_default: DEFAULT },
    trade_type_label: "Options",
    close_rule: "A close is what the server says one is.",
    pnl_rule: "P&L is what the server says it is.",
    fx: { base: "EUR", quotes: [USD] },
  };
  doc = render(dashboard());
  return doc;
}
const one = (sel) => doc.querySelector(sel);
const $$ = (sel) => doc.querySelectorAll(sel);
const classes = (el) => el.className.split(" ").filter(Boolean);
const tile = (key) => {
  const el = one(`[data-tile=${key}]`);
  return { k: el.querySelector(".k").textContent, v: el.querySelector(".v"),
    tip: el.querySelector(".tip")?.textContent ?? "" };
};
const said = (el) => el.textContent.replace(/\s+/g, " ").trim();
const axis = (svg) => svg.querySelectorAll("text.axis").map((t) => t.textContent);

beforeEach(() => {
  setClock({ now: Date.parse("2026-10-15T15:00:00Z") / 1000, today: "2026-10-15", zone: "America/New_York" });
});

test("the headline counts closes in every category, as the wins and losses beside it do", () => {
  for (const asset_category of ["OPT", "STK"]) {
    show({ asset_category });
    assert.deepEqual([tile("trades").k, tile("trades").v.textContent, tile("trades").tip],
      ["Closes", "4", "9 fills, 6 orders"], asset_category);
  }
});

test("the statistics say what P&L and a close are in the server's words", () => {
  show();
  assert.match(said(one("h2 .tip")), new RegExp("^P&L is what the server says it is\\. "
    + "Wins and losses count closes\\. A close is what the server says one is\\. Scope:"));
  show({ closes: 0, wins: 0, losses: 0 });
  assert.match(said(one(".note .tip")), /A close is what the server says one is\./,
    "the empty state waits for a close as the server defines one");
});

test("Commissions is the charge as billed, tinted as a cost, and sized like every tile", () => {
  show({}, { tiles: ["net_pnl", "commissions", "open_premium", "trades"], ccy: "USD" });
  assert.equal(tile("commissions").v.textContent, "$11.00", "not the charge as billed");
  assert.deepEqual(classes(tile("commissions").v), ["v", "fig", "neg"]);
  assert.equal(tile("open_premium").v.textContent, "+$240.00", "the premium bypasses the as-charged rule");
  /* The stylesheet sizes a figure to its tile, so a long one wears the classes a
     short one does. */
  show({ commissions: mo(12345678.9), net_pnl: mo(-12345678.9) },
    { tiles: ["net_pnl", "commissions", "open_premium", "trades"] });
  assert.equal(tile("commissions").v.textContent, "€12,345,678.90", "a cost was given a minus");
  assert.deepEqual(classes(tile("commissions").v), ["v", "fig", "neg"]);
  assert.deepEqual(classes(tile("net_pnl").v), ["v", "fig", "neg"]);
  show({ commissions: mo(0) }, { tiles: ["net_pnl", "commissions", "open_premium", "trades"] });
  assert.deepEqual(classes(tile("commissions").v), ["v", "fig"], "nothing charged is no cost");
});

test("Open Premium says how many open contracts it leaves out for a cost no record states", () => {
  show({}, { tiles: ["net_pnl", "commissions", "open_premium", "trades"] });
  assert.equal(tile("open_premium").tip,
    "collected on shorts, paid on longs · not in Net P&L until it closes");
  show({ open_premium_unknown: 2 }, { tiles: ["net_pnl", "commissions", "open_premium", "trades"] });
  assert.equal(tile("open_premium").tip, "collected on shorts, paid on longs · not in Net P&L"
    + " until it closes · 2 open contracts of unknown cost left out");
});

test("a tile's sign and its hue are the figure it prints, both signs as text", () => {
  /* In dollars the month lost $5.00 as charged, while its base restatement, each
     row converted at its own day's rate, reads +€38. The hue follows the minus on
     screen, and a gain carries its + in the text a reader copies. */
  show({ net_pnl: mo(38, -5, "USD") }, { tiles: ["net_pnl", "avg_win", "avg_loss", "trades"],
    ccy: "USD" });
  assert.equal(tile("net_pnl").v.textContent, "−$5.00");
  assert.deepEqual(classes(tile("net_pnl").v), ["v", "fig", "neg"]);
  show({}, { tiles: ["net_pnl", "avg_win", "avg_loss", "trades"] });
  assert.equal(tile("net_pnl").v.textContent, "+€120.50");
  assert.deepEqual(classes(tile("net_pnl").v), ["v", "fig", "pos"]);
  assert.equal(tile("avg_loss").v.textContent, "−€29.50");
});

test("a net commission credit prints as a credit: its minus and a gain's tint", () => {
  show({ commissions: mo(-0.5) }, { tiles: ["net_pnl", "commissions", "open_premium", "trades"] });
  assert.equal(tile("commissions").v.textContent, "−€0.50");
  assert.deepEqual(classes(tile("commissions").v), ["v", "fig", "pos"]);
});

test("the open pill counts positions, and goes when a tile drawn shows them", () => {
  show();
  assert.equal(said(one(".pills .pill")), "open 3");
  show({}, { tiles: ["net_pnl", "trades", "open_positions", "wins"] });
  assert.equal($$(".pills .pill").length, 0);
  show({}, { tiles: ["net_pnl", "trades", "open_premium", "wins"] });
  assert.equal(said(one(".pills .pill")), "open 3");
});

test("a side nothing closed on reads as a fact once something has closed, on both sides and Profit Factor, and a dash until then", () => {
  const nil = (key) => [tile(key).v.querySelector(".nil")?.textContent, tile(key).tip];
  show({ wins: 0, losses: 2, closes: 2, avg_win: null, largest_win: null, profit_factor: 0 },
    { tiles: KEYS });
  for (const key of ["avg_win", "largest_win"])
    assert.deepEqual(nil(key), ["none yet", "2 closed, none at a profit"], key);
  show({ wins: 3, losses: 0, avg_loss: null, largest_loss: null, profit_factor: null },
    { tiles: KEYS });
  for (const key of ["avg_loss", "largest_loss"])
    assert.deepEqual(nil(key), ["none yet", "4 closed, none at a loss"], key);
  assert.deepEqual(nil("profit_factor"), ["no losses", "4 closed, none at a loss"]);
  /* Scratches alone: closes, and neither a win nor a loss. */
  show({ wins: 0, losses: 0, closes: 2, avg_win: null, avg_loss: null, largest_win: null,
    largest_loss: null, profit_factor: null }, { tiles: KEYS });
  assert.deepEqual(nil("avg_win"), ["none yet", "2 closed, none at a profit"]);
  assert.deepEqual(nil("profit_factor"), ["no losses", "2 closed, none at a loss"]);
  show({ wins: 0, losses: 0, closes: 0, avg_win: null, avg_loss: null, largest_win: null,
    largest_loss: null, profit_factor: null }, { tiles: KEYS });
  for (const key of ["avg_win", "avg_loss", "largest_win", "largest_loss", "profit_factor"])
    assert.equal(tile(key).v.textContent, "—", key);
  assert.equal(tile("profit_factor").tip, "nothing closed yet");
});

test("with nothing closed, the note states the open premium as its tile does", () => {
  show({ closes: 0 }, { tiles: ["net_pnl", "commissions", "open_premium", "trades"], ccy: "USD" });
  assert.equal(tile("open_premium").v.textContent, "+$240.00");
  assert.match(said(one(".note")), /The \$240\.00 net premium in 3 open positions/);
});

test("every tile renders, in the order chosen, and no choice draws the server's default", () => {
  show({}, { tiles: KEYS });
  assert.deepEqual($$("[data-tile]").map((el) => el.dataset.tile), KEYS);
  assert.deepEqual(KEYS.map((key) => tile(key).k), KEYS.map((key) => TILE_LABELS[key]),
    "a tile is worded as the chooser in Settings lists it");
  show({}, { tiles: [...KEYS].reverse() });
  assert.deepEqual($$("[data-tile]").map((el) => el.dataset.tile), [...KEYS].reverse());
  show({});
  assert.deepEqual($$("[data-tile]").map((el) => el.dataset.tile), DEFAULT);
});

test("the curve's axis is in the display currency at values round there, its dates short", () => {
  show({ days: [day("2026-09-01", 1000), day("2026-09-02", 500)] }, { ccy: "USD" });
  assert.deepEqual(axis(one("svg.chart")), ["$0", "$1,000", "1 Sep", "2 Sep"]);
  show({ days: [day("2026-07-24", 10), day("2026-08-07", 20)] });
  assert.deepEqual(axis(one("svg.chart")).filter((t) => !t.startsWith("€")), ["24 Jul", "7 Aug"]);
  show({ days: [day("2025-12-29", 10), day("2026-01-05", 20)] });
  assert.deepEqual(axis(one("svg.chart")).filter((t) => !t.startsWith("€")), ["29 Dec '25", "5 Jan '26"]);
  assert.equal(one("svg.chart").getAttribute("preserveAspectRatio"), "xMidYMid meet");
});

test("the curve is an image with a name a screen reader says", () => {
  show();
  const svg = one("svg.chart");
  assert.deepEqual([svg.getAttribute("role"), svg.getAttribute("aria-label")],
    ["img", "Running total of realised P&L over the period"]);
});

test("a dot's running total is the one it is sent, as charged, in the currency on screen", () => {
  const usd = (d, total) => day(d, 99.3827, { realized: mo(99.3827, 100, "USD"),
    cumulative: mo(99.3827 * total, 100 * total, "USD") });
  show({ days: [usd("2026-09-01", 1), usd("2026-09-02", 2)] }, { ccy: "USD" });
  assert.match($$("svg.chart circle title").at(-1).textContent, /· total \$200\.00 \(1 fill\)$/);
});

test("a curve crossing zero is one area painted twice, clipped at zero", () => {
  show({ days: [day("2026-09-01", 100), day("2026-09-02", -300), day("2026-09-03", 400)] });
  const svg = one("svg.chart");
  const fills = svg.querySelectorAll("path[fill]").filter((p) => p.getAttribute("fill").startsWith("url("));
  assert.deepEqual(fills.map((p) => [p.getAttribute("fill"), p.getAttribute("clip-path")]),
    [["url(#gpos)", "url(#cabove)"], ["url(#gneg)", "url(#cbelow)"]]);
  assert.equal(fills[0].getAttribute("d"), fills[1].getAttribute("d"), "two hand-built areas");
  assert.deepEqual(svg.querySelectorAll("circle").map((c) => c.className), ["cdot pos", "cdot neg", "cdot pos"]);
});

test("the caption says what the server says of same-session fills, its count in bold", () => {
  const caption = () => said(one(".crow .sub"));
  show();
  assert.equal(caption(), "");
  show({}, { says: { count: "3 same-session fills (newest 12 Oct)", means: "Their P&L is estimated." } });
  assert.equal(caption(), "3 same-session fills (newest 12 Oct). Their P&L is estimated.");
  assert.equal(one(".crow .sub b.warn2").textContent, "3 same-session fills (newest 12 Oct)");
});

test("the NAV gain tile says the NAV and the day it is from, and asks for NAV when no statement states one", () => {
  const gain = () => [tile("gain").v.textContent, tile("gain").tip];
  show({}, { tiles: ["net_pnl", "gain", "trades", "wins"] });
  assert.deepEqual(gain(), ["+0.48%", "NAV €25,000.00 · 30 Sep"]);
  show({ net_liq_base: null, net_liq_date: null, gain_pct_of_net_liq: null },
    { tiles: ["net_pnl", "gain", "trades", "wins"] });
  assert.deepEqual(gain(), ["—", "enable Net Asset Value (NAV) in Base on the Flex query"]);
});
