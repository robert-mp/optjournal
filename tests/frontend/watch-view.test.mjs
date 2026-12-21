/* The Watchlist tab as the reader meets it, run by `node --test`.
 *
 * Each test renders `watchlist()` over a payload into a stand-in document that runs
 * the tab's actions, and presses what a reader would press. The shell's `draw`
 * renders again; `load`, `note` and `fetch` are recorded.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { beforeEach, test } from "node:test";

import { fieldIds, render } from "./dom.mjs";
import { meterKnob } from "../../src/optjournal/static/watch.js";
import { setClock } from "../../src/optjournal/static/format.js";
import { S, STALE } from "../../src/optjournal/static/state.js";
import { W, loadQuotes, watchView, watchlist } from "../../src/optjournal/static/watch-view.js";

const NOW = Date.parse("2026-10-21T18:00:00Z");
/* The server's clock as `State.clock` sends it, at 14:00 ET on the 21st. */
const CLOCK = { now: NOW / 1000, today: "2026-10-21", zone: "America/New_York",
  last_close: Date.parse("2026-10-20T20:00:00Z") / 1000 };

/* A watched row with every key the serializer sends, settled and unheld. */
function row(symbol, over = {}) {
  return {
    symbol, note: null, added_at: "2026-10-01", last: 100, closes: 200,
    closes_through: "2026-10-20", change_1d: 0.5, change_5d: 1.2, realised_vol: 31.4,
    expected_move_5d: 4.4, bx_daily: 12.3, bx_daily_delta: 1.1, bx_bucket: "mid",
    bx_weekly: 5.5, bx_weekly_why: null, bx_weekly_week: "2026-W43", bx_weekly_sessions: 3,
    realised_vol_why: null,
    bx_daily_absent: null, bx_daily_why: null, rv_rank: 40, rv_rank_low: 20, rv_rank_high: 60,
    rv_rank_windows: 130, rv_rank_band: "lower", rv_rank_absent: null, rv_rank_why: null,
    alert_above: null, alert_below: null,
    bx_recent: [8, 10, 9, 11, 12.3], bx_recent_why: null, earnings_date: null, earnings_source: null,
    earnings_timing: null, earnings_feed: null, earnings_on: null, earnings_in_days: null,
    earnings_when: null, options: [],
    held: false, ...over,
  };
}

/* The rules block as `watchlist.rules_data` sends it, which test_frontend holds
   this file to. */
const RULES = JSON.parse(readFileSync(new URL("./watch-rules.json", import.meta.url), "utf8"));
/* Whose an earnings date is, and which feed fetched it, in the words the server
   sends, which test_frontend holds to Python. */
const SENT = JSON.parse(readFileSync(new URL("./sent.json", import.meta.url), "utf8"));
const [TYPED, CONFIRMED, ESTIMATED] = SENT.earnings_sources;
const [NASDAQ, TASTYTRADE, HISTORY] = SENT.earnings_feeds;

/* The prices job's row as the jobs block sends it. */
const PRICES = { job: "bars_daily", role: "prices", label: "daily prices",
  schedule: "Tuesday to Saturday at 12:30 Dublin time, after the statement sync" };

let doc, draws, loads, notes, posts, reply, quoted;
/* What `/api/quotes` answers when nothing was quoted. */
const UNQUOTED = { ok: true, quotes: {}, failed: [], earnings_asked: 0, asked_at: 0, ranks: {},
  unranked: [], ranks_failed: [], ranks_setup: null };
const ctx = { draw: () => draw() };
function draw() { draws++; doc = render(watchlist(), { actions: [watchView.actions], ctx }); }
function show(rows, view = {}) {
  S.tab = "watchlist";
  Object.assign(W, { wsym: null, wsort: null, wsearch: "", wbx: null,
    wivr: null, wearn: null, wtier: "", quotes: null, quotesAt: null, ivr: null,
    wqat: NOW });
  for (const [k, v] of Object.entries(view)) (k in W ? W : S)[k] = v;
  Object.assign(S, { state: { watchlist: rows, watch_rules: RULES,
    scheduler: { scheduled: true, jobs: [PRICES] } } });
  draw();
  draws = 0;
  return doc;
}
const $$ = (sel) => doc.querySelectorAll(sel);
const one = (sel) => doc.querySelector(sel);
/* The text of the rows and the open symbol's panel, and the titles that say why a reading is missing. */
const titles = () => $$("[title]").map((e) => e.getAttribute("title")).join("|");
const drawn = () => $$("tr[data-wsel], .wsec").map((e) => e.textContent).join(" ");
const shown = () => $$("tr[data-wsel]").map((tr) => tr.dataset.wsel);

beforeEach(() => {
  draws = 0; loads = 0; notes = []; posts = []; reply = { ok: true }; quoted = UNQUOTED;
  ctx.load = async () => { loads++; draw(); };
  ctx.note = (text, kind) => notes.push([kind, text]);
  globalThis.confirm = () => true;
  globalThis.fetch = async (path, opts = {}) => {
    posts.push({ path, body: opts.body ? JSON.parse(opts.body) : null,
      box: one("#wsearch")?.value, filter: W.wsearch });
    return { ok: true, status: 200, json: async () => path.startsWith("/api/quotes") ? quoted : reply };
  };
  Date.now = () => NOW;
  setClock(CLOCK);
});

test("a missing reading is a dim dash saying what it waits for, and a zero is a reading", () => {
  show([row("A", { bx_daily: null, bx_daily_delta: null, bx_bucket: null, closes: 43,
    bx_daily_absent: "warming",
    bx_daily_why: "43 of 120 sessions stored: inside that window the reading is a warm-up figure",
    bx_recent: [null, null, null, null, null],
    bx_recent_why: "43 of 120 sessions stored: no settled reading to draw yet" }),
  row("B", { bx_daily: 0 })]);
  const [missing, zero] = $$("td.wdaily");
  assert.equal(missing.children[0].className, "dim");
  assert.match(missing.children[0].getAttribute("title"), /^43 of 120 sessions stored/);
  assert.equal(zero.children.length, 0);
  assert.equal(zero.textContent.trim(), "0.0");
  // The stylesheet mutes a cell holding a reading, which the zero is and the dash is not.
  assert.deepEqual([missing.classList.contains("reading"), zero.classList.contains("reading")],
    [false, true]);
});

test("a reading with no earlier window to compare draws no change in the drawer, and a measured zero draws flat", () => {
  /* The session a symbol first settles: a value, and a null delta. */
  const change = (delta) => {
    show([row("AMD", { bx_daily: 12.3, bx_daily_delta: delta })], { wsym: "AMD" });
    return [one(".wbig").textContent.replace(/\s+/g, " ").trim(),
      $$(".wdelta").map((d) => d.textContent)];
  };
  assert.deepEqual(change(null), ["+12.3 daily", []]);
  assert.deepEqual(change(0), ["+12.30.0→ daily", ["0.0→"]]);
});

test("a settled arm and a rank waiting to appear together say what the server says", () => {
  show([row("A", { bx_daily: null, closes: 130, bx_daily_absent: "waiting",
    bx_recent: [null, null, null, null, null], bx_daily_why: "130 sessions stored and the reading settled",
    bx_recent_why: "130 sessions stored and the reading settled",
    rv_rank: null, rv_rank_windows: 110, rv_rank_absent: "warming",
    rv_rank_why: "110 of 120 windows measured" })], { wsym: "A" });
  assert.match(one("td.wdaily").children[0].getAttribute("title"),
    /^130 sessions stored and the reading settled\. The daily prices job/);
  assert.match(one("td.whist").children[0].getAttribute("title"),
    /^130 sessions stored and the reading settled$/);
  assert.match(watchlist(), /No realised rank: 110 of 120 windows measured/);
});

test("an absent weekly arm and realised vol say what the server says", () => {
  show([row("A", { closes: 3, bx_weekly: null, bx_weekly_why: "1 of 120 ISO weeks stored",
    realised_vol: null, realised_vol_why: "3 sessions stored; the server's reason" })],
    { wsym: "A" });
  const html = watchlist();
  assert.match(html, /1 of 120 ISO weeks stored/);
  assert.match(html, /3 sessions stored; the server's reason/);
});

test("a histogram with no bar says the sentence the server sends", () => {
  show([row("A", { bx_daily: null, closes: 43, bx_daily_absent: "warming",
    bx_recent: [null, null, null, null, null], bx_daily_why: "43 of 120 sessions stored",
    bx_recent_why: "43 of 120 sessions stored: nothing to draw, as the server says" })]);
  assert.equal(one("td.whist").children[0].getAttribute("title"),
    "43 of 120 sessions stored: nothing to draw, as the server says");
});

test("a filter matching nothing names every control hiding the rows, and keeps the open row", () => {
  show([row("NVDA"), row("SPY")], {
    wsym: "NVDA", wsearch: "zz", wbx: "low", wivr: "upper", wearn: "out", wtier: "13",
  });
  const empty = one("td.empty");
  assert.equal(Number(empty.getAttribute("colspan")), $$("thead th").length);
  for (const said of ['Nothing matches: 2 watched symbols hidden by', 'the search box ("zz")',
    "the BXTRENDER filter (at or below −30)", "the IV rank filter (above 30)",
    "the EARNINGS filter (hide ≤ 28d)", "the SHARE PRICE filter ($, $$$)"]) {
    assert.ok(empty.textContent.includes(said), `${said} | ${empty.textContent}`);
  }
  /* A band's edge is in it (`trend.bucket`), so the chip and the sentence both say so. */
  assert.equal(one('[data-wbx="low"]').getAttribute("title"), "the daily short arm at or below −30");
  assert.equal(one('[data-wbx="high"]').getAttribute("title"), "the daily short arm at or above +30");
  assert.equal(W.wsym, "NVDA", "filtering must not forget the chosen row");
  assert.equal($$("tr.ldrawer").length, 0, "a hidden row's drawer is drawn");
  assert.ok(one("#wsearch").getAttribute("data-bound") != null,
    "an unbound box would get its old text back over a cleared search");
  one("[data-wclear]").fire("click");
  assert.deepEqual([W.wsearch, W.wbx, W.wivr, W.wearn, W.wtier], ["", null, null, null, ""]);
  assert.deepEqual(shown(), ["NVDA", "SPY"]);
  assert.equal($$("tr.ldrawer").length, 1, "clearing the filter brings the drawer back");
});

test("one watched symbol hidden by the search is worded as one", () => {
  show([row("NVDA")], { wsearch: "ZZZ" });
  assert.equal(one("td.empty").textContent.replace(/\s+/g, " ").trim(),
    'Nothing matches: 1 watched symbol hidden by the search box ("ZZZ") Clear filters');
});

test("a quote is aged until a session's close passes it, and dated as that close after", () => {
  /* At 14:00 ET on the 21st the last close the server names is the 20th's; at
     17:00 it is the 21st's. A quote from 07:30 that morning is no close at all,
     one from 13:00 read at 17:00 is the 21st's close, whatever its age, and one
     stamped at the close itself is that close. */
  const close20 = Date.parse("2026-10-20T20:00:00Z") / 1000;
  const close21 = Date.parse("2026-10-21T20:00:00Z") / 1000;
  const now = NOW / 1000;
  const note = (asked, at, last_close) => {
    setClock({ ...CLOCK, now: asked, last_close });
    show([row("NVDA")], { quotesAt: asked, quotes: { NVDA: { price: 1, at } } });
    return one(".wnote").textContent;
  };
  assert.deepEqual([note(now, now - 30, close20), note(now, now - 150, close20),
    note(now, now - 5 * 3600, close20), note(now, now - 6.5 * 3600, close20),
    note(now, now - 30 * 3600, close20), note(now + 3 * 3600, now - 3600, close21),
    note(now, close20, close20)],
  ["updated just now", "updated 3m ago", "updated 5h ago", "updated 7h ago", "20 Oct close",
    "21 Oct close", "20 Oct close"]);
});

test("a refused stop-watching hands its button back with the drawer still open", async () => {
  show([row("SPY")], { wsym: "SPY" });
  globalThis.fetch = async () => ({ ok: false, status: 503,
    json: async () => ({ ok: false, kind: "locked", message: "the journal is locked by another writer; try again in a moment." }) });
  const button = one("[data-wrm]");
  await button.fire("click");
  assert.equal(button.disabled, false);
  assert.equal(W.wsym, "SPY");
  assert.deepEqual(notes, [["bad", "the journal is locked by another writer; try again in a moment."]]);
});

test("a refused symbol is back in the box, live, with the caret at its end", async () => {
  show([row("SPY")], { wsearch: "BRK B" });
  one("#wsearch").value = "BRK B";
  reply = { ok: false, kind: "symbol", message: "not a symbol: BRK B" };
  await one("#waddf").fire("submit");
  assert.deepEqual(posts[0].body, { symbol: "BRK B", action: "add" });
  const box = one("#wsearch");
  assert.deepEqual([box.disabled, box.value, doc.activeElement === box, W.wsearch],
    [false, "BRK B", true, "BRK B"]);
  assert.equal(box.selectionStart, 5, "a correction would be typed at the start");
});

test("a watched symbol empties the box and its filter before the reload", async () => {
  show([row("SPY")], { wsearch: " spy " });
  one("#wsearch").value = " spy ";
  reply = { ok: true, action: "add", symbol: "SPY", changed: 1, fetch_error: null };
  await one("#waddf").fire("submit");
  assert.deepEqual(posts[0], { path: "/api/watchlist", body: { symbol: "spy", action: "add" },
    box: "", filter: "" });
  assert.equal(loads, 1);
  const box = one("#wsearch");
  assert.deepEqual([box.disabled, box.value, doc.activeElement === box], [false, "", true]);
});

test("a redraw while a watch is being added keeps the box held, and a second press sends nothing", async () => {
  show([row("SPY")]);
  let release;
  const gate = new Promise((done) => { release = done; }), answered = globalThis.fetch;
  globalThis.fetch = async (...asked) => { await gate; return answered(...asked); };
  one("#wsearch").value = "AMD";
  const adding = one("#waddf").fire("submit");
  draw();
  const held = one("#wsearch").disabled;
  await one("#waddf").fire("submit");
  reply = { ok: false, kind: "symbol", message: "not a symbol: AMD" };
  release();
  await adding;
  assert.deepEqual([held, posts.length, one("#wsearch").disabled, one("#wsearch").value],
    [true, 1, false, "AMD"]);
});

test("the countdown is the row's own words, in the cell and with a preposition in the drawer", () => {
  show([row("A", { earnings_date: "2026-11-04", earnings_in_days: 14, earnings_when: "14d",
    earnings_source: ESTIMATED }), row("D", { earnings_date: "2026-10-20",
    earnings_in_days: -1, earnings_when: "past", earnings_source: TYPED })], { wsym: "A" });
  const cells = $$("tr[data-wsel]").map((tr) => tr.children[4].textContent.trim());
  assert.deepEqual(cells, ["~14d", "past"]);
  assert.match(watchlist(), /<span class="dim">in 14d<\/span>/);
});

test("the countdown is printed as text in the cell, as the drawer prints it", () => {
  show([row("A", { earnings_date: "2026-11-04", earnings_in_days: 14, earnings_when: "<i>14d</i>",
    earnings_source: TYPED })]);
  const cell = $$("tr[data-wsel]")[0].children[4];
  assert.deepEqual([cell.textContent.trim(), cell.querySelector("i")], ["<i>14d</i>", null]);
});

test("an earnings date says whose it is, and marks an estimate, in the server's words", () => {
  const said = Object.fromEntries([TYPED, CONFIRMED, ESTIMATED]
    .map((source) => [source, `${source} words`]));
  const dated = (symbol, source, over = {}) => row(symbol, { earnings_date: "2026-11-04",
    earnings_in_days: 14, earnings_when: "14d", earnings_source: source, ...over });
  show([dated("A", ESTIMATED), dated("B", CONFIRMED, { earnings_timing: "after close" }),
    dated("C", TYPED)]);
  S.state.watch_rules = { ...RULES, earnings_mark: "≈", earnings_said: said };
  draw();
  const cells = $$("tr[data-wsel]").map((tr) => tr.children[4].children[0]);
  assert.deepEqual(cells.map((c) => [c.textContent, c.getAttribute("title")]), [
    ["≈14d", `4 Nov, ${said[ESTIMATED]}`], ["14d", `4 Nov after close, ${said[CONFIRMED]}`],
    ["14d", `4 Nov, ${said[TYPED]}`]]);
  const drawer = (symbol) => {
    W.wsym = symbol;
    draw();
    const earnings = $$(".wkv").find((kv) => kv.querySelector(".wkl").textContent === "earnings");
    return [earnings.querySelector(".wkf").textContent.replace(/\s+/g, " "),
      ...$$(".wkf").filter((f) => f.textContent.endsWith(" words")).map((f) => f.textContent)];
  };
  assert.deepEqual(drawer("A"), ["≈4 Nov in 14d", said[ESTIMATED]]);
  assert.deepEqual(drawer("B"), ["4 Nov after close in 14d", said[CONFIRMED]],
    "the timing says when on its day the company reports, not whose the date is");
  assert.deepEqual(drawer("C"), ["4 Nov in 14d"], "a typed date's drawer holds no line of words saying whose it is");
});

test("each BX toggle wears the arm it filters for, whichever order the bar draws them in", () => {
  show([row("A")]);
  for (const arm of ["low", "high"]) {
    const cls = one(`[data-wbx=${arm}]`).getAttribute("class").split(/\s+/);
    assert.deepEqual(cls, ["wtog", `w${arm}`]);
  }
});

test("the BX group's label states the band as its caption does", () => {
  show([row("A")]);
  const label = $$(".flabel").find((el) => el.textContent.startsWith("bxtrender "));
  const band = label.textContent.slice("bxtrender ".length);
  assert.ok(label.getAttribute("title").startsWith(`The daily short arm, band at ${band}, `),
    `${band} | ${label.getAttribute("title")}`);
});

test("the earnings filter hides only the symbols reporting within 28 days", () => {
  const rows = [
    row("A", { earnings_date: "2026-11-04", earnings_in_days: 14, earnings_when: "14d",
      earnings_source: TYPED }),
    row("B", { earnings_date: "2027-01-09", earnings_in_days: 80, earnings_when: "80d",
      earnings_source: TYPED }),
    row("C"),
    row("D", { earnings_date: "2026-10-20", earnings_in_days: -1, earnings_when: "past",
      earnings_source: TYPED }),
  ];
  show(rows, { wearn: "out" });
  assert.deepEqual(shown(), ["B", "C", "D"], "an unknown date is not a known-clear one");
  show(rows, { wearn: "in" });
  assert.deepEqual(shown(), ["A"]);
  assert.match(one("[data-wearn=out]").parentElement.parentElement.children[0]
    .getAttribute("title"), /Hiding keeps a row with no date/);
  show([row("C")]);
  for (const chip of $$("[data-wearn]")) {
    assert.equal(chip.disabled, true, "a chip that cannot change the list is offered");
    assert.match(chip.getAttribute("title"), /no watched symbol carries an earnings date yet/);
  }
});

/* As `/api/quotes` sends them: tastytrade's rank, the level it places and when
   tastytrade last updated it, three hours before the page's clock. */
const RANKED = {
  ranks: { NVDA: { rank: 42.5, iv_index: 38.2, band: "upper", as_of: NOW / 1000 - 3 * 3600 } },
  unranked: ["ZZZ"], ranks_failed: ["SPY"], setup: null,
};

test("an IV rank chip is offered only once some symbol has a rank to filter on", () => {
  const none = { ranks: {}, unranked: [], ranks_failed: ["NVDA", "SPY"], setup: null };
  for (const ivr of [null, none]) {
    show([row("NVDA"), row("SPY")], { ivr });
    for (const chip of $$("[data-wivr]")) {
      assert.equal(chip.disabled, true, "a chip that hides every row is offered");
      assert.equal(chip.getAttribute("title"),
        "no watched symbol has an IV rank yet, so this would hide every row");
    }
  }
  show([row("NVDA"), row("SPY")], { ivr: RANKED });
  assert.deepEqual($$("[data-wivr]").map((chip) => chip.disabled), [false, false]);
  one("[data-wivr=upper]").fire("click");
  assert.deepEqual(shown(), ["NVDA"]);
});

test("an IV rank chip and the sentence naming what it hides word its band alike", () => {
  /* The cut's edge is in the lower band (`iv.band`). */
  for (const [band, other, words] of [["upper", "lower", "above 30"],
    ["lower", "upper", "at or below 30"]]) {
    const ivr = { ...RANKED, ranks: { NVDA: { ...RANKED.ranks.NVDA, band: other } } };
    show([row("NVDA")], { ivr, wivr: band });
    const empty = one("td.empty").textContent;
    assert.ok(empty.includes(`the IV rank filter (${words})`), empty);
    const hint = one(`[data-wivr=${band}]`).getAttribute("title");
    assert.ok(hint.startsWith(`IV rank ${words}`), hint);
  }
});

test("every implied vol on the tab says whose it is, with its level and its age", () => {
  show([row("NVDA")], { wsym: "NVDA", ivr: RANKED, quotes: {}, quotesAt: NOW / 1000 });
  const html = watchlist();
  const source = RULES.ivr_source;
  assert.match(source, /^tastytrade's own IV rank/);
  assert.equal(html.split(source).length - 1, 3, "the header, the tile and the filter caption");
  const tile = $$(".wkl").find((el) => el.textContent === "ivr · iv rank, 1y");
  /* The level and the age travel with the rank. tastytrade sends no year's low or
     high, so the tile does not claim one. */
  assert.equal(tile.getAttribute("title"), "implied vol is 38.2%. " + source
    + ", updated 3h ago");
  show([row("NVDA")], { wsym: "NVDA", quotes: {}, quotesAt: NOW / 1000,
    ivr: { ...RANKED, ranks: { NVDA: { rank: 42.5, iv_index: null, band: "upper", as_of: null } } } });
  assert.equal($$(".wkl").find((el) => el.textContent === "ivr · iv rank, 1y")
    .getAttribute("title"), source, "a rank sent with no level and no stamp claims neither");
  const realised = $$(".wkl").find((el) => el.textContent === "realised vol");
  assert.match(realised.getAttribute("title"), /40\.0 of 100 against its own year, 20\.0% to 60\.0% over 130 windows/);
});

test("an IV rank says its stamp as a quote with that stamp says it: aged, or dated as the close it is", () => {
  /* At 14:00 ET on the 21st the last close is the 20th's. Out of hours tastytrade
     keeps serving the last session's reading, stamped no later than that close. */
  const now = NOW / 1000;
  for (const at of [now - 3 * 3600, CLOCK.last_close, CLOCK.last_close - 3600]) {
    show([row("NVDA")], { wsym: "NVDA", quotesAt: now, quotes: { NVDA: { price: 1, at } },
      ivr: { ...RANKED, ranks: { NVDA: { ...RANKED.ranks.NVDA, as_of: at } } } });
    const tile = $$(".wkl").find((el) => el.textContent === "ivr · iv rank, 1y").getAttribute("title");
    assert.equal(tile.slice(tile.lastIndexOf(", ") + 2), one(".wnote").textContent);
  }
});

test("the ring's dash says which absence it is, and the tile passes no verdict", () => {
  const why = (sym, ivr) => {
    show([row(sym)], { wsym: sym, ivr });
    return $$(".wkf .dim")[0].getAttribute("title");
  };
  assert.equal(why("NVDA", null), "no IV rank yet: it arrives with the quotes, which this "
    + "tab asks for as it opens and every 5 minutes. It costs a request to tastytrade, "
    + "so only an open Watchlist asks");
  assert.equal(why("ZZZ", RANKED), "tastytrade has no IV rank for ZZZ. Nothing to fix");
  /* No working credentials: the server's own sentence, which names Settings, and
     no "try again", which would change nothing. tastytrade's none still says so. */
  const unset = { ranks: {}, unranked: ["ZZZ"], ranks_failed: [],
    setup: "no tastytrade credentials are stored: add them in Settings" };
  assert.equal(why("NVDA", unset), unset.setup);
  assert.equal(why("ZZZ", unset), "tastytrade has no IV rank for ZZZ. Nothing to fix");
  assert.equal(why("SPY", RANKED), "the IV rank request for SPY failed. Press Refresh "
    + "prices to try again");
  show([row("NVDA")], { wsym: "NVDA", ivr: RANKED });
  assert.doesNotMatch(watchlist(), /[Ee]levated|favou?red/);
});

test("a watchlist whose ranks wait on credentials says so in its header, with the way to Settings", () => {
  const setup = "no tastytrade credentials are stored: add the client secret and the "
    + "refresh token in Settings";
  show([row("NVDA")], { ivr: { ranks: {}, unranked: [], ranks_failed: [], setup } });
  const way = one("button[data-settings]");
  assert.deepEqual([way.textContent, way.getAttribute("title")],
    ["IV rank: connect tastytrade", setup]);
  /* None once the credentials work, and none before anything was asked. */
  for (const ivr of [null, RANKED]) {
    show([row("NVDA")], { ivr });
    assert.equal(one("button[data-settings]"), null);
  }
});

test("an earnings date tastytrade listed says so, in the server's words, and Nasdaq's still names Zacks", () => {
  const dated = (symbol, source, feed, over = {}) => row(symbol, { earnings_date: "2026-11-04",
    earnings_in_days: 14, earnings_when: "14d", earnings_source: source, earnings_feed: feed,
    ...over });
  show([dated("A", CONFIRMED, TASTYTRADE, { earnings_timing: "after close" }),
    dated("B", ESTIMATED, TASTYTRADE), dated("C", CONFIRMED, NASDAQ),
    dated("D", ESTIMATED, NASDAQ), dated("E", ESTIMATED, HISTORY)]);
  const cells = $$("tr[data-wsel]").map((tr) => tr.children[4].children[0]);
  assert.deepEqual(cells.map((c) => [c.textContent, c.getAttribute("title")]), [
    ["14d", `4 Nov after close, ${RULES.earnings_listed.confirmed}`],
    ["~14d", `4 Nov, ${RULES.earnings_listed.estimated}`],
    ["14d", `4 Nov, ${RULES.earnings_said.confirmed}`],
    ["~14d", `4 Nov, ${RULES.earnings_said.estimated}`],
    ["~14d", `4 Nov, ${RULES.earnings_guessed}`]]);
  assert.match(RULES.earnings_listed.estimated, /tastytrade.*may be an estimate/);
  assert.doesNotMatch(RULES.earnings_listed.confirmed + RULES.earnings_listed.estimated, /Zacks/);
});

test("exactly one row is open, and its drawer is the row under it", () => {
  show([row("NVDA"), row("SPY"), row("ZZZ")], { wsym: "SPY" });
  const rows = $$("tbody tr").filter((tr) => tr.className !== "ldrawer");
  assert.deepEqual(rows.map((tr) => [tr.dataset.wsel, tr.className, tr.getAttribute("aria-expanded")]),
    [["NVDA", "lrow", "false"], ["SPY", "lrow open", "true"], ["ZZZ", "lrow", "false"]]);
  const body = one("tbody").children;
  assert.equal(body[body.indexOf(one("tr.lrow.open")) + 1].className, "ldrawer");
  assert.deepEqual(fieldIds(doc).filter((id) => !watchView.preserve().includes(id)), [],
    "a field the tab draws is lost on the next redraw");
});

test("an absent figure sorts last in both directions, ties by symbol", () => {
  const rows = [["D", 12], ["C", null], ["F", 5], ["A", 5], ["E", null], ["B", -3]]
    .map(([s, v]) => row(s, { bx_daily: v }));
  show(rows, { wsort: "bxtrender:asc" });
  assert.equal(shown().join(""), "BAFDCE");
  show(rows, { wsort: "bxtrender:desc" });
  assert.equal(shown().join(""), "DAFBCE");
});

test("the footer contrasts the two volatilities and says why each row has no realised vol yet", () => {
  const thin = (symbol, closes) => row(symbol, { closes, realised_vol: null,
    realised_vol_why: `${closes} sessions stored; six closes is the fewest a standard deviation `
      + "is worth reporting over" });
  show([row("NVDA"), thin("C", 3), thin("E", 0)], { ivr: RANKED });
  const html = watchlist();
  assert.ok(html.includes("realised vol is what the stock DID; IVR is what the market "
    + "CHARGES"), "the header no longer says why the tab carries both");
  assert.equal(one(".srcnote").textContent.trim(),
    "no realised vol yet for C (3 sessions stored; six closes is the fewest a standard "
    + "deviation is worth reporting over), E (0 sessions stored; six closes is the fewest a "
    + "standard deviation is worth reporting over): the daily prices job (Tuesday to Saturday "
    + "at 12:30 Dublin time, after the statement sync) fills the closes in by itself");
});

test("the earnings prose says the date is the one you recorded, else Nasdaq's, as the filter counts it", () => {
  show([row("A", { earnings_date: "2026-11-04", earnings_in_days: 14, earnings_when: "14d",
    earnings_source: CONFIRMED }), row("B")], { wearn: "in" });
  assert.deepEqual(shown(), ["A"], "a fetched date is one the filter counts");
  const column = one("[data-wsort=earn]").getAttribute("title");
  const filter = one("[data-wearn=out]").parentElement.parentElement.children[0].getAttribute("title");
  assert.ok(column.includes(RULES.earnings_whose), column);
  assert.ok(filter.includes(RULES.earnings_whose), filter);
});

test("a reading wears one hue in its cell, on the meter's knob and on its newest bar, none where it prints as zero", () => {
  for (const [value, hue] of [[12.3, ["pos"]], [-5, ["neg"]], [0, []], [0.03, []], [-0.03, []]]) {
    show([row("NVDA", { bx_daily: value, bx_recent: [8, 10, 9, 11, value] })], { wsym: "NVDA" });
    const worn = (el) => el.className.split(/\s+/).filter((c) => c === "pos" || c === "neg");
    assert.deepEqual([worn(one("td.wdaily")), worn(one("circle.wmknob")), worn($$("path.whb").at(-1))],
      [hue, hue, hue], `${value} prints ${one("td.wdaily").textContent.trim()}`);
  }
});

test("the meter is drawn on the indicator's own scale, coloured by class alone", () => {
  for (const [value, sign] of [[12.3, "pos"], [-41.6, "neg"], [80, "pos"]]) {
    show([row("NVDA", { bx_daily: value })], { wsym: "NVDA" });
    const meter = one("svg.wmeter");
    assert.deepEqual(meter.querySelectorAll("text.wmend").map((t) => t.textContent), ["−50", "+50"]);
    const knob = meter.querySelector("circle.wmknob");
    assert.equal(knob.getAttribute("cx"), meterKnob(value, { x: 6, w: 156, lo: -50, hi: 50 }).toFixed(2));
    assert.ok(knob.classList.contains(sign), knob.className);
    const stops = meter.querySelectorAll("stop");
    assert.deepEqual(stops.map((s) => s.className), ["lo", "mid", "hi"]);
    assert.ok(stops.every((s) => s.getAttribute("stop-color") == null),
      "a colour attribute survives every theme swap unchanged");
  }
  assert.equal(one("circle.wmknob").getAttribute("cx"), "162.00", "past the bound is pinned at the end");
});

test("the row and the drawer read one price, the quote's when there is one", () => {
  const nvda = row("NVDA", { last: 100, change_1d: -0.16 });
  show([nvda], { wsym: "NVDA" });
  assert.equal(one("tr.lrow.open td.n").textContent, "100.00*");
  assert.equal(one("tr.lrow.open .wstale").getAttribute("title"),
    "stored close from 20 Oct; press Refresh prices for a quote");
  const oneDay = () => $$(".wkv").find((kv) => kv.children[0].textContent === "1d");
  assert.deepEqual([oneDay().children[1].textContent, oneDay().children[0].getAttribute("title")],
    ["−0.16%", "from the stored closes"]);
  show([nvda], { wsym: "NVDA", quotes: { NVDA: { price: 110, at: NOW / 1000, previous_close: 105 } },
    quotesAt: NOW / 1000 });
  assert.equal(one("tr.lrow.open td.n").textContent, "110.00");
  assert.deepEqual([oneDay().children[1].textContent, oneDay().children[0].getAttribute("title")],
    ["+4.76%", "from the quote's own previous close"]);
  assert.ok(!one(".wdpane").textContent.includes("110.00"), "the drawer repeats the price");
});

test("the share-price filter and the bell read the price the row shows", () => {
  const cheap = row("X", { last: 90, alert_above: 110 });
  const quoted = { quotes: { X: { price: 120, at: NOW / 1000, previous_close: 119 } } };
  show([cheap], { wtier: "2", ...quoted });
  assert.deepEqual(shown(), ["X"]);
  assert.ok(one(".wbell").classList.contains("hit"));
  show([cheap], { wtier: "1", ...quoted });
  assert.deepEqual(shown(), []);
  show([cheap], { wtier: "1" });
  assert.deepEqual(shown(), ["X"]);
  assert.ok(one(".wbell").classList.contains("set"));
});

test("the search box keeps its id and no subject, and typing narrows the list", () => {
  show([row("NVDA"), row("SPY")], { wsearch: "nv" });
  const box = one("#wsearch");
  assert.equal(box.getAttribute("data-subject"), null,
    "a subject would drop the query whenever another row was opened");
  assert.equal(box.value, "nv");
  assert.equal(box.getAttribute("placeholder"), "Symbol… (company names arrive with the quotes)");
  box.value = "sp";
  box.fire("input");
  assert.deepEqual([W.wsearch, draws, shown()], ["sp", 1, ["SPY"]]);
  show([row("NVDA")], { quotes: { NVDA: { price: 1, at: 1, name: "NVIDIA Corp" } } });
  assert.equal(one("#wsearch").getAttribute("placeholder"), "Symbol or company…");
});

test("a row opens and closes its own drawer, and its symbol is a real button", () => {
  show([row("SPY")], { quotes: { SPY: { price: 1, at: 1, name: "SPDR S&P 500" } } });
  const tr = one("tr[data-wsel=SPY]");
  const button = tr.querySelector("button.wselb");
  assert.ok(button, "the symbol cell is no longer a button");
  assert.equal(button.getAttribute("data-wsel"), null, "a second hook would toggle twice");
  assert.equal(button.getAttribute("title"), "SPDR S&P 500");
  tr.fire("click");
  assert.deepEqual([W.wsym, draws, loads], ["SPY", 1, 0], "opening a row is a redraw, not a reload");
  one("tr[data-wsel=SPY]").fire("click");
  assert.equal(W.wsym, null);
  show([row("SPY")]);
  assert.equal(one("button.wselb").getAttribute("title"), "SPY");
});

test("the held marker is drawn and its meaning is the button's title", () => {
  const options = [{ symbol: "NVDA 1", quantity: -1, put_call: "P", strike: 520, expiry: "2026-11-20" },
    { symbol: "NVDA 2", quantity: -1, put_call: "C", strike: 600, expiry: "2026-11-20" }];
  show([row("NVDA", { held: true, options }), row("SPY")]);
  const [held, unheld] = $$("button.wselb");
  const mark = held.querySelector(".whold");
  assert.deepEqual([mark.getAttribute("aria-hidden"), mark.textContent], ["true", "◉"]);
  assert.equal(held.getAttribute("title"), "NVDA; you hold 2 option positions on it");
  assert.equal(unheld.querySelector(".whold"), null);
});

test("a held option's right is printed as the statement's text, never as markup", () => {
  /* `statement._code` upper-cases whatever the file held in putCall. */
  const right = "<IMG SRC=X ONERROR=ALERT(1)>";
  show([row("NVDA", { held: true, options: [{ symbol: "NVDA 1", quantity: -1, put_call: right,
    strike: 520, expiry: "2026-11-20" }] })], { wsym: "NVDA" });
  const [position] = $$(".wpos");
  assert.deepEqual([position.querySelectorAll("img").length, position.textContent.includes(right)],
    [0, true]);
});

test("the table opens in the rules' sort, which a symbol click reverses", () => {
  show([row("SPY"), row("NVDA")], { wsort: null });
  assert.deepEqual(shown(), ["NVDA", "SPY"], "the rules' sort, not the payload's order");
  assert.equal(one("[data-wsort=symbol]").parentElement.getAttribute("aria-sort"), "ascending");
  one("[data-wsort=symbol]").fire("click");
  assert.equal(W.wsort, "symbol:desc");
  assert.deepEqual(shown(), ["SPY", "NVDA"]);
});

test("a column sorts on its first click and reverses on its second", () => {
  show([row("NVDA"), row("SPY")]);
  const header = (key) => one(`[data-wsort=${key}]`);
  const th = (key) => header(key).parentElement;
  assert.deepEqual([th("close").getAttribute("aria-sort"), header("close").querySelector(".sortg").textContent],
    ["none", "⇅"]);
  header("close").fire("click");
  assert.equal(W.wsort, "close:desc", "a derived column opens with its interesting end on top");
  assert.deepEqual([th("close").getAttribute("aria-sort"), header("close").querySelector(".sortg").textContent],
    ["descending", "↓"]);
  header("close").fire("click");
  assert.equal(W.wsort, "close:asc");
  assert.equal(th("close").getAttribute("aria-sort"), "ascending");
  header("symbol").fire("click");
  assert.equal(W.wsort, "symbol:asc");
});

test("a typed earnings date is saved as typed, so an emptied box clears it", async () => {
  show([row("NVDA", { earnings_on: "2026-11-19" })], { wsym: "NVDA" });
  const field = one("#wearn");
  assert.equal(field.getAttribute("data-subject"), "NVDA");
  field.value = "";
  await one("form[data-wsave]").fire("submit");
  assert.deepEqual(posts[0].body, { symbol: "NVDA", action: "add", earnings_on: "" });
  one("#walup").value = "250";
  one("#waldn").value = "";
  await one("form[data-walerts]").fire("submit");
  assert.deepEqual(posts[1].body,
    { symbol: "NVDA", action: "add", alert_above: "250", alert_below: "" });
});

test("a watch's fields saved again while one of its saves is out send nothing, each Save drawn busy", async () => {
  show([row("NVDA")], { wsym: "NVDA" });
  let release;
  const gate = new Promise((done) => { release = done; });
  globalThis.fetch = async (path, opts = {}) => {
    posts.push({ path, body: JSON.parse(opts.body) });
    await gate;
    return { ok: true, status: 200,
      json: async () => ({ ok: true, action: "add", symbol: "NVDA", changed: 1, fetch_error: null }) };
  };
  const saving = one("form[data-wsave]").fire("submit");
  draw();
  const saves = $$("form[data-wsave] button, form[data-walerts] button");
  assert.deepEqual(saves.map((b) => [b.disabled, b.classList.contains("busy")]), [[true, true], [true, true]]);
  await one("form[data-walerts]").fire("submit");
  await one("form[data-wsave]").fire("submit");
  release();
  await saving;
  assert.equal(posts.length, 1);
  assert.ok($$("form[data-wsave] button, form[data-walerts] button").every((b) => !b.disabled),
    "both are handed back");
});

test("quotes are due as often as the IV rank's dash says they arrive, and the tab's poll is what asks", async () => {
  show([row("NVDA")], { wsym: "NVDA", ivr: null });
  const every = Number($$(".wkf .dim")[0].getAttribute("title").match(/every (\d+) minutes/)[1]);
  const [poll] = watchView.polls;
  W.wqat = NOW - every * 60000;
  assert.ok(poll.due());
  W.wqat = NOW - every * 60000 + 1000;
  assert.ok(!poll.due());
  W.wqat = 0;
  await poll.run(ctx);
  assert.deepEqual(posts.map((p) => p.path), ["/api/quotes"]);
});

test("a redraw while quotes are out draws Refresh busy, and a press then asks nothing", async () => {
  show([row("NVDA")]);
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  globalThis.fetch = async (path) => {
    posts.push({ path });
    await gate;
    return { ok: true, status: 200, json: async () => UNQUOTED };
  };
  const refresh = () => [one("#wquote").disabled, one("#wquote").classList.contains("busy")];
  const asking = one("#wquote").fire("click");
  draw();
  assert.deepEqual(refresh(), [true, true]);
  await one("#wquote").fire("click");
  release();
  await asking;
  assert.deepEqual([posts.map((p) => p.path), refresh()], [["/api/quotes"], [false, false]]);
});

test("credentials saved in Settings make the quotes due at once, until they are asked", async () => {
  show([row("NVDA")], { wqat: NOW });
  const [poll] = watchView.polls;
  assert.equal(poll.due(), false, "asked a moment ago");
  STALE.add("quotes");
  assert.equal(poll.due(), true);
  quoted = { ...UNQUOTED, asked_at: NOW / 1000 };
  await poll.run(ctx);
  assert.deepEqual([STALE.has("quotes"), poll.due()], [false, false]);
});

test("a quote reply sets the prices and the ranks, and says what failed", async () => {
  show([row("NVDA"), row("SPY")], { wqat: 0 });
  quoted = { ok: true, quotes: { NVDA: { price: 1, at: 1 } }, earnings_asked: 0, failed: ["SPY"],
    asked_at: NOW / 1000, ranks: {}, unranked: [], ranks_failed: [], ranks_setup: null };
  await loadQuotes(true, ctx);
  assert.deepEqual([W.quotesAt, W.ivr, W.wqat],
    [NOW / 1000, { ranks: {}, unranked: [], ranks_failed: [], setup: null }, NOW]);
  assert.deepEqual(notes, [["warn", "No quote for SPY"]]);
});

test("a refused quote ask keeps the quotes and ranks in hand and says the server's sentence", async () => {
  const quotes = { NVDA: { price: 201.5, at: NOW / 1000 - 60 } };
  const ivr = { ranks: { NVDA: { rank: 42 } }, unranked: [], ranks_failed: [], setup: null };
  show([row("NVDA")], { wqat: 0, quotes, quotesAt: NOW / 1000 - 60, ivr });
  globalThis.fetch = async () => ({ ok: false, status: 503,
    json: async () => ({ ok: false, kind: "locked", message: "the journal is locked by another writer; try again in a moment." }) });
  await loadQuotes(true, ctx);
  assert.deepEqual([W.quotes, W.quotesAt, W.ivr], [quotes, NOW / 1000 - 60, ivr]);
  assert.deepEqual(notes, [["bad", "the journal is locked by another writer; try again in a moment."]]);
});

test("the histogram and its column say how many readings the rules say a row carries", () => {
  show([row("A")]);
  assert.match(one("td.whist svg").getAttribute("aria-label"),
    new RegExp(`^last ${RULES.bx_history_said} daily readings: 8\\.0, 10\\.0`));
  assert.match(watchlist(), new RegExp(`over the last ${RULES.bx_history_said} sessions, newest`));
});

test("a save says what the server answered: one that changed nothing says so", async () => {
  show([row("NVDA")], { wsym: "NVDA" });
  reply = { ok: true, action: "add", symbol: "NVDA", changed: 1, fetch_error: null };
  await one("form[data-wsave]").fire("submit");
  reply = { ...reply, changed: 0 };
  await one("form[data-walerts]").fire("submit");
  one("#wsearch").value = "NVDA";
  await one("#waddf").fire("submit");
  assert.deepEqual(notes, [["ok", "Saved <b>NVDA</b>."],
    ["warn", "Nothing changed for NVDA."], ["warn", "NVDA is already on the watchlist."]]);
});

test("with quotes in hand, only a new watch asks for them again: a save or a removal does not", async () => {
  show([row("NVDA")], { wsym: "NVDA", quotes: {}, quotesAt: NOW / 1000 - 60, wqat: NOW - 60000 });
  quoted = { ...UNQUOTED, asked_at: NOW / 1000 };
  const asked = () => posts.map((p) => p.path);
  reply = { ok: true, action: "add", symbol: "NVDA", changed: 1, fetch_error: null };
  await one("form[data-wsave]").fire("submit");
  await one("form[data-walerts]").fire("submit");
  reply = { ok: true, action: "remove", symbol: "NVDA", changed: 1 };
  await one("[data-wrm]").fire("click");
  assert.deepEqual(asked(), ["/api/watchlist", "/api/watchlist", "/api/watchlist"]);
  one("#wsearch").value = "AMD";
  reply = { ok: true, action: "add", symbol: "AMD", changed: 1, fetch_error: null };
  await one("#waddf").fire("submit");
  assert.deepEqual(asked().slice(3), ["/api/watchlist", "/api/quotes"]);
});

test("a removed symbol that is watched again draws no quote while its ask is out", async () => {
  const wq = { price: 201.5, at: NOW / 1000 - 60, name: "NVIDIA Corp" };
  const reply0 = { quotes: { NVDA: wq },
    ranks: { NVDA: { rank: 61.5, iv_index: 40, as_of: NOW / 1000 - 3600 } },
    unranked: ["NVDA"], ranks_failed: ["NVDA"], setup: null };
  show([row("NVDA")], { wsym: "NVDA", quotes: reply0.quotes, quotesAt: NOW / 1000 - 60,
    ivr: reply0, wqat: NOW - 60000 });
  assert.ok(drawn().includes("61.5"), "the rank is drawn before the removal");
  /* What each reload draws: the drop must land before it, or the old rank flashes. */
  const reloaded = [];
  ctx.load = async () => { loads++; draw(); reloaded.push(drawn()); };
  reply = { ok: true, action: "remove", symbol: "NVDA", changed: 1 };
  await one("[data-wrm]").fire("click");
  assert.deepEqual([Object.keys(reply0.quotes), Object.keys(reply0.ranks), reply0.unranked,
    reply0.ranks_failed], [["NVDA"], ["NVDA"], ["NVDA"], ["NVDA"]],
  "the server's reply is not written to");
  let release, asked = false;
  const held = new Promise((r) => { release = r; });
  const inner = globalThis.fetch;
  globalThis.fetch = (path, opts) => {
    if (!path.startsWith("/api/quotes")) return inner(path, opts);
    asked = true;
    return held.then(() => inner(path, opts));
  };
  one("#wsearch").value = "NVDA";
  reply = { ok: true, action: "add", symbol: "NVDA", changed: 1, fetch_error: null };
  const adding = one("#waddf").fire("submit");
  for (let i = 0; i < 20 && !asked; i++) await new Promise((r) => setImmediate(r));
  assert.ok(asked, "the add asked for no quotes");
  const tr = one('tr[data-wsel="NVDA"]');
  const text = tr.textContent, stale = !!tr.querySelector(".wstale");
  W.wsym = "NVDA";
  draw();
  const why = titles();
  assert.match(why, /no IV rank for NVDA/);
  release();
  await adding;
  assert.ok(!text.includes("201.50") && !text.includes("NVIDIA")
    && !text.includes("61.5") && stale, text);
  assert.ok(!/request for NVDA failed|tastytrade has no IV rank/.test(why), why);
  assert.equal(reloaded.length, 2);
  assert.ok(reloaded.every((t) => !t.includes("61.5")), "a reload drew the removed symbol's old rank");
});

/* Four watched symbols' quotes and ranks, NVDA ranked beside SPY, QQQ with no rank
   at tastytrade and AMD's rank request failed. */
const PRICE = { NVDA: 201.5, SPY: 580.1, QQQ: 495.2, AMD: 160.3 };
const FOUR = Object.keys(PRICE);
const quotesOf = (symbols) => Object.fromEntries(symbols.map((s) => [s, { price: PRICE[s], at: NOW / 1000 - 60 }]));
const ranksOf = (symbols) => ({ ranks: Object.fromEntries(symbols.filter((s) => s === "NVDA" || s === "SPY")
  .map((s) => [s, { rank: 50, iv_index: 30, as_of: NOW / 1000 - 3600 }])),
unranked: symbols.filter((s) => s === "QQQ"), ranks_failed: symbols.filter((s) => s === "AMD"),
setup: null });

test("a removal forgets the removed symbol's quote and rank and leaves every other symbol's", async () => {
  show(FOUR.map((s) => row(s)), { wsym: "NVDA", quotes: quotesOf(FOUR), quotesAt: NOW / 1000 - 60,
    ivr: ranksOf(FOUR), wqat: NOW - 60000 });
  reply = { ok: true, action: "remove", symbol: "NVDA", changed: 1 };
  await one('[data-wrm="NVDA"]').fire("click");
  const kept = FOUR.slice(1);
  assert.deepEqual([W.quotes, W.ivr], [quotesOf(kept), ranksOf(kept)]);
});

test("a quote reply asked for before a removal lands without the removed symbol, and one asked after it is watched again brings it back", async () => {
  show(FOUR.map((s) => row(s)), { wsym: "NVDA", quotes: quotesOf(FOUR), quotesAt: NOW / 1000 - 60,
    ivr: ranksOf(FOUR), wqat: 0 });
  let release;
  const held = new Promise((r) => { release = r; });
  const inner = globalThis.fetch;
  globalThis.fetch = (path, opts) => path.startsWith("/api/quotes")
    ? held.then(() => inner(path, opts)) : inner(path, opts);
  quoted = { ...UNQUOTED, quotes: quotesOf(FOUR), asked_at: NOW / 1000, ...ranksOf(FOUR) };
  const asking = loadQuotes(false, ctx);
  reply = { ok: true, action: "remove", symbol: "NVDA", changed: 1 };
  await one('[data-wrm="NVDA"]').fire("click");
  release();
  await asking;
  const kept = FOUR.slice(1);
  assert.deepEqual([W.quotes, W.ivr], [quotesOf(kept), ranksOf(kept)]);
  one("#wsearch").value = "NVDA";
  reply = { ok: true, action: "add", symbol: "NVDA", changed: 1, fetch_error: null };
  await one("#waddf").fire("submit");
  assert.deepEqual([W.quotes, W.ivr], [quotesOf(FOUR), ranksOf(FOUR)]);
});

test("a symbol removed and watched again while a quote ask from before the removal is out gets that reply's quote and rank, and one still removed does not", async () => {
  show(FOUR.map((s) => row(s)), { wsym: "NVDA", quotes: quotesOf(FOUR), quotesAt: NOW / 1000 - 60,
    ivr: ranksOf(FOUR), wqat: 0 });
  let release;
  const held = new Promise((r) => { release = r; });
  const inner = globalThis.fetch;
  globalThis.fetch = (path, opts) => path.startsWith("/api/quotes")
    ? held.then(() => inner(path, opts)) : inner(path, opts);
  quoted = { ...UNQUOTED, quotes: quotesOf(FOUR), asked_at: NOW / 1000, ...ranksOf(FOUR) };
  const asking = loadQuotes(false, ctx);
  reply = { ok: true, action: "remove", symbol: "NVDA", changed: 1 };
  await one('[data-wrm="NVDA"]').fire("click");
  W.wsym = "AMD";
  draw();
  reply = { ok: true, action: "remove", symbol: "AMD", changed: 1 };
  await one('[data-wrm="AMD"]').fire("click");
  one("#wsearch").value = "NVDA";
  reply = { ok: true, action: "add", symbol: "NVDA", changed: 1, fetch_error: null };
  await one("#waddf").fire("submit");
  release();
  await asking;
  const watched = ["NVDA", "SPY", "QQQ"];
  assert.deepEqual([W.quotes, W.ivr], [quotesOf(watched), ranksOf(watched)]);
});

test("adding a symbol already watched asks for no quotes", async () => {
  show([row("NVDA")], { quotes: {}, quotesAt: NOW / 1000 - 60, wqat: NOW - 60000 });
  one("#wsearch").value = "NVDA";
  reply = { ok: true, action: "add", symbol: "NVDA", changed: 0, fetch_error: null };
  await one("#waddf").fire("submit");
  assert.deepEqual(posts.map((p) => p.path), ["/api/watchlist"]);
});
