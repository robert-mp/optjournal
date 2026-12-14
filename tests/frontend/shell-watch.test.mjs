/* The Watchlist in the page. Opening it asks for its quotes at once, not at the
 * ticker's next tick, and each ask spends the server's feeds on every watched symbol,
 * so the redraws and the Refresh pressed while one is out ask nothing more, and one
 * that failed is not asked again until its interval has passed. A watch added says
 * so in a note that carries the symbol's markup, and a success's note leaves when
 * its own fade ends, not one inside it. One added while an ask is out, which the
 * server answers without it, is asked for as soon as that ask lands.
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { $, PAYLOAD, advance, boot, count, press, serve, text } from "./shell.mjs";

/* A watched row with every key the serializer sends, settled and unheld. */
const row = (symbol) => ({
  symbol, note: null, added_at: "2026-10-01", last: 100, closes: 200,
  closes_through: "2026-10-20", change_1d: 0.5, change_5d: 1.2, realised_vol: 31.4,
  expected_move_5d: 4.4, bx_daily: 12.3, bx_daily_delta: 1.1, bx_bucket: "mid",
  bx_weekly: 5.5, bx_weekly_why: null, bx_weekly_week: "2026-W43", bx_weekly_sessions: 3,
  realised_vol_why: null,
  bx_daily_absent: null, bx_daily_why: null, rv_rank: 40, rv_rank_low: 20, rv_rank_high: 60,
  rv_rank_windows: 130, rv_rank_band: "lower", rv_rank_absent: null, rv_rank_why: null,
  alert_above: null, alert_below: null,
  bx_recent: [8, 10, 9, 11, 12.3], bx_recent_why: null, earnings_date: null, earnings_source: null,
  earnings_timing: null, earnings_on: null, earnings_in_days: null,
  earnings_when: null, options: [], held: false,
});
const RULES = JSON.parse(readFileSync(new URL("./watch-rules.json", import.meta.url), "utf8"));
const PRICES = { job: "bars_daily", role: "prices", label: "daily prices",
  schedule: "Tuesday to Saturday at 12:30 Dublin time, after the statement sync" };
const UNQUOTED = { ok: true, quotes: {}, failed: [], earnings_asked: 0, asked_at: 0, ranks: {},
  unranked: [], ranks_failed: [], ranks_setup: null };

const watched = ["DELL"];
/* The quotes ask held until `quoted(reply)`, or answered at once with `quotes`. */
let quoted, quotes = null;
serve((method, path, body) => {
  if (path === "/api/state") return { ...PAYLOAD, watchlist: watched.map(row), watch_rules: RULES,
    scheduler: { ...PAYLOAD.scheduler, jobs: [...PAYLOAD.scheduler.jobs, PRICES] } };
  if (path === "/api/quotes") return quotes ?? new Promise((done) => { quoted = done; });
  if (path === "/api/watchlist") {
    watched.push(body.symbol);
    return { ok: true, changed: 1, action: "add", symbol: body.symbol };
  }
  return undefined;
});
await boot();
const asked = () => count("GET /api/quotes");

test("opening the Watchlist asks for its quotes at once, before the ticker's first tick", async () => {
  assert.equal(asked(), 0, "asked off its tab");
  await press('[data-tab="watchlist"]');
  await advance(0);
  assert.equal(asked(), 1);
});

test("the redraws and the Refresh pressed while the ask is out ask nothing more", async () => {
  for (let i = 0; i < 3; i++) await press("#edition");
  press("#wquote");
  await advance(4000);
  assert.equal(asked(), 1);
  quoted(UNQUOTED);
  await advance(0);
  assert.equal(asked(), 1);
});

test("an ask that failed is not asked again until its interval has passed", async () => {
  quotes = "unreachable";
  await press("#wquote");
  assert.equal($("#msg").className, "bad");
  await advance(4 * 60000);
  assert.equal(asked(), 2, "a failed ask was asked again before its interval");
  await advance(65000);
  assert.equal(asked(), 3, "the interval's ask");
});

test("a watch added says so with the symbol's markup, and the note goes only when its own fade ends", async () => {
  quotes = UNQUOTED;
  $("#wsearch").value = "AMD";
  await $("#waddf").fire("submit");
  await advance(0);
  assert.deepEqual([$("#msg").className, text("#msg"), text("#msg b")], ["ok", "Watching AMD.", "AMD"]);
  await $("#msg b").fire("animationend");
  assert.equal($("#msg").className, "ok", "a fade inside the note ended it");
  await $("#msg").fire("animationend");
  assert.equal($("#msg").className, "");
});

test("a watch added while the quotes ask is out is asked for at the first tick after that ask lands", async () => {
  quotes = null;
  press("#wquote");
  await advance(0);
  const before = asked();
  $("#wsearch").value = "NVDA";
  await $("#waddf").fire("submit");
  quoted(UNQUOTED);
  await advance(5000);
  assert.equal(asked(), before + 1, "the new watch waits a whole interval for its quote");
});

test("ranks waiting on tastytrade credentials lead to Settings at the field to paste into, and back there once it is open", async () => {
  const setup = "no tastytrade credentials are stored: add the client secret and the "
    + "refresh token in Settings";
  quotes = { ...UNQUOTED, ranks_setup: setup };
  quoted(quotes);
  await advance(0);
  const way = () => $("button[data-settings]");
  assert.deepEqual([text("button[data-settings]"), way().getAttribute("title")],
    ["IV rank: connect tastytrade", setup]);
  await press("button[data-settings]");
  assert.ok($("#ttsecret"), "Settings is not open");
  assert.equal(document.activeElement, $("#ttsecret"));
  $("#wquote").focus();
  await press("button[data-settings]");
  assert.equal(document.activeElement, $("#ttsecret"), "a press with Settings open does nothing");
  await press("#cog");
});
