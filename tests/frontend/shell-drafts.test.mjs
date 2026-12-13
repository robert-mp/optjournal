/* A write-up typed and not saved, on a page in front of a server it can restart:
 * leaving the page asks the browser to confirm while the text differs from what the
 * server stored, whether the reader leaves or the page reloads itself, and only then. */
import assert from "node:assert/strict";
import { test } from "node:test";

import { $, PAYLOAD, advance, boot, count, leave, location, press, serve } from "./shell.mjs";

const CARD = { underlying: "GOOG", label: "Short put", status: "closed", anchor: "7", filed: "t:7",
  links: [], link_candidates: [], opened_at: "2026-09-24 10:00:00",
  closed_at: "2026-10-09 15:00:00", realized_pnl: { base: 100, native: null, ccy: null },
  unrealized: null, pnl_estimated: false, events: [] };
const STALE = { ...PAYLOAD, version: "0.5.3", install: { ...PAYLOAD.install, restartable: true },
  lifecycles: [CARD], replays: {}, watch_rules: { symbol_length: 8 },
  journal: { ...PAYLOAD.journal, adherence: [], orphans: [], orphan_links: [],
    fields: [{ name: "lessons", at: "close", label: "Key lessons", kind: "text", hint: "" },
      { name: "exit_trigger", at: "close", label: "What took it off", kind: "trigger", hint: "" }],
    triggers: [{ key: "target", label: "Hit the profit target", tap: "on target" }] } };
/* The entry the server holds for the card, merged on key presence as the server does. */
let stored = null;
serve((method, path, body) => {
  if (path === "/api/state") return { ...STALE, journal: { ...STALE.journal, entries: stored ? { 7: stored } : {} } };
  if (path === "/api/journal") {
    const { anchor, shows, ...values } = body;
    stored = { key: ["U1", "t:7"], lessons: null, exit_trigger: null, ...stored, ...values };
    return { ok: true, entry: stored };
  }
  if (path === "/api/restart") return { ok: true, boot: "b", wait_s: 3 };
  if (path === "/api/ping") return { ok: true, boot: "b2" };
  return undefined;
});
location.hash = "#tab=trades";
await boot();
const type = (sel, value) => { $(sel).value = value; return $(sel).fire("input"); };
const write = (value) => type("#j-lessons", value);

test("a page with nothing typed never asks, an open editor included", async () => {
  assert.equal(leave(), false);
  await press('tr[data-topen="7"]');
  await press('[data-jopen="7"]');
  assert.ok($("#j-lessons"), "the editor is open");
  assert.equal(leave(), false);
});

test("typed text asks, and typing it back to what the server holds stops asking", async () => {
  await write("took it at half");
  assert.equal(leave(), true);
  await write("");
  assert.equal(leave(), false);
});

test("a save that lands stops asking, and so does a tap that stores the chosen trigger", async () => {
  await write("took it at half");
  await press("[data-jsave]");
  await advance(100);
  assert.deepEqual([count("POST /api/journal"), stored.lessons], [1, "took it at half"]);
  assert.equal(leave(), false);
  await press('[data-jopen="7"]');
  await type("#j-exit_trigger", "target");
  assert.equal(leave(), true);
  await press('[data-jtrig="target"]');
  await advance(100);
  assert.deepEqual([count("POST /api/journal"), stored.exit_trigger], [2, "target"]);
  assert.equal(leave(), false);
});

test("closing the card and agreeing to drop its text stops asking", async () => {
  await write("a second thought");
  assert.equal(leave(), true);
  await press('tr[data-topen="7"]');
  assert.equal($("#j-lessons"), null, "the card is closed");
  assert.equal(leave(), false);
});

test("the page's own reload after Restart now asks while a write-up is not saved", async () => {
  await press('tr[data-topen="7"]');
  await press('[data-jopen="7"]');
  await write("typed before the restart");
  press("#restartgo");
  await advance(3000);
  assert.deepEqual([location.reloads, location.asked], [1, true]);
});

test("a page that stays after its own reload says to reload it, and keeps the buttons held", () => {
  assert.equal($("#msg").className, "warn");
  assert.match($("#msg").textContent, /Reload this page to use the new version/);
  assert.equal($("#restartgo").disabled, true);
});
