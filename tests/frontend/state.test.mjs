/* The display-currency rules every view reads, run by `node --test`.
 *
 * These run the rules over the one `S` the page and every view module share,
 * rather than matching their source text, which passes for any spelling of the
 * right text and fails a rename.
 */

import assert from "node:assert/strict";
import test from "node:test";

import { render } from "./dom.mjs";
import { setClock } from "../../src/optjournal/static/format.js";
import {
  DISP, S, amountOf, basisOf, cash, ccyNote, conv, isNative, jobDoes, moneyOf, once, pending,
  scopeNote, unconv,
} from "../../src/optjournal/static/state.js";

/* A EUR account with one USD quote, the shape `/api/state` sends as `fx`. */
const FX = { base: "EUR", quotes: [{ code: "USD", per_base: 1.13, source: "position snapshot",
  as_of: "2026-10-20" }] };
function showing(ccy) {
  S.state = { fx: FX };
  S.ccy = ccy;
}

test("a loss keeps its minus, in base and as charged", () => {
  showing(null);
  assert.equal(moneyOf({ base: -4946.13, native: null, ccy: null }), "−€4,946.13");
  showing("USD");
  assert.equal(moneyOf({ base: -90, native: -100, ccy: "USD" }), "−$100.00");
});

test("a commission is in the currency it was billed in when the reader is in it, a credit signed", () => {
  // Restated from its base translation, $6.9652 billed would read $7.0021.
  const fee = { base: 6.2, native: 6.9652, ccy: "USD" };
  showing("USD");
  assert.equal(moneyOf(fee), "$6.97");
  showing(null);
  assert.equal(moneyOf(fee), "€6.20");
  showing("USD");
  assert.equal(moneyOf({ base: 6.2, native: null, ccy: null }), "$7.01",
    "a scope spanning currencies has no native figure, so it is restated");
  assert.equal(moneyOf({ base: -0.45, native: -0.5, ccy: "USD" }), "−$0.50", "a credit");
  assert.equal(moneyOf(null), "—");
});

test("a native figure is shown only in the currency it was charged in", () => {
  const usd = { base: 88.5, native: 100, ccy: "USD" };
  showing(null);
  assert.equal(moneyOf(usd), "€88.50");
  assert.equal(isNative(usd), false);
  showing("USD");
  assert.equal(moneyOf(usd), "$100.00");
  assert.equal(isNative(usd), true);
  assert.equal(isNative({ base: 88.5, native: null, ccy: "USD" }), false);
});

test("amountOf is the number moneyOf prints", () => {
  showing("USD");
  assert.equal(amountOf({ base: 88.5, native: 100, ccy: "USD" }), 100);
  assert.ok(Math.abs(amountOf({ base: 100, native: null, ccy: null }) - 113) < 1e-9);
  assert.equal(amountOf(null), null);
});

test("unconv takes a display amount back to base at the same rate", () => {
  showing("USD");
  assert.ok(Math.abs(conv(500) - 565) < 1e-9);
  assert.ok(Math.abs(unconv(conv(500)) - 500) < 1e-9);
  assert.equal(cash(500), "$565.00");
  showing(null);
  assert.equal(conv(500), 500, "no restatement in the base currency");
  assert.equal(unconv(500), 500);
});

test("a currency the account has no quote for displays in base", () => {
  showing("GBP");
  assert.equal(DISP(), "EUR");
  assert.equal(cash(10), "€10.00");
});

test("the basis on screen is one of three, and says which", () => {
  showing("USD");
  assert.equal(basisOf({ base: 1, native: 1.13, ccy: "USD" }), "as charged");
  assert.equal(basisOf({ base: 1, native: null, ccy: null }), "restated from EUR");
  showing(null);
  assert.equal(basisOf({ base: 1, native: null, ccy: null }), "IBKR's figure in EUR");
});

test("a restated currency names its rate and its source, and the base says nothing", () => {
  showing(null);
  assert.equal(ccyNote(), "");
  showing("USD");
  setClock({ now: Date.parse("2026-10-21T18:00:00Z") / 1000, today: "2026-10-21", zone: "America/New_York" });
  assert.equal(ccyNote(), "Totals restated from EUR into USD at 1.1300 (position snapshot 20 Oct); "
    + "IBKR's own figures are in EUR.");
});

test("a trade-type filter names what it narrowed and what it left alone on every tab it drives and no other, and Equities its switch", () => {
  const said = (html) => html.replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();
  const tabName = (id) => ({ dashboard: "Dashboard", calendar: "Calendar", trades: "Trades",
    review: "Journal", positions: "Holdings", costs: "Costs", annual: "Annual", odte: "0DTE" })[id];
  S.state = { trade_type_label: "0DTE <script>",
    trade_types: [{ key: "all", label: "Options", category: "OPT" },
      { key: "equities", label: "Equities", category: "STK", note: "The server's <note> on stocks." },
      { key: "odte", label: "0DTE", category: "OPT" }],
    controls: { type: ["dashboard", "calendar", "trades", "review"],
      home: ["positions", "costs", "annual", "odte"] } };
  S.type = null;
  assert.equal(scopeNote("dashboard", tabName), "");
  S.type = "odte";
  for (const tab of S.state.controls.type)
    assert.match(said(scopeNote(tab, tabName)), /^0DTE &lt;script&gt; only\. Holdings, Costs, Annual and 0DTE are unaffected\./, tab);
  for (const tab of [...S.state.controls.home, "portfolio", "market", "watchlist"])
    assert.equal(scopeNote(tab, tabName), "", `${tab} is not narrowed by the trade type`);
  S.type = "equities";
  assert.match(said(scopeNote("review", tabName)), /^Equities\. Dashboard, Calendar, Trades and Journal show STK activity; Holdings, Costs, Annual and 0DTE stay on options\./);
  assert.equal(render(scopeNote("review", tabName)).querySelector(".tip").textContent.trim(),
    "The server's <note> on stocks.", "the switch's tip is the type's note as the server sends it");
  S.type = null;
});


test("a job is named by the role the server sends, and a role no job has throws", () => {
  const jobs = [{ job: "bars_daily", role: "prices", label: "daily prices", schedule: "on weekdays" }];
  S.state = { scheduler: { scheduled: true, jobs } };
  assert.equal(jobDoes("prices", "fills it in"), "daily prices job (on weekdays) fills it in by itself");
  assert.throws(() => jobDoes("calendar", "fetches it"), /no job is for calendar/);
  S.state = { scheduler: { scheduled: false, jobs } };
  assert.equal(jobDoes("prices", "fills it in"),
    "daily prices job fills it in when it runs (this server runs no job by itself)",
    "a server that runs no scheduler promises nothing of it by itself, nor when");
});

test("a write whose busy draw throws is still sent, and its key handed back", async () => {
  const sent = [];
  let draws = 0;
  const draw = () => { if (++draws === 1) throw new TypeError("the shell could not draw"); };
  await assert.rejects(once("w", draw, async () => { sent.push("first"); }), TypeError);
  assert.deepEqual([sent, pending.has("w"), draws], [["first"], false, 2]);
  await once("w", draw, async () => { sent.push("second"); });
  assert.deepEqual(sent, ["first", "second"], "a later press sends again");
});
