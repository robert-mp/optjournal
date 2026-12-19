/* The replay panel as the reader drives it, run by `node --test`.
 *
 * Each test renders `replayPanel()` against a stand-in document that runs the
 * panel's actions, mounts it with `bindReplayControls`, and plays it on a
 * hand-driven animation clock: a frame
 * runs only when the test says so, so where playback stands is exact.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { beforeEach, test } from "node:test";

import { declared, render } from "./dom.mjs";
import { setClock } from "../../src/optjournal/static/format.js";
import { S } from "../../src/optjournal/static/state.js";
import { HY, R, REPLAY_ACTIONS, bindReplayControls, replayPanel } from "../../src/optjournal/static/replay-view.js";

/* The event kinds, strike sides and band sources the server sends (test_frontend
   holds the file to Python). */
const SENT = JSON.parse(readFileSync(new URL("./sent.json", import.meta.url), "utf8"));
const [SOLD, BOUGHT] = SENT.strike_sides;
const [MONEY, STRIKES, BOTH] = SENT.band_froms;

const T0 = Date.parse("2026-10-14T13:30:00Z") / 1000;
const LEG = { buy_sell: "SELL", action: "open", quantity: -1, strike: 140, put_call: "P",
  avg_price: 2.2 };
function event(bar, over = {}) {
  return { ts: T0 + bar * 3600, bar, label: `Event ${bar}`, kind: "open",
    legs: [LEG], cash: { base: 194.7, native: 220, ccy: "USD" },
    commission: { base: 0.9, native: 1.02, ccy: "USD" }, realized: null, delta_before: null,
    delta_after: null, held_after: true, ...over };
}
function replay(bars, events = []) {
  return { key: "lc:a", underlying: "NVDA", currency: "USD", bars: "hourly", intraday: true,
    points: Array.from({ length: bars }, (_, i) => [T0 + i * 3600, 100 + i]),
    strikes: [{ strike: 140, put_call: "P", side: SOLD, frm: null, to: null }],
    opened_ts: T0, closed_ts: null,
    fills: [], marks: [], band: [], band_from: null, events };
}
const BAND = [[T0, 95, 105], [T0 + 3600, 96, 106], [T0 + 7200, 97, 107]];

let doc, rp, queue, ids, now;
const draw = (html) => render(html, { actions: [REPLAY_ACTIONS] });
function open(r) {
  rp = r;
  doc = draw(replayPanel(r, "Unrealised", "€1.00"));
  bindReplayControls();
  return doc;
}
/* The shell's redraw: the same panel written again, the scrubber and the boxes put
   back as `restoreInputs` puts them, then bound. */
function redraw() {
  const was = one("#rscrub").value, stopping = one("#rstops").checked;
  doc = draw(replayPanel(rp, "Unrealised", "€1.00"));
  one("#rscrub").value = was;
  one("#rstops").checked = stopping;
  bindReplayControls();
}
const one = (sel) => doc.querySelector(sel);
const frame = (dt) => {
  now += dt;
  const due = [...queue.values()];
  queue.clear();
  due.forEach((cb) => cb(now));
};
const playing = () => queue.size > 0;
const drawnX = () => Number(one("#rcross").getAttribute("x1"));
/* Where each bar sits, read off the panel itself by scrubbing to it. */
function barX() {
  const scrub = one("#rscrub"), xs = [];
  for (let i = 0; i <= Number(scrub.max); i++) {
    scrub.value = String(i);
    scrub.fire("input");
    xs.push(drawnX());
  }
  return xs;
}

beforeEach(() => {
  setClock({ now: Date.parse("2026-10-21T18:00:00Z") / 1000, today: "2026-10-21",
    zone: "America/New_York" });
  S.state = { fx: { base: "EUR", quotes: [] } };
  S.ccy = null;
  R.replay = "lc:a";
  queue = new Map(); ids = 0; now = 0;
  globalThis.requestAnimationFrame = (cb) => { queue.set(++ids, cb); return ids; };
  globalThis.cancelAnimationFrame = (h) => { queue.delete(h); };
  draw("");
  bindReplayControls();
});

test("each legend key is a run of the line it names, wearing that line's classes", () => {
  open(replay(3));
  const keys = doc.querySelectorAll(".rkey svg").map((svg) =>
    svg.querySelectorAll("line").map((line) => line.getAttribute("class")).join(" "));
  assert.deepEqual(keys, ["sk put", "pxline"]);
  const drawn = one(".rwrap svg").querySelectorAll("line,polyline,path").map((line) => line.getAttribute("class"));
  for (const key of keys) assert.ok(drawn.includes(key), `no ${key} line on the chart`);
});

test("a bought strike is drawn dashed and the legend says so; a sold one is solid", () => {
  open({ ...replay(3), strikes: [{ strike: 140, put_call: "P", side: SOLD, frm: null, to: null },
    { strike: 130, put_call: "P", side: BOUGHT, frm: null, to: null }] });
  assert.deepEqual(one(".rwrap svg").querySelectorAll("line").map((line) => line.getAttribute("class"))
    .filter((cls) => cls.startsWith("sk ")), ["sk put", "sk put long"]);
  assert.ok(declared(".replay .sk.long")["stroke-dasharray"], "a bought strike is not dashed");
  assert.match(one(".rkey").textContent, /dashed = bought/);
  open(replay(3));
  assert.doesNotMatch(one(".rkey").textContent, /dashed/, "a legend for a line not drawn");
});

test("a replay with no bars says the prices job collects them by itself only on a server that runs a scheduler", () => {
  const prices = { job: "bars_daily", role: "prices", label: "daily prices",
    schedule: "Tuesday to Saturday at 12:30 Dublin time" };
  /* "no": the journal names no series for the underlying, so none is stored at all. */
  const said = (scheduled) => {
    S.state.scheduler = { scheduled, jobs: [prices] };
    return open({ ...replay(0), bars: "no", intraday: false }).querySelector("[data-empty]")
      .textContent.replace(/\s+/g, " ").trim();
  };
  assert.equal(said(true), "No price bars stored for NVDA yet. The daily prices job (Tuesday "
    + "to Saturday at 12:30 Dublin time) collects them by itself.");
  assert.equal(said(false), "No price bars stored for NVDA yet. The daily prices job collects "
    + "them when it runs (this server runs no job by itself).");
});

/* A series the journal names is read only over the trade's window, so a short
   read speaks of that window: the store may hold bars outside it. */
function windowSays(r) {
  S.state.scheduler = { scheduled: true, jobs: [{ job: "bars_daily", role: "prices",
    label: "daily prices", schedule: "Tuesday to Saturday at 12:30 Dublin time" }] };
  return open(r).querySelector("[data-empty]").textContent.replace(/\s+/g, " ").trim();
}

test("a replay with no bar in its trade's window says so of the window, not of the store", () => {
  assert.equal(windowSays(replay(0)), "No price bars stored for NVDA in this trade's window "
    + "yet. The daily prices job (Tuesday to Saturday at 12:30 Dublin time) collects them by itself.");
});

test("a replay with one bar says how many its trade's window holds rather than that none are stored", () => {
  assert.equal(windowSays({ ...replay(1), bars: "daily", intraday: false }), "Only 1 daily bar "
    + "stored for NVDA in this trade's window, too few to draw. The daily prices job (Tuesday "
    + "to Saturday at 12:30 Dublin time) collects them by itself.");
});

/* What the server sends is text, and a name that holds markup must read as the name. */
const HOSTILE = "<img src=x onerror=alert(1)>";
const withPrices = () => { S.state.scheduler = { scheduled: true, jobs: [{ job: "bars_daily",
  role: "prices", label: "daily prices", schedule: "Tuesday to Saturday at 12:30 Dublin time" }] }; };

test("an underlying that holds markup reads as text in the empty note", () => {
  withPrices();
  const empty = open({ ...replay(0), underlying: HOSTILE }).querySelector("[data-empty]");
  assert.equal(empty.querySelector("img"), null, "the note made an element from the name");
  assert.match(empty.textContent, /No price bars stored for <img src=x onerror=alert\(1\)> in/);
});

test("a bar size that holds markup reads as text in the chart's title", () => {
  const title = open({ ...replay(3), bars: HOSTILE }).querySelector("title");
  assert.equal(title.querySelector("img"), null, "the title made an element from the bar size");
  assert.match(title.textContent, /across 3 <img src=x onerror=alert\(1\)> bars/);
});

test("a currency code that holds markup makes no element in a leg's price, the readout or a card's figures", () => {
  S.state.fx = { base: HOSTILE, quotes: [] };
  const charged = (native) => ({ base: native, native, ccy: HOSTILE });
  const e = event(1, { legs: [{ ...LEG, currency: HOSTILE }], cash: charged(220),
    commission: charged(1.02), realized: charged(35.2) });
  open({ ...replay(3, [e]), currency: HOSTILE,
    marks: [0, 1, 2].map((i) => [T0 + i * 3600, 12.5, 0.3]) });
  one(".evc").fire("click");
  assert.equal(doc.querySelector("img"), null, "a currency code made an element");
  assert.match(one(".evl div").textContent, /@ 2\.20$/, "the leg's price no longer prints");
});

test("no text a replay sends makes an element, in the notes, the chart, the strip or the card", () => {
  /* Each field's markup names the field, so a failure says which one went in raw, and
     its quote closes an attribute the text is written into. */
  const bad = (field) => `"><img alt=${field}>`;
  S.state.scheduler = { scheduled: true, jobs: [{ job: "bars_daily", role: "prices",
    label: bad("jobLabel"), schedule: bad("jobSchedule") }] };
  const e = event(1, { label: bad("eventLabel"), kind: bad("eventKind"),
    legs: [{ ...LEG, put_call: bad("legRight") },
      { ...LEG, buy_sell: bad("buySell"), action: bad("action") }] });
  const made = [0, 1, 3].flatMap((bars) => {
    const r = { ...replay(bars, [e]), key: bad("key"), underlying: bad("underlying"),
      bars: bad("bars"), strikes: [{ strike: 140, put_call: bad("strikeRight"), side: SOLD,
        frm: null, to: null }] };
    doc = draw(replayPanel(r, bad("panelLabel"), "€1.00"));
    bindReplayControls();
    one(".evc")?.fire("click");
    return doc.querySelectorAll("img").map((img) => img.getAttribute("alt"));
  });
  assert.deepEqual(made, [], "these fields made an element");
  assert.equal(one("#rfocus .ft").textContent, bad("eventLabel"), "the card was not raised");
});

test("the panel's note speaks of strikes and the model only for a replay that draws them", () => {
  const note = (r) => open(r).querySelectorAll(".note").at(-1).textContent.replace(/\s+/g, " ").trim();
  const stock = note({ ...replay(3), strikes: [] });
  assert.doesNotMatch(stock, /option|strike|MODELLED/i, "a stock's replay has no strike and no model");
  assert.match(stock, /hidden ahead of the scrubber/);
  assert.doesNotMatch(note(replay(3)), /MODELLED/, "a replay with no band draws no expected move");
  const banded = note({ ...replay(3), band: [[T0, 95, 105], [T0 + 3600, 96, 106]], band_from: MONEY });
  assert.match(banded, /^The line is the UNDERLYING's price, not the option's\..*Each strike spans .*hidden ahead .*Expected move and eff Δ are MODELLED/);
});

test("a band says where its vol is from, on the legend and in the note", () => {
  /* The vol at the money states the underlying's expected move. A band read from
     the strikes held carries their skew, and a reader who is not told reads it as
     the underlying's. */
  const said = (band_from) => {
    open({ ...replay(3), band: BAND, band_from });
    return [one(".rkey").textContent.replace(/\s+/g, " ").trim().split(" · ").at(-1),
      doc.querySelectorAll(".note").at(-1).textContent.replace(/\s+/g, " ")];
  };
  const [money, why] = said(MONEY);
  assert.equal(money, "expected move (1 SD)");
  assert.match(why, /option nearest the money/);
  assert.doesNotMatch(why, /skew/, "a band at the money was said to carry a skew");
  const [strikes, whyStrikes] = said(STRIKES);
  assert.equal(strikes, "expected move (1 SD, from your strikes)");
  assert.match(whyStrikes, /holds no price for an option at the money.*strikes you held.*skew/);
  const [both, whyBoth] = said(BOTH);
  assert.equal(both, "expected move (1 SD, partly from your strikes)");
  assert.match(whyBoth, /nearest the money.*Elsewhere.*strikes you held/);
});

test("the kicker and the legend call the line the underlying only on a replay that draws strikes", () => {
  const said = (r) => {
    open(r);
    return [one(".kicker").textContent.trim(), one(".rkey").textContent.replace(/\s+/g, " ").trim()];
  };
  assert.deepEqual(said({ ...replay(3), underlying: "SPY", strikes: [] }), ["replay · SPY", "price"]);
  assert.deepEqual(said(replay(3)), ["replay · NVDA underlying", "put strike · underlying"]);
});

test("the panel's span is its entry and exit instants on the exchange's clock", () => {
  open({ ...replay(3), closed_ts: T0 + 7 * 86400 + 5.5 * 3600 });
  assert.equal(one(".sub.mono").textContent.split(" · ")[0],
    "2026-10-14 09:30 → 2026-10-21 15:00");
  open(replay(3));
  assert.equal(one(".sub.mono").textContent.split(" · ")[0], "2026-10-14 09:30 → open");
});

test("a card whose entry predates the archive spans from pre-archive, as its row dates it", () => {
  const span = () => one(".sub.mono").textContent.split(" · ")[0];
  open({ ...replay(3), opened_ts: null, fills: [T0 + 3600] });
  assert.equal(span(), "pre-archive → open");
  open({ ...replay(3), opened_ts: null, closed_ts: T0 + 2 * 3600, fills: [T0 + 3600] });
  assert.equal(span(), "pre-archive → 2026-10-14 11:30");
  open({ ...replay(3), opened_ts: null });
  assert.equal(span(), "entry date unknown — every bar held", "a snapshot's, with no fill on record");
});

test("an event's strip card and focus card print its instant as the span does", () => {
  open(replay(6, [event(2)]));
  assert.equal(one(".evc .evh .cap").textContent, "2026-10-14 11:30");
  one(".evc").fire("click");
  assert.equal(one("#rfocus .fw").textContent, "2026-10-14 11:30");
});

test("the strip and the card over the chart state one event's facts alike", () => {
  const close = event(3, { kind: "close", label: "Short put close",
    legs: [{ ...LEG, buy_sell: "BUY", action: "close" }],
    cash: { base: -690.3, native: -780, ccy: "USD" },
    commission: { base: 1.2, native: 1.3, ccy: "USD" },
    realized: { base: 1200.4, native: 1356.5, ccy: "USD" }, delta_before: 0.69,
    delta_after: null, held_after: false });
  open(replay(6, [close]));
  const strip = one(".evc .evm");
  assert.equal(strip.textContent,
    "debit −€690.30 · commission €1.20 · realised +€1,200.40 · eff Δ 0.69 → flat");
  one(".evc").fire("click");
  const rows = doc.querySelectorAll("#rfocus .fr")
    .map((row) => [row.children[0].textContent, row.children[1].textContent]);
  assert.deepEqual(rows, [["strikes", "140P"], ["debit", "−€690.30"], ["commission", "€1.20"],
    ["realised", "+€1,200.40"], ["eff Δ", "0.69 → flat"]]);
  const open1 = event(1, { cash: { base: 2202.05, native: 2490, ccy: "USD" }, delta_after: 0.69 });
  open(replay(6, [open1]));
  assert.equal(one(".evc .evm").textContent, "credit €2,202.05 · commission €0.90 · eff Δ 0.69",
    "an opening event has no before, so its delta is one figure");
});

test("an event that leaves a position held is not called flat before a bar marks it", () => {
  const partial = event(5, { kind: "close", label: "Short put close",
    legs: [{ ...LEG, buy_sell: "BUY", action: "close", quantity: 1 }],
    cash: { base: -17.7, native: -20, ccy: "USD" }, delta_before: 0.69 });
  open(replay(6, [partial]));
  assert.match(one(".evc .evm").textContent, /eff Δ 0\.69 → —$/);
});

test("an event card's legs wear their side's hue, as a fill's badge does", () => {
  open(replay(6, [event(2, { legs: [LEG, { ...LEG, buy_sell: "BUY", action: "close" }] })]));
  assert.deepEqual(doc.querySelectorAll(".evl span").map((s) => [s.textContent, s.className]),
    [["STO", "side sell"], ["BTC", "side buy"]]);
});

test("an event card's legs read as a fill's leg does: unsigned, a strike only on an option", () => {
  /* Legs in two currencies, so the replay has none of its own (`replay.replays`)
     and each price is in its leg's. */
  const sold = { ...LEG, quantity: -3, strike: 695, put_call: "C", avg_price: 1.95, currency: "USD" };
  const shares = { buy_sell: "BUY", action: "open", quantity: 20, strike: null, put_call: null,
    avg_price: 94.3, currency: "EUR" };
  open({ ...replay(6, [event(2, { legs: [sold, shares] })]), currency: null });
  assert.deepEqual(doc.querySelectorAll(".evl div").map((d) => d.textContent),
    ["STO 3 × 695C @ $1.95", "BTO 20 @ €94.30"]);
});

test("an event card answers Enter and Space pressed on itself, as a button does", () => {
  open(replay(6, [event(2)]));
  const card = one(".evc");
  let prevented = 0;
  const key = (k, target) => target.fire("keydown", { key: k, preventDefault: () => prevented++ });
  key("Enter", card);
  assert.equal(one("#rscrub").value, "2", "Enter on the card did not seek to its event");
  one("#rscrub").value = "5";
  key(" ", one(".evc .evt"));
  assert.equal(one("#rscrub").value, "5", "a key meant for something inside the card moved the replay");
  key(" ", card);
  assert.equal(one("#rscrub").value, "2", "Space on the card did not seek to its event");
  assert.equal(prevented, 2);
});

test("every kind of event the server sends wears a badge of its own the stylesheet paints", () => {
  const hues = SENT.kinds.map((kind) => {
    open(replay(6, [event(2, { kind })]));
    const painted = one(".evc .evk").className.split(/\s+/).filter((c) => declared(`.evk.${c}`).background);
    assert.equal(painted.length, 1, `${kind} wears ${painted.length} painted badge classes`);
    return painted[0];
  });
  assert.equal(new Set(hues).size, SENT.kinds.length, `kinds share a hue: ${hues}`);
});

test("a realised figure takes its hue and sign from the figure it prints", () => {
  /* A roll across two currencies has no native amount, so the card prints the base
     restatement, and the hue and the + come from that same figure. */
  open(replay(6, [event(3, { kind: "roll", realized: { base: 35.2, native: null, ccy: null },
    cash: { base: -12.5, native: null, ccy: null } })]));
  const realised = one(".evc .evm b");
  assert.equal(realised.textContent, "+€35.20");
  assert.equal(realised.className, "pos");
  assert.match(one(".evc .evm").textContent, /^debit −€12\.50/);
});

test("a roll's card names the strikes it closed, then the ones it opened", () => {
  const roll = event(2, { kind: "roll", label: "Roll", legs: [
    { ...LEG, strike: 150, action: "open" },
    { ...LEG, buy_sell: "BUY", quantity: 1, action: "close" }] });
  open(replay(6, [roll]));
  one(".evc").fire("click");
  const rows = doc.querySelectorAll("#rfocus .fr")
    .map((row) => [row.children[0].textContent, row.children[1].textContent]);
  assert.deepEqual(rows[0], ["strikes", "140P → 150P"]);
});

test("a redraw during playback carries on from where the loop stood", () => {
  open(replay(10));
  one("#rscrub").value = "3";
  one("[data-rplay]").fire("click");
  frame(0); frame(400);
  const stood = drawnX();
  redraw();
  assert.ok(playing(), "the redraw stopped the replay");
  assert.equal(queue.size, 1, "the replaced panel's loop still runs beside the new one");
  assert.ok(one("[data-rplay]").classList.contains("playing"), "the redrawn button shows pause");
  frame(0); frame(10);
  assert.ok(drawnX() >= stood, "it went back to the rounded scrubber");
  one("[data-rplay]").fire("click");
  assert.ok(!one("[data-rplay]").classList.contains("playing"), "the paused button still reads pause");
  redraw();
  assert.ok(!playing(), "a parked replay started");
});

test("a second replay opened over a playing one opens paused, its scrubber its own", () => {
  open(replay(10));
  one("[data-rplay]").fire("click");
  open({ ...replay(10), key: "lc:b" });
  assert.ok(!playing(), "the new panel carries on the old one's playback");
  one("[data-rplay]").fire("click");
  draw("");
  bindReplayControls();
  assert.ok(!playing(), "closing the panel that played left its loop running");
  assert.equal(one("#rscrub").getAttribute("data-subject"), "lc:b",
    "the scrubber does not name its replay, so another's bar is restored onto it");
});

for (const interrupt of ["redraw", "speed"]) {
  test(`after a ${interrupt}, playback halts at its next stop and does not go back`, () => {
    for (const [bars, stops, stopOn, start] of [[18, [3, 9], true, 4], [9, [], false, 2]]) {
      open(replay(bars, stops.map((s) => event(s))));
      const xs = barX();
      const target = stopOn ? stops.at(-1) : bars - 1;
      one("#rstops").checked = stopOn;
      one("#rscrub").value = String(start);
      one("[data-rplay]").fire("click");
      frame(0);
      // Interrupt between bars, just before the event or the end.
      const short = () => Number(one("#rscrub").value) >= target-0.5 && drawnX() < xs[target];
      for (let i = 0; i < 20000 && !short(); i++) frame(100);
      const before = drawnX();
      assert.ok(short() && before >= (xs[target - 1] + xs[target]) / 2,
        "playback never reached the half bar before its stop");
      if (interrupt === "redraw") {
        redraw();
      } else {
        one("#rspeed").value = "2";
        one("#rspeed").fire("change");
      }
      const drawn = [];
      for (let i = 0; i < 20000 && playing(); i++) { frame(100); drawn.push(drawnX()); }
      assert.deepEqual([one("#rscrub").value, playing()], [String(target), false],
        "playback ran past the stop it had not reached yet");
      assert.ok(Math.min(...drawn) >= before, "playback went back instead of finishing");
      if (stopOn) {
        assert.ok(one("#rfocus").classList.contains("on"));
        assert.equal(one("#rfocus .ft").textContent, `Event ${target}`, "the card for its bar");
      }
    }
  });
}

test("dismissing the card playback raised carries on to the next stop", () => {
  open(replay(12, [event(3), event(7)]));
  one("#rscrub").value = "0";
  one("[data-rplay]").fire("click");
  for (let i = 0; i < 20000 && playing(); i++) frame(100);
  assert.equal(one("#rfocus .ft").textContent, "Event 3");
  one("#rfx").fire("click");
  assert.ok(!one("#rfocus").classList.contains("on"));
  for (let i = 0; i < 20000 && playing(); i++) frame(100);
  assert.deepEqual([one("#rscrub").value, one("#rfocus .ft").textContent], ["7", "Event 7"]);
});

test("a redraw keeps the card playback halted on, and dismissing it after still carries on", () => {
  open(replay(12, [event(3), event(7)]));
  one("#rscrub").value = "0";
  one("[data-rplay]").fire("click");
  for (let i = 0; i < 20000 && playing(); i++) frame(100);
  redraw();
  assert.deepEqual([one("#rfocus").classList.contains("on"), one("#rfocus .ft")?.textContent,
    one("#rscrub").value, playing()], [true, "Event 3", "3", false]);
  one("#rfx").fire("click");
  for (let i = 0; i < 20000 && playing(); i++) frame(100);
  assert.deepEqual([one("#rscrub").value, one("#rfocus .ft").textContent], ["7", "Event 7"]);
});

test("a redraw keeps the card a strip press raised, and dismissing it plays nothing", () => {
  open(replay(12, [event(3), event(7)]));
  one('[data-rts]').fire("click");
  redraw();
  assert.equal(one("#rfocus .ft")?.textContent, "Event 3");
  one("#rfx").fire("click");
  assert.deepEqual([one("#rfocus").classList.contains("on"), playing()], [false, false]);
});

test("the price axis is labelled at round values, to the decimals its step needs", () => {
  const yLabels = () => doc.querySelectorAll("text.tk")
    .filter((t) => t.getAttribute("x") === "45").map((t) => t.textContent);
  open(replay(5));
  assert.deepEqual(yLabels(), ["100", "120", "140"]);
  open({ ...replay(3), strikes: [], points: [[T0, 100], [T0 + 3600, 100.3], [T0 + 7200, 100.6]] });
  assert.deepEqual(yLabels(), ["100.0", "100.2", "100.4", "100.6"]);
});

test("a replay whose cost is not on record says so where the P&L would be, and one with no mark says that", () => {
  const marks = [0, 1, 2].map((i) => [T0 + i * 3600, null, 0.12]);
  for (const [costUnknown, says] of [[true, "P&L unknown, its cost is not on record"],
    [false, "no mark"]]) {
    open({ ...replay(3), marks, cost_unknown: costUnknown });
    assert.match(one("#rread").textContent, new RegExp(`· ${says}$`));
  }
});

/* ---------------------------------------------------------------- what if I held? */

/* A put closed at bar 2 of six, held on in the what-if to bar 7, where it settles:
   bar 3 a real close, the rest marked. Its credit was 200 and it took 100. */
const WHATIF = { realised: 100, exit_ts: T0 + 2 * 3600, entry_ts: T0,
  points: [[T0 + 6 * 3600, 106], [T0 + 7 * 3600, 107]],
  series: [[T0, 0, "model"], [T0 + 3600, 60, "model"], [T0 + 2 * 3600, 100, "model"],
    [T0 + 3 * 3600, 130, "close"], [T0 + 4 * 3600, 90, "model"], [T0 + 5 * 3600, 150, "model"],
    [T0 + 6 * 3600, 170, "model"], [T0 + 7 * 3600, 210, "exact"]],
  sessions: [T0 + 3 * 3600, T0 + 5 * 3600, T0 + 7 * 3600], settles: T0 + 7 * 3600, odte: false,
  session_open: T0, premium: 200 };
const closed = (over = {}) => ({ ...replay(6), closed_ts: T0 + 2 * 3600, whatif: WHATIF,
  whatif_missing: null, ...over });

/* The shell's loop: a control's redraw renders the panel again and binds it. */
function live(r) {
  rp = r;
  const ctx = { draw() {
    doc = render(replayPanel(rp, "Realised", "€1.00"), { actions: [REPLAY_ACTIONS], ctx });
    bindReplayControls();
  } };
  ctx.draw();
}
const said = (sel) => one(sel).textContent.replace(/\s+/g, " ").trim();

beforeEach(() => {
  Object.assign(HY, { on: false, tool: "hold", horizon: "3d", drag: null, rules: {
    days: { target: "50", stop: "2", days: "21", check: "daily" },
    odte: { target: "50", stop: "2", clock: "15:00" } } });
});

test("with the what-if off a closed card's replay draws what it drew before there was one", () => {
  const toggle = /<div class="hyrow">[\s\S]*?<\/button><\/div>/;
  const drawn = replayPanel(closed(), "Realised", "€1.00");
  assert.match(drawn, toggle, "a closed card offers the what-if");
  assert.equal(drawn.replace(toggle, ""),
    replayPanel(closed({ whatif: null }), "Realised", "€1.00"));
  assert.doesNotMatch(replayPanel({ ...replay(6), whatif: null, whatif_missing: null },
    "Unrealised", "€1.00"), toggle, "an open position has no exit to hold past");
});

test("H draws the what-if, its figures hypothetical and boxed apart from what you took", () => {
  live(closed());
  doc.body.fire("keydown", { key: "h" });
  assert.equal(one("#hyon").getAttribute("aria-pressed"), "true");
  assert.ok(one(".hypnl") && one("#hyfull"), "no P&L pane");
  /* At the end of +3d the put has settled: exact, and Δ exact with it. */
  assert.deepEqual([said("#hyhyp .hyv"), said("#hyhyp .hytag"), said("#hytook .hyv"),
    said("#hydelta .hyv")], ["= +$210.00", "exact", "+$100.00", "= +$110.00"]);
  assert.ok(one("#hyhyp").classList.contains("hyp") && one("#hytook").classList.contains("real"));
  /* Scrubbed back to the real close after the exit, the figure is a mark. */
  const scrub = one("#rscrub");
  scrub.value = "3"; scrub.fire("input");
  assert.deepEqual([said("#hyhyp .hyv"), said("#hyhyp .hytag"), said("#hydelta .hyv")],
    ["≈ +$130", "close", "≈ +$30"]);
  one('[data-hytool="rule"]').fire("click");
  one("#hytarget").fire("keydown", { key: "h" });
  assert.equal(one("#hyon").getAttribute("aria-pressed"), "true", "a key typed in a field toggled it");
  doc.body.fire("keydown", { key: "h" });
  assert.equal(one(".hypnl"), null, "H again leaves it off");
});

test("the dragged exit moves a bar a key, reads what that exit would have taken, and Esc puts it back", () => {
  HY.on = true; HY.tool = "drag";
  live(closed());
  const grip = () => one("#hygrip");
  assert.equal(said("#hydelta .hyv"), "$0", "the handle starts on your exit");
  grip().fire("keydown", { key: "ArrowLeft" });
  assert.deepEqual([said("#hyhyp .hyk"), said("#hyhyp .hyv"), said("#hydelta .hyv")],
    ["Exit here 14 Oct, 10:30 modelled", "≈ +$60", "≈ −$40"]);
  grip().fire("keydown", { key: "ArrowLeft" });
  assert.equal(said("#hyhyp .hyv"), "≈ +$60", "the handle went back past the entry");
  grip().fire("keydown", { key: "End" });
  assert.equal(said("#hyhyp .hyv"), "= +$210.00");
  grip().fire("keydown", { key: "Escape" });
  assert.equal(said("#hydelta .hyv"), "$0");
});

test("an exit rule is read as it is typed, and a field that names no number names no rule", () => {
  HY.on = true; HY.tool = "rule";
  live(closed());
  /* Half the 200 credit is 100: on daily closes it is first kept at bar 3's close. */
  assert.match(said("#hyhyp .hyk"), /^Rule exit · target hit 14 Oct, 12:30 close$/);
  const target = one("#hytarget");
  target.value = "80"; target.fire("input");
  assert.match(said("#hyhyp .hyk"), /^Rule exit · target hit .* exact$/, "160 is kept only at the settlement");
  one('[data-hycheck="hourly"]').fire("click");
  one("#hytarget").value = "50"; one("#hytarget").fire("input");
  assert.match(said("#hyhyp .hyk"), /11:30 modelled$/, "hourly reads the modelled bar 2");
  one("#hystop").value = "x"; one("#hystop").fire("input");
  assert.equal(one("#hystop").getAttribute("aria-invalid"), "true");
  assert.match(said(".hyrow + .cap, .hyopts .cap"), /Type a number in each field/);
  assert.equal(HY.rules.days.stop, "x", "the next trade of its kind opens with what was typed");
});

test("a closed card with no what-if says why, and H does nothing on it", () => {
  live(closed({ whatif: null, whatif_missing: "expired" }));
  assert.equal(one("#hyon").disabled, true);
  assert.equal(said("#hywhy"), "Held to expiry: nothing was left to hold past it.");
  doc.body.fire("keydown", { key: "h" });
  assert.equal(HY.on, false);
});

test("smooth playback beyond the real exit reports only completed hypothetical marks", () => {
  HY.on = true;
  live(closed());
  const scrub = one("#rscrub");
  scrub.value = "3"; scrub.fire("input");
  const atClose = drawnX();
  const hypothetical = () => [said("#hyhyp .hyv"), said("#hyhyp .hytag")];
  assert.deepEqual(hypothetical(), ["≈ +$130", "close"]);
  one("[data-rplay]").fire("click");
  frame(0); frame(1250);
  assert.ok(Number(scrub.value) > 3 && Number(scrub.value) < 4);
  assert.ok(drawnX() > atClose);
  assert.deepEqual(hypothetical(), ["≈ +$130", "close"]);
  frame(1750);
  assert.deepEqual(hypothetical(), ["≈ +$90", "modelled"]);
  const chart = one("[data-rchart]");
  const width = Number(chart.getAttribute("viewBox").split(" ")[2]);
  chart.viewBox = { baseVal: { width } };
  chart.getBoundingClientRect = () => ({ left: 0, width });
  chart.fire("pointermove", { clientX: atClose });
  assert.deepEqual(hypothetical(), ["≈ +$130", "close"]);
  chart.fire("pointerout", { relatedTarget: null });
  assert.deepEqual(hypothetical(), ["≈ +$90", "modelled"]);
  assert.equal(said("#hytook .hyv"), "+$100.00");
});

test("a post-exit bar without a hypothetical mark does not reveal the future settlement", () => {
  HY.on = true;
  const absent = T0 + 4 * 3600;
  const series = WHATIF.series.filter(([at]) => at !== absent);
  live(closed({ whatif: { ...WHATIF, series } }));
  const scrub = one("#rscrub");
  scrub.value = "4.8"; scrub.fire("input");
  assert.match(said("#hyhyp"), /No bar to read/);
  assert.equal(one("#hyhyp .hyv"), null);
  assert.equal(said("#hytook .hyv"), "+$100.00");
  scrub.value = "7"; scrub.fire("input");
  assert.deepEqual([said("#hyhyp .hyv"), said("#hyhyp .hytag")], ["= +$210.00", "exact"]);
});

test("an exact bar's expected range follows the playhead and stays unavailable in a data gap", () => {
  open({ ...replay(3), band: [[T0, 82.64, 121], [T0+7200, 100, 104.04]], band_from: MONEY });
  const scrub = one("#rscrub");
  assert.equal(one("#rrange").textContent, "Expected range 100.00–104.04");
  scrub.value = "1.9"; scrub.fire("input");
  assert.equal(one("#rrange").textContent, "Expected range unavailable");
  scrub.value = "0.9"; scrub.fire("input");
  assert.equal(one("#rrange").textContent, "Expected range 82.64–121.00");
  assert.equal(scrub.getAttribute("aria-valuetext"), "14 Oct, 09:30");
});

test("layer toggles survive a redraw during playback and reset when a different trade opens", () => {
  const data = { ...replay(4), fills: [T0], band: BAND, band_from: MONEY,
    marks: [[T0, 3, -0.1], [T0+3600, 4, 0.2]] };
  open(data);
  one("[data-rplay]").fire("click");
  frame(0); frame(300);
  for (const el of doc.querySelectorAll("[data-rtoggle]")) {
    el.fire("click");
    assert.equal(el.getAttribute("aria-pressed"), "false");
    const nodes = doc.querySelectorAll(`[data-rlayer="${el.dataset.rtoggle}"]`);
    assert.ok(nodes.length > 0 && nodes.every(n => n.classList.contains("rhidden")));
  }
  const x = drawnX();
  redraw();
  assert.ok(playing());
  assert.equal(drawnX(), x);
  assert.ok(doc.querySelectorAll("[data-rtoggle]").every(n => n.getAttribute("aria-pressed")==="false"));
  one('[data-rtoggle="band"]').fire("click");
  assert.ok(!one("#rrange").classList.contains("rhidden"));
  open({ ...data, key: "lc:b" });
  assert.ok(doc.querySelectorAll("[data-rtoggle]").every(n => n.getAttribute("aria-pressed")==="true"));
  assert.ok(!playing());
});

test("fractional dragging, pausing and bar-wise keyboard seeking keep the cursor and the displayed close aligned", () => {
  open(replay(5, [event(1)]));
  const scrub = one("#rscrub");
  scrub.value = "0.72"; scrub.fire("input");
  const left = drawnX();
  assert.equal(scrub.getAttribute("aria-valuetext"), "14 Oct, 09:30");
  assert.ok(!one(".evc").classList.contains("on"));
  one("[data-rplay]").fire("click"); frame(0); frame(100);
  one("[data-rplay]").fire("click");
  const paused = drawnX();
  assert.ok(paused > left);
  redraw();
  assert.equal(drawnX(), paused);
  one("[data-rplay]").fire("click"); frame(0);
  assert.equal(drawnX(), paused);
  let handled = 0;
  one("#rscrub").fire("keydown", {key:"ArrowRight", preventDefault(){handled++;}});
  assert.deepEqual([one("#rscrub").value, playing(), handled], ["1", false, 1]);
  assert.ok(one(".evc").classList.contains("on"));
  one("#rscrub").fire("keydown", {key:"ArrowLeft", preventDefault(){handled++;}});
  assert.equal(one("#rscrub").value, "0");
});

test("reduced motion advances on closes without moving through invented intermediate positions", () => {
  const live = { matches: true };
  const previous = globalThis.matchMedia;
  globalThis.matchMedia = () => live;
  try {
    open(replay(3));
    one("[data-rplay]").fire("click"); frame(0);
    const start = drawnX();
    frame(9000);
    assert.equal(drawnX(), start);
    frame(1000);
    assert.equal(one("#rscrub").value, "1");
    assert.ok(drawnX() > start);
    live.matches = false;
    frame(100);
    assert.ok(Number(one("#rscrub").value) > 1);
  } finally {
    if (previous) globalThis.matchMedia = previous;
    else delete globalThis.matchMedia;
  }
});

test("looping from after the last decision honours event stops on the next pass", () => {
  open(replay(5, [event(1)]));
  one("#rscrub").value = "3"; one("#rscrub").fire("input");
  one("#rloop").checked = true;
  one("[data-rplay]").fire("click");
  frame(0); frame(5100); frame(5100);
  assert.deepEqual([one("#rscrub").value, playing(), one("#rfocus .ft").textContent], ["1", false, "Event 1"]);
});

test("a price moves over 60 refresh ticks without rebuilding the bar readout or scanning event cards", () => {
  open(replay(5, [event(2)]));
  one("[data-rplay]").fire("click");
  const root = one("[data-rpanel]"), read = one("#rread"), card = one("[data-rts]");
  const content = read.children[0], start = drawnX();
  const query = root.querySelectorAll.bind(root);
  let queries = 0, classWrites = 0;
  root.querySelectorAll = (...args) => { queries++; return query(...args); };
  const toggle = card.classList.toggle;
  card.classList.toggle = (...args) => { classWrites++; return toggle(...args); };
  for (let i = 0; i < 60; i++) frame(16);
  assert.ok(drawnX() > start);
  assert.equal(read.children[0], content);
  assert.equal(queries, 0);
  assert.equal(classWrites, 0);
});

test("an event shows each saved broker observation beside its modelled position delta", () => {
  const at = T0+3600;
  S.state.journal = {events:{"lc:a":[{ts:at,kind:"roll",reason:"Reduce risk <today>",legs:[
    {symbol:"TEST 140P",delta:-0.25,observed_at:"2026-10-14T14:28:48Z"},
    {symbol:"TEST 155C",delta:0,observed_at:"2026-10-14T14:29:05Z"},
  ]}]}};
  open(replay(3,[event(1,{kind:"roll",delta_after:0.42})]));
  one(".evc").fire("click");
  for (const node of [one(".evm"), one("#rfocus")]) {
    assert.match(node.textContent,/roll reason.*Reduce risk <today>/);
    assert.match(node.textContent,/eff Δ.*0\.42/);
    assert.match(node.textContent,/broker Δ.*TEST 140P −0\.25 · 2026-10-14 10:28 ET/);
    assert.match(node.textContent,/broker Δ.*TEST 155C 0\.00 · 2026-10-14 10:29 ET/);
  }
});
