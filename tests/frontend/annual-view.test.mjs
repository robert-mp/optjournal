/* The Annual tab as the reader meets it, run by `node --test`: `annual()` over a
 * payload, read back through a stand-in document. */

import assert from "node:assert/strict";
import { test } from "node:test";

import { render } from "./dom.mjs";
import { S } from "../../src/optjournal/static/state.js";
import { annual } from "../../src/optjournal/static/annual-view.js";

const mo = (base) => ({ base, native: null, ccy: null });
const stats = (month, commissions = 1) => ({ month, total_trades: 3, orders: 2, closes: 1,
  wins: 1, losses: 0, win_rate: 100, net_pnl: mo(10), avg_win: mo(10), avg_loss: null,
  commissions: mo(commissions), green_days: 1, red_days: 0 });

const show = (says = null) => {
  S.state = { annual: [stats("2025"), stats("2026")], annual_total: { ...stats("ALL"), same_session: says },
    monthly: [stats("2025-12"), stats("2026-01")], fx: { base: "EUR", quotes: [] },
    close_rule: "A close is what the server says one is." };
  return render(annual());
};

test("a year's row in the month table spans every column its header draws", () => {
  const doc = show();
  const months = doc.querySelectorAll("table")[1];
  const cols = months.querySelectorAll("thead th").length;
  assert.deepEqual(months.querySelectorAll("tr.trgrp td").map((td) => Number(td.getAttribute("colspan"))),
    [cols, cols]);
});

test("the year table says what a close is in the server's words", () => {
  const tip = show().querySelector("h2 .tip").textContent.replace(/\s+/g, " ");
  assert.match(tip, /closes: A close is what the server says one is\. W, L and win rate/);
});

test("each row's commission cell is its own commission as the Dashboard prints it, a credit with its minus", () => {
  S.state = { annual: [stats("2025", 1.25), stats("2026", 2.5)],
    annual_total: { ...stats("ALL", 3.75), same_session: null },
    monthly: [stats("2025-12", 4), stats("2026-01", -0.5)], fx: { base: "EUR", quotes: [] },
    close_rule: "" };
  const commissions = (table) => {
    const heads = table.querySelectorAll("thead th").map((th) => th.textContent);
    return table.querySelectorAll("tbody tr").map((tr) => tr.querySelectorAll("td"))
      .filter((tds) => tds.length === heads.length)
      .map((tds) => tds[heads.indexOf("commission")].textContent);
  };
  assert.deepEqual(render(annual()).querySelectorAll("table").map(commissions),
    [["€1.25", "€2.50", "€3.75"], ["€4.00", "−€0.50"]]);
});
