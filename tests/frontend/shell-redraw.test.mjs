/* What the reader is in survives a redraw, which replaces every node the shell
 * draws: a field's text, caret and focus, a ticked box, a replay's scrubbed bar (and
 * not another replay's), and focus on the control drawn in the pressed one's place.
 * Holdings with two contracts, each opening its own replay from the pointer or the
 * keyboard, and the Settings panel.
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { $, PAYLOAD, advance, boot, location, press, serve } from "./shell.mjs";

const T0 = Date.parse("2026-10-14T13:30:00Z") / 1000;
const mo = (base) => ({ base, native: null, ccy: null });
const replay = (key) => ({ key, underlying: "SPY", currency: "USD", bars: "hourly", intraday: true,
  points: [0, 1, 2, 3].map((i) => [T0 + i * 3600, 590 + i]), strikes: [], opened_ts: T0,
  closed_ts: null, fills: [], marks: [], band: [], events: [] });
const pos = (key) => ({ position_key: key, replay_key: `pos:${key}`, underlying_symbol: "SPY",
  underlying: "SPY", symbol: `SPY 59${key}P`, put_call: "P", strike: 590, expiry: "2026-12-18",
  side: "Short", position: -1, mark_price: 2.1, currency: "USD", value: mo(-186),
  cost_basis: mo(-221), unrealized: mo(35), report_date: "2026-09-30", record: "complete",
  held: true });
const STATE = { ...PAYLOAD, positions: [pos("0"), pos("1")],
  replays: { "pos:0": replay("pos:0"), "pos:1": replay("pos:1") }, holdings: [],
  history: { records: {} }, book: { value: mo(-372), as_of: "2026-09-30" },
  allocation: { rows: [] }, strategies: [],
  controls: { month: ["dashboard", "calendar"], type: ["dashboard", "calendar", "trades", "review"],
    home: ["positions", "costs", "annual", "odte"] },
  month_range: ["2026-10", "2026-09", "2026-08"], stats: { days: [], months: {}, net_pnl: null } };
serve((method, path, body, query) => (path === "/api/state"
  ? { ...STATE, selected_month: { current: "2026-10", all: null }[query.get("month")] ?? query.get("month") }
  : undefined));
location.hash = "#tab=positions&replay=pos:0";
await boot();
const redraw = () => press("#edition");

test("a redraw keeps the text typed into a field, its caret and its focus", async () => {
  await press("#cog");
  const typed = $("#qid");
  typed.value = "half a sentence";
  await typed.fire("input");
  typed.focus();
  typed.setSelectionRange(3, 3);
  await redraw();
  const field = $("#qid");
  assert.notEqual(field, typed, "the panel was drawn again");
  assert.deepEqual([field.value, document.activeElement === field, field.selectionStart],
    ["half a sentence", true, 3]);
});

test("a redraw keeps a ticked box ticked and an unticked one unticked", async () => {
  $("#rloop").checked = true;
  $("#rstops").checked = false;
  await redraw();
  assert.deepEqual([$("#rloop").checked, $("#rstops").checked], [true, false]);
});

test("a scrubbed replay keeps its bar across a redraw, and another replay opens at its own end", async () => {
  $("#rscrub").value = "0";
  await $("#rscrub").fire("input");
  await redraw();
  assert.equal($("#rscrub").value, "0");
  await press('tr[data-replay="pos:1"]');
  assert.deepEqual([$("#rscrub").dataset.subject, $("#rscrub").value], ["pos:1", "3"]);
});

test("a holding's row opens its replay from the keyboard, Enter or Space pressed on it, as a button does", async () => {
  let prevented = 0;
  const key = (k, row) => $(`tr[data-replay="${row}"]`)
    .fire("keydown", { key: k, preventDefault: () => prevented++ });
  await key("Enter", "pos:0");
  assert.equal($("#rscrub")?.dataset.subject, "pos:0", "Enter on the row did not open its replay");
  await key(" ", "pos:1");
  assert.equal($("#rscrub")?.dataset.subject, "pos:1", "Space on the row did not open its replay");
  assert.equal(prevented, 2);
});

test("focus goes back to the control drawn in the pressed one's place, counted within its region", async () => {
  const holdings = '#body [data-tab="positions"]';
  assert.ok($('#rail [data-tab="positions"]'), "the rail's tab shares the sub-view button's hook");
  $(holdings).focus();
  await press(holdings);
  assert.equal(document.activeElement, $(holdings));
  await press("#cog"); // the tab press closed Settings, where #adv lives
  $("#adv summary").focus();
  await redraw();
  assert.equal(document.activeElement, $("#adv summary"), "a keyless control by its place in its keyed box");
  $("#sync").focus();
  await redraw();
  assert.equal(document.activeElement, $("#sync"), "a control the redraw does not write keeps it");
});

test("a month step hands focus to the stepper's button by its label, though the month it leads to moved", async () => {
  location.hash = "#tab=calendar";
  window.onhashchange();
  await advance(0);
  $('[aria-label="Previous period"]').focus();
  await press('[aria-label="Previous period"]');
  await advance(0);
  const back = document.activeElement;
  assert.deepEqual([back.getAttribute("aria-label"), back.dataset.month, back.isConnected],
    ["Previous period", "2026-08", true]);
  assert.deepEqual([$("#msg").getAttribute("role"), $("#msg").getAttribute("aria-live")],
    ["status", "polite"], "what the app says is announced");
});
