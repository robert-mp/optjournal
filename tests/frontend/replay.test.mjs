/* Unit tests for the replay chart's arithmetic, run by `node --test`.
 *
 * node:test and node:assert are both builtin, so this adds no dependency to a
 * project whose whole point is having almost none. The suite drives it through
 * tests/test_frontend.py so a single `pytest` run covers both languages.
 */

import assert from "node:assert/strict";
import test from "node:test";

import {
  bandSegments,
  barsPerMs,
  deltaDomain,
  deltaOf,
  deltaSegments,
  domainOf,
  frameAt,
  horizons,
  lastReachedEvent,
  markAt,
  nextStop,
  plotGeometry,
  priceTrace,
  ruleExit,
  ruleLevels,
  sessionBreaks,
  sessionClock,
  strikeSpan,
  whatIfPoints,
  xAtPosition,
} from "../../src/optjournal/static/replay.js";

const BOX = { left: 52, top: 12, width: 792, height: 228 };
const PRICE = [
  [1000, 100],
  [2000, 110],
  [3000, 105],
];

function geometry(points = PRICE, strikes = [], band = []) {
  return plotGeometry(points, strikes, band, BOX);
}

test("the domain contains every strike, however far out of the money", () => {
  const { lo, hi } = domainOf(PRICE, [{ strike: 270 }, { strike: 700 }], []);
  assert.ok(lo < 100, "the price low fell outside the domain");
  assert.ok(hi > 700, "a far-OTM strike was clipped off-canvas");
});

test("the domain contains the band", () => {
  const { lo, hi } = domainOf(PRICE, [], [[1000, 40, 160]]);
  assert.ok(lo < 40 && hi > 160);
});

test("x spans the full plot width", () => {
  const { xs } = geometry();
  assert.equal(xs[0], BOX.left);
  assert.equal(xs[xs.length - 1], BOX.left + BOX.width);
});

test("an overnight gap costs no horizontal room", () => {
  // One hour, then eighteen. A linear time axis would give the second 18x the
  // width and draw it as a long diagonal across a closed market.
  const { xs } = geometry([
    [0, 100],
    [3600, 101],
    [3600 + 18 * 3600, 102],
  ]);
  assert.equal(xs[1] - xs[0], xs[2] - xs[1]);
});

test("y is inverted: a higher price sits higher on screen", () => {
  const { yOf } = geometry();
  assert.ok(yOf(110) < yOf(100), "the y axis is upside down");
});

test("a timestamp between two bars interpolates across them", () => {
  const geo = geometry();
  const mid = geo.at(1500);
  assert.ok(mid.x > geo.xs[0] && mid.x < geo.xs[1]);
  // Halfway in time is halfway in price: 100 -> 110 at 1500 of [1000, 2000].
  assert.ok(Math.abs(mid.y - geo.yOf(105)) < 1e-9);
});

test("a timestamp outside the window clamps to an edge", () => {
  const geo = geometry();
  assert.equal(geo.at(0).x, geo.xs[0]);
  assert.equal(geo.at(9e9).x, geo.xs[2]);
  assert.equal(geo.at(null), null);
});

test("scrubbing to a bar reveals exactly up to that bar", () => {
  const geo = geometry();
  const state = { points: PRICE, marks: [], xs: geo.xs };
  const first = frameAt(state, 0);
  const last = frameAt(state, 2);
  assert.equal(first.index, 0);
  assert.equal(last.index, 2);
  assert.ok(first.revealWidth < last.revealWidth, "the reveal did not advance");
  // The future must be hidden: bar 0's reveal cannot reach bar 1.
  assert.ok(first.revealWidth < geo.xs[1]);
});

test("a frame reports its own bar's price and timestamp", () => {
  const geo = geometry();
  const frame = frameAt({ points: PRICE, marks: [], xs: geo.xs }, 1);
  assert.equal(frame.ts, 2000);
  assert.equal(frame.price, 110);
});

test("P&L is looked up by timestamp, not by shared index", () => {
  // The marks series is SHORTER than the bars whenever a leading bar had no
  // solvable vol. Index alignment would report bar 0's P&L against bar 1's
  // price, the exact defect this asserts against.
  const geo = geometry();
  const marks = [
    [2000, 250, 0.4],
    [3000, 300, 0.5],
  ];
  const state = { points: PRICE, marks, xs: geo.xs };
  assert.equal(frameAt(state, 0).pnl, null, "bar 0 has no mark and must say so");
  assert.equal(frameAt(state, 1).pnl, 250);
  assert.equal(frameAt(state, 2).pnl, 300);
  assert.equal(frameAt(state, 2).delta, 0.5);
});

test("a missing mark is null rather than a neighbour's figure", () => {
  assert.equal(markAt([[100, 1, 0]], 200), null);
  assert.equal(markAt([[300, 1, 0]], 200), null);
  assert.deepEqual(markAt([[200, 5, 0.1]], 200), [200, 5, 0.1]);
  assert.equal(markAt([], 200), null);
});

test("session breaks land on the first bar of each new day", () => {
  const dayOf = (ts) => (ts < 100 ? "d1" : ts < 200 ? "d2" : "d3");
  const points = [
    [0, 1],
    [50, 2],
    [100, 3],
    [150, 4],
    [200, 5],
  ];
  assert.deepEqual(sessionBreaks(points, dayOf), [2, 4]);
  assert.deepEqual(sessionBreaks(points, () => "same"), []);
});

test("the delta axis is symmetric about zero", () => {
  // Delta-neutral is the state a strangle is opened in; it should read as the
  // middle of the axis rather than as some arbitrary height.
  assert.deepEqual(deltaDomain([
    [1, 0, -0.4],
    [2, 0, 0.1],
  ]), { reach: 0.4 }, "the biggest swing below zero sets the reach");
});

test("a flat delta series is not magnified into noise", () => {
  const domain = deltaDomain([
    [1, 0, 0.001],
    [2, 0, -0.001],
  ]);
  assert.equal(domain.reach, 0.05, "the floor did not apply");
});

test("no marks means no delta axis", () => {
  assert.equal(deltaDomain([]), null);
  assert.equal(deltaDomain([[1, 5, null]]), null);
});

/* ------------------------------------------------------- delta, only when held
 *
 * `modelled_marks` reports delta as null on any bar holding nothing (before the
 * opening fill, and after a close goes flat), because on a SYMMETRIC axis 0.0
 * means delta-neutral, a real state, rather than absent. These pin the drawing
 * half of that: the line must BREAK across those bars rather than glide over them.
 */

test("the delta line breaks where the position was not held", () => {
  /* One polyline over a null stretch would run straight from the last real delta
     to the first one after it, drawing exposure across bars that had none. */
  const geo = geometry();
  const marks = [[1000, 0, 0.4], [2000, 0, null], [3000, 0, 0.2]];
  const segments = deltaSegments(marks, geo, (v) => v);
  assert.equal(segments.length, 2, "the gap did not split the line");
  assert.deepEqual(segments.map((s) => s.length), [1, 1]);
});

test("a continuous holding is one line, not one per bar", () => {
  const geo = geometry();
  const marks = [[1000, 0, 0.4], [2000, 0, 0.3], [3000, 0, 0.2]];
  const segments = deltaSegments(marks, geo, (v) => v);
  assert.equal(segments.length, 1);
  assert.equal(segments[0].length, 3);
});

test("leading and trailing flat bars contribute no segment", () => {
  // The two real shapes: context before entry, and every bar after a close.
  const geo = geometry();
  const marks = [[1000, 0, null], [2000, 0, 0.3], [3000, 0, null]];
  const segments = deltaSegments(marks, geo, (v) => v);
  assert.equal(segments.length, 1, "a flat edge became its own segment");
  assert.equal(segments[0].length, 1);
  assert.deepEqual(deltaSegments([[1000, 0, null]], geo, (v) => v), [],
                   "a series holding nothing drew a line anyway");
});

test("the y mapping is applied to the delta, not to the row", () => {
  const geo = geometry();
  const segments = deltaSegments([[2000, 0, 0.5]], geo, (v) => v * 100);
  assert.equal(segments[0][0][1], 50);
  assert.equal(segments[0][0][0], geo.at(2000).x, "x did not come from the bar");
});

test("a strike held to the end of the chart runs to the right edge", () => {
  const geo = geometry();
  const box = BOX;
  const open = strikeSpan({ strike: 100, frm: 2000, to: null }, geo, box);
  assert.equal(open.x2, box.left + box.width, "an open leg stopped short");
  assert.ok(open.x1 > box.left, "the segment should start at entry, not the edge");
});

test("a strike with no known entry spans the whole plot", () => {
  // The snapshot-only case: stopping where the data does would imply the
  // position did too.
  const span = strikeSpan({ strike: 700, frm: null, to: null }, geometry(), BOX);
  assert.equal(span.x1, BOX.left);
  assert.equal(span.x2, BOX.left + BOX.width);
});

test("a closed strike's segment ends at its buyback", () => {
  const geo = geometry();
  const span = strikeSpan({ strike: 100, frm: 1000, to: 2000 }, geo, BOX);
  assert.equal(span.x1, geo.xs[0]);
  assert.equal(span.x2, geo.xs[1]);
  assert.ok(span.x2 < BOX.left + BOX.width, "it should not reach the right edge");
});

test("band edges pair upper with lower at the same x", () => {
  const band = [
    [1000, 90, 110],
    [2000, 95, 125],
  ];
  const geo = geometry(PRICE, [], band);
  const [{ upper, lower }] = bandSegments(band, geo);
  assert.equal(upper.length, 2);
  assert.equal(lower.length, 2);
  assert.equal(upper[0][0], lower[0][0], "the two edges drifted apart in x");
  assert.ok(upper[0][1] < lower[0][1], "the upper edge is not above the lower");
});

test("a missing band at a price bar makes two separate envelopes", () => {
  const band = [[1000, 95, 105], [3000, 96, 114]];
  const runs = bandSegments(band, geometry());
  assert.deepEqual(runs.map(r => r.upper.length), [1, 1]);
  assert.equal(runs[1].lower[0][0], geometry().xs[2]);
});

test("a card seeks to the frame it lights at, and its dot is drawn by then", () => {
  /* The three readings of one event have to land on one frame: the card the
     strip lights (lastReachedEvent), the frame a click on it seeks to (its `bar`,
     the first close at or after it, as the server names it), and the dot the
     reveal clip uncovers. A card seeking to the bar BEFORE its close lands on a
     frame where the card is dark and the dot still hidden while the P&L beside
     them already counts the fill. */
  const geo = geometry();
  const state = { points: PRICE, marks: [], xs: geo.xs };
  for (const [ts, bar] of [[500, 0], [1000, 0], [1100, 1], [1900, 1], [2000, 1], [2400, 2], [3000, 2]]) {
    const frame = frameAt(state, bar);
    assert.equal(lastReachedEvent([{ ts, bar }], frame.index), 0,
                     `the card for ${ts} is dark on the frame it seeks to`);
    assert.ok(geo.at(ts).x <= frame.revealWidth,
              `the dot for ${ts} is hidden on the frame its card seeks to`);
    if (bar > 0) {
      assert.equal(lastReachedEvent([{ ts, bar }], bar - 1), -1,
                       `the card for ${ts} was already lit a frame earlier`);
    }
  }
});

test("an event is reached only once the replay reaches its bar", () => {
  const events = [{ ts: 1500, bar: 1 }, { ts: 2500, bar: 2 }];
  assert.equal(lastReachedEvent(events, 0), -1, "an event leaked early");
  assert.equal(lastReachedEvent(events, 1), 0);
  assert.equal(lastReachedEvent(events, 2), 1);
});

test("a reached card and its fill dot agree at every frame", () => {
  /* The property that matters, not just the arithmetic: cards are revealed by
     timestamp while dots are clipped by pixel width, so the two could disagree
     and have the panel contradict itself mid-scrub. */
  const geo = geometry();
  const fillTs = 1900;
  for (let i = 0; i < PRICE.length; i++) {
    const frame = frameAt({ points: PRICE, marks: [], xs: geo.xs }, i);
    const carded = lastReachedEvent([{ ts: fillTs, bar: 1 }], frame.index) >= 0;
    const dotted = geo.at(fillTs).x <= frame.revealWidth;
    assert.equal(carded, dotted, `card and dot disagree at bar ${i}`);
  }
});

/* ------------------------------------------------------------------ smoothing
 *
 * Playback advances by a FRACTION of a bar per animation frame, so the marker
 * glides between data points and frameAt takes fractional positions. The line
 * these tests defend is which outputs may follow that fraction. Geometry
 * may; values may not, because a price between two closes is a price the option
 * never traded at and a P&L between two marks is one markAt exists to refuse.
 */

test("x interpolates linearly between neighbouring bars", () => {
  const xs = [0, 10, 20];
  assert.equal(xAtPosition(xs, 0), 0);
  assert.equal(xAtPosition(xs, 1), 10);
  assert.equal(xAtPosition(xs, 0.5), 5);
  assert.equal(xAtPosition(xs, 1.25), 12.5);
  assert.equal(xAtPosition(xs, 2), 20);
});

test("the marker glides but the readout does not lie", () => {
  const geo = geometry();
  const state = { points: PRICE, marks: [], xs: geo.xs };
  const half = frameAt(state, 0.5);
  const zero = frameAt(state, 0);
  const one = frameAt(state, 1);

  // Geometry follows the fraction: strictly between the two bars.
  assert.ok(half.x > zero.x && half.x < one.x, "x did not interpolate");
  assert.ok(half.revealWidth > zero.revealWidth
            && half.revealWidth < one.revealWidth);

  // A close and its mark stay hidden until the cursor actually reaches it.
  assert.equal(half.price, zero.price);
  assert.equal(half.ts, zero.ts);
  assert.equal(frameAt(state, 0.999).index, 0);
  const low = frameAt(state, 0.4);
  assert.equal(low.price, zero.price);
  assert.equal(low.ts, zero.ts);
  assert.ok(PRICE.some(([ts, px]) => ts === low.ts && px === low.price),
            "the frame reported a price no bar recorded");
});

test("the smooth trace passes through each close, stays inside each segment, and leaves session gaps straight", () => {
  const points = [8, 10, 10, 20, 11, 12, 2].map((price, i) => [1000*i, price]);
  const geo = geometry(points);
  const trace = priceTrace(points, geo, [4]);
  for (const [i, p] of points.entries()) assert.equal(trace.yAt(i), geo.yOf(p[1]));
  for (let i = 0; i < points.length - 1; i++) {
    const [a, b] = [trace.yAt(i), trace.yAt(i+1)];
    for (const t of [0.1, 0.25, 0.5, 0.75, 0.9]) {
      const y = trace.yAt(i+t);
      assert.ok(y >= Math.min(a,b)-1e-9 && y <= Math.max(a,b)+1e-9);
      if (i===3) assert.ok(Math.abs(y-(a+t*(b-a))) < 1e-9);
    }
  }
  assert.match(trace.path, /C/);
  assert.match(trace.path, /L/);
});

test("P&L and delta never interpolate", () => {
  // markAt is exact-or-null by design: "a neighbouring bar's P&L presented as
  // this bar's would be a quiet fabrication". A fractional position must not
  // become the loophole in that rule.
  const geo = geometry();
  const marks = [[1000, 10, 0.1], [2000, 20, 0.2], [3000, 30, 0.3]];
  const state = { points: PRICE, marks, xs: geo.xs };
  for (const at of [0, 0.25, 0.5, 0.75, 1, 1.5, 2]) {
    const frame = frameAt(state, at);
    const mark = marks.find((m) => m[0] === frame.ts);
    assert.ok(mark, `no mark for ts ${frame.ts}`);
    assert.equal(frame.pnl, mark[1]);
    assert.equal(frame.delta, mark[2]);
  }
});

/* ------------------------------------------------------------- pausing & pace
 *
 * Two rules about PLAYBACK rather than about drawing. Both are arithmetic, so
 * they live here: "which bar must playback stop on" and "how fast should it go"
 * are decisions a test can pin, unlike whether a card looks right.
 */

test("playback halts on a frame where the event it halts for is lit", () => {
  /* The overlay raised at a stop describes the event, and the strip below it has
     to agree: a halt one bar short of the close that holds the fill parks the
     chart on a frame whose card is still dark. */
  const events = [{ ts: 1500, bar: 1 }, { ts: 2500, bar: 2 }];
  let at = -1;
  for (const ts of [1500, 2500]) {
    at = nextStop(events, at);
    assert.equal(events[lastReachedEvent(events, at)].ts, ts,
              `halted on bar ${at}, where the event at ${ts} is not reached`);
  }
});

test("a stop is exclusive of where playback already stands", () => {
  /* The property that makes play resumable: were `from` inclusive, pressing
     play while parked on an event would re-stop on that same event forever. */
  const events = [{ ts: 2000, bar: 1 }];
  const at = nextStop(events, -1);
  assert.equal(at, 1);
  assert.equal(nextStop(events, at), null,
               "playback would be trapped on its own stop");
});

test("no event ahead means run to the end", () => {
  assert.equal(nextStop([], 0), null);
  assert.equal(nextStop([{ ts: 1000, bar: 0 }], 2), null);
});

test("the earliest event ahead wins, whatever order they arrive in", () => {
  const events = [{ ts: 3000, bar: 2 }, { ts: 1000, bar: 0 }, { ts: 2000, bar: 1 }];
  assert.equal(nextStop(events, -1), 0);
});

test("every replay takes the same wall-clock, whatever its length", () => {
  /* A fixed ms-per-bar makes "1x" a different promise per trade, so a 24-bar
     strangle finishes while a 461-bar LEAP crawls. What should be constant is
     the DURATION, so the pace has to follow the length. */
  const spanOf = (rate, length) => (length - 1) / rate;      /* ms to traverse */
  const short = barsPerMs(24, 20, 1);
  const leap = barsPerMs(461, 20, 1);
  assert.ok(Math.abs(spanOf(short, 24) - spanOf(leap, 461)) < 1e-6,
            "a longer replay took longer at the same setting");
  assert.ok(Math.abs(spanOf(short, 24) - 20000) < 1e-6, "1x was not 20s");
});

test("the speed multiplier divides the duration", () => {
  const base = barsPerMs(50, 20, 1);
  assert.ok(Math.abs(barsPerMs(50, 20, 4) - base * 4) < 1e-9);
});

/* ---------------------------------------------------------------- what if I held? */

const ROW = (ts, pnl, source = "model") => [ts, pnl, source];

test("on one bar a rule reads the stop, then the target, then the clock", () => {
  /* A credit of 100: the target keeps half of it, the stop buys it back at twice
     it. The second bar's close is past both levels and the clock at once. */
  const levels = ruleLevels(100, { target: 50, stop: 2 });
  assert.deepEqual(levels, { basis: "credit", target: 50, stop: -100 });
  const both = [ROW(1, 0), ROW(2, -120, "close"), ROW(3, 60, "close")];
  assert.equal(ruleExit(both, { from: 1, levels, time: 2 }).why, "stop");
  const kept = [ROW(1, 0), ROW(2, 55, "close")];
  assert.equal(ruleExit(kept, { from: 1, levels, time: 2 }).why, "target");
  const quiet = [ROW(1, 0), ROW(2, 10, "close")];
  assert.deepEqual(ruleExit(quiet, { from: 1, levels, time: 2 }),
    { index: 1, ts: 2, pnl: 10, source: "close", why: "time" });
});

test("a rule fills at the first bar it is checked on, from the entry, at that bar's figure", () => {
  const levels = ruleLevels(100, { target: 50, stop: 2 });
  /* The entry's own bar is not a chance; daily reads only real closes, so the
     modelled bar past the target is passed over and the close after it fires. */
  const series = [ROW(1, 70, "close"), ROW(2, 52), ROW(3, 51, "close"), ROW(4, 90, "close")];
  assert.deepEqual(ruleExit(series, { from: 1, levels }),
    { index: 2, ts: 3, pnl: 51, source: "close", why: "target" });
  assert.equal(ruleExit(series, { from: 1, levels, check: "hourly" }).ts, 2);
});

test("a rule that never fires holds to the settlement, or to the last bar it may read", () => {
  const levels = ruleLevels(100, { target: 90, stop: 3 });
  const settles = [ROW(1, 0), ROW(2, 10, "close"), ROW(3, 20, "exact")];
  assert.equal(ruleExit(settles, { from: 1, levels }).why, "settled");
  const runs = [ROW(1, 0), ROW(2, 10, "close"), ROW(3, 20, "close")];
  assert.deepEqual(ruleExit(runs, { from: 1, levels, until: 2 }),
    { index: 1, ts: 2, pnl: 10, source: "close", why: "never" });
});

test("a debit's levels are the debit's own, since it has no credit to keep", () => {
  /* Paid 200: half again is the target, and a stop at 2 is the position worth half
     what was paid, a loss of 100. */
  assert.deepEqual(ruleLevels(-200, { target: 50, stop: 2 }),
    { basis: "debit", target: 100, stop: -100 });
  assert.equal(ruleLevels(null, { target: 50, stop: 2 }), null, "no premium, no levels");
  assert.equal(ruleLevels(100, { target: 50, stop: 1 }), null, "a stop at the credit itself");
});

test("a clock time names its minute of the session, and nothing outside it", () => {
  const open = 1_000_000;
  assert.equal(sessionClock(open, "15:00"), open + 330 * 60);
  assert.equal(sessionClock(open, " 9:30 "), open);
  for (const bad of ["9:00", "16:30", "15:75", "noon", ""]) assert.equal(sessionClock(open, bad), null, bad);
});

test("the horizons end at the sessions after the exit, and at the settlement once it settles", () => {
  const series = [ROW(10, 0), ROW(20, 1), ROW(30, 2), ROW(40, 3, "exact")];
  const settling = { odte: false, sessions: [20, 30, 40], settles: 40, series };
  assert.deepEqual(horizons(settling).map((h) => [h.key, h.end, h.settled]),
    [["1d", 20, false], ["3d", 40, false], ["1w", 40, true]]);
  /* Data that stops before a week, with no settlement, offers no week. */
  const short = { odte: false, sessions: [20], settles: null, series: series.slice(0, 2) };
  assert.deepEqual(horizons(short).map((h) => h.end), [20, null, null]);
  assert.deepEqual(horizons({ odte: true, sessions: [], settles: 40, series })
    .map((h) => [h.label, h.end]), [["to the close", 40]]);
});

test("the what-if's points follow the replay's, keep their indices and stop at the horizon", () => {
  const points = [[1, 100], [2, 101]];
  const whatif = { points: [[3, 99], [4, 98]] };
  assert.deepEqual(whatIfPoints(points, whatif, 3), [[1, 100], [2, 101], [3, 99]]);
  assert.deepEqual(whatIfPoints(points, whatif, null).length, 4);
});

test("Δ is none at the exit and exact only at the settlement", () => {
  const whatif = { realised: 41.35 };
  assert.deepEqual(deltaOf(whatif, ROW(1, 41.35)), { value: 0, exact: false });
  assert.deepEqual(deltaOf(whatif, ROW(2, -100.1, "exact")), { value: -141.45, exact: true });
});
