/* Unit tests for the watchlist's arithmetic, run by `node --test`.
 *
 * Driven from tests/test_frontend.py so one `pytest` covers both languages, the
 * same arrangement replay.test.mjs has. node:test and node:assert are builtins,
 * so this adds no dependency to a project whose point is having almost none.
 *
 * `shownPrice`'s edges are here: a quote with no usable previous close, and a
 * row with neither a quote nor bars. watch-view draws its two main branches.
 *
 * The gauge geometry is here because nothing ELSE can see it. A knob mapped
 * backwards, a clamp on the wrong domain or an arc computed against a diameter
 * are all well-formed drawings, so the rendered page contains no `undefined`, no
 * `NaN` and nothing a markup assertion can catch.
 */

import assert from "node:assert/strict";
import test from "node:test";

import {
  PRICE_TIERS,
  alertState,
  bxDirection,
  bxStrong,
  earningsSoon,
  histBars,
  meterKnob,
  priceTier,
  ringArc,
  ringPoint,
  shownPrice,
} from "../../src/optjournal/static/watch.js";

/* A row whose stored bars say one thing and whose quote says another, which is
   the situation the derivation exists for: the bars ended on Thursday and the
   quote is Friday's. */
const ROW = { symbol: "DELL", last: 480.0, change_1d: -0.16, change_5d: 2.4 };

test("a quote with no previous close falls back to the bars for the change", () => {
  // The price is still the quote, since it is dated and current, but the change it
  // would imply cannot be computed, so the bars' figure is the honest one.
  const { price, live, chg1 } = shownPrice(ROW, { price: 484.6, previous_close: null });
  assert.equal(price, 484.6);
  assert.equal(live, true);
  assert.equal(chg1, -0.16);
});

test("a previous close of zero is absent rather than a divisor", () => {
  // 0 is not a price. Dividing by it yields Infinity, which renders as a
  // well-formed-looking figure and is the defect shape this project hunts.
  const { chg1 } = shownPrice(ROW, { price: 484.6, previous_close: 0 });
  assert.equal(chg1, -0.16);
});

test("no quote and no bars is null, never zero", () => {
  // A symbol added a minute ago has stated no price. 0.00 in a price column and
  // +0.00% beside it would both be claims nothing measured.
  const bare = { symbol: "ZZZ", last: null, change_1d: null };
  assert.deepEqual(shownPrice(bare, null), { price: null, live: false, chg1: null });
});

test("a rising, a falling and a measured-flat delta are three states", () => {
  assert.equal(bxDirection(12.3), "up");
  assert.equal(bxDirection(-0.4), "down");
  assert.equal(bxDirection(0), "flat");
});

test("the window's own edges, and a date already past", () => {
  assert.equal(earningsSoon(0, 28), true, "reporting today is as near as it gets");
  assert.equal(earningsSoon(28, 28), true, "the threshold is inside the window");
  assert.equal(earningsSoon(29, 28), false);
  // A past date is not an upcoming report, and the date stands until the next one is
  // recorded, so it is kept rather than hidden, which would delete what was typed.
  assert.equal(earningsSoon(-1, 28), false);
});

/* The meter's real box, as the page draws it (`wmeterBox`), so these cases are
   checked against the geometry that actually ships. [-50, +50] is B-Xtrender's
   own domain by construction (an RSI minus 50), not a range measured off the
   visible rows, which is the property the clamp cases below defend. */
const BOX = { x: 6, w: 156, lo: -50, hi: 50 };

test("the meter's scale ends at the indicator's bounds and zero is the middle", () => {
  assert.equal(meterKnob(-50, BOX), 6);
  assert.equal(meterKnob(0, BOX), 84);
  assert.equal(meterKnob(50, BOX), 162);
});

test("a value past the bound is pinned to the end, never extrapolated", () => {
  // B-Xtrender cannot reach +/-80, so this is a wrong input rather than a wrong
  // reading, and a knob drawn 46 units off the end of its track would be a
  // drawing error rendered as data. Pinned, it reads "at the limit".
  assert.equal(meterKnob(80, BOX), meterKnob(50, BOX));
  assert.equal(meterKnob(-80, BOX), meterKnob(-50, BOX));
  assert.ok(meterKnob(80, BOX) <= BOX.x + BOX.w, "the knob left its own track");
});

test("an unmeasured reading places no knob at all", () => {
  // Not the left end: that is a position, and "-50" is the strongest reading the
  // meter can show. A symbol inside its warm-up window has no reading to place.
  assert.equal(meterKnob(null, BOX), null);
});

test("the ring's arc is a fraction of the CIRCUMFERENCE, not of the radius", () => {
  const r = 26;
  const c = 2 * Math.PI * r;
  assert.deepEqual(ringArc(0, r), { on: 0, off: c });
  const half = ringArc(50, r);
  assert.ok(Math.abs(half.on - c / 2) < 1e-9, `on was ${half.on}`);
  assert.ok(Math.abs(half.off - c / 2) < 1e-9, `off was ${half.off}`);
  const full = ringArc(100, r);
  assert.ok(Math.abs(full.on - c) < 1e-9, `on was ${full.on}`);
  assert.equal(full.off, 0);
});

test("a rank outside 0..100 is clamped rather than wrapped round the circle", () => {
  const r = 26;
  assert.deepEqual(ringArc(140, r), ringArc(100, r));
  assert.deepEqual(ringArc(-8, r), ringArc(0, r));
  assert.equal(ringArc(null, r), null);
});

test("the ring is measured clockwise from 12 o'clock", () => {
  const r = 26;
  const near = (got, want, why) =>
    assert.ok(Math.abs(got.x - want.x) < 1e-9 && Math.abs(got.y - want.y) < 1e-9,
      `${why}: got (${got.x}, ${got.y})`);
  // SVG y grows DOWNWARD, so the top of the circle is NEGATIVE y. Dropping that
  // minus returns points on the circle at the mirrored angle, so the threshold
  // tick would sit at 100 minus the threshold, a picture that disagrees with
  // the filter chips while looking entirely reasonable.
  near(ringPoint(0, r), { x: 0, y: -r }, "a quarter of nothing is not the top");
  near(ringPoint(0.25, r), { x: r, y: 0 }, "a quarter turn is not the right");
  near(ringPoint(0.5, r), { x: 0, y: r }, "a half turn is not the bottom");
  near(ringPoint(0.75, r), { x: -r, y: 0 }, "three quarters is not the left");
});

test("an alert is hit at or beyond either level, and needs a price to be hit", () => {
  assert.equal(alertState(100, null, null), null);
  assert.equal(alertState(100, 110, null), "set");
  assert.equal(alertState(110, 110, null), "hit");
  assert.equal(alertState(90, null, 90), "hit");
  assert.equal(alertState(95, 110, 90), "set");
  assert.equal(alertState(null, 110, 90), "set", "no price, no verdict");
});

test("price tiers are IAG's: up to 100, over 100 under 500, 500 and up", () => {
  assert.deepEqual(PRICE_TIERS, [100, 500]);
  assert.equal(priceTier(100), "1", "up to $100 includes 100");
  assert.equal(priceTier(100.01), "2");
  assert.equal(priceTier(499.99), "2");
  assert.equal(priceTier(500), "3", "$500 and up includes 500");
  assert.equal(priceTier(null), null);
  assert.equal(priceTier(0), null);
});

test("histogram bars stand on a centre line, cap at the box's limit, and only the newest can be strong", () => {
  const box = {w: 50, h: 20, gap: 2.5, cap: 40, min: 1, r: 1.5};
  /* Five 8-wide slots on the centre line y=10, the warm-up's kept empty, so the
     newest ends at the box's right edge: 10 rises 2.5, 20 rises 5, -40 is the
     cap's full 10 down and -60 is clamped to it, each corner rounded by 1.5. */
  assert.deepEqual(histBars([null, 10, 20, -40, -60], box), [
    {value: 10, strong: false, d: "M10.50 10V9.00Q10.50 7.50 12.00 7.50H17.00Q18.50 7.50 18.50 9.00V10Z"},
    {value: 20, strong: false, d: "M21.00 10V6.50Q21.00 5.00 22.50 5.00H27.50Q29.00 5.00 29.00 6.50V10Z"},
    {value: -40, strong: false,
      d: "M31.50 10V18.50Q31.50 20.00 33.00 20.00H38.00Q39.50 20.00 39.50 18.50V10Z"},
    {value: -60, strong: true,
      d: "M42.00 10V18.50Q42.00 20.00 43.50 20.00H48.50Q50.00 20.00 50.00 18.50V10Z"},
  ]);
  assert.deepEqual(histBars([0.1], box), [{value: 0.1, strong: false,
    d: "M0.00 10V10.00Q0.00 9.00 1.00 9.00H49.00Q50.00 9.00 50.00 10.00V10Z"}],
  "a tiny reading still draws a dash, its corners no taller than it");
});

test("strength is distance from zero growing, on either side", () => {
  assert.equal(bxStrong([10, 20]), true);
  assert.equal(bxStrong([20, 10]), false);
  assert.equal(bxStrong([-10, -20]), true, "falling further below zero is strong");
  assert.equal(bxStrong([-20, 5]), false);
  assert.equal(bxStrong([null, 5]), null, "one reading has nothing to compare");
  assert.equal(bxStrong([5, null, 9]), true, "a gap compares the two known readings");
});
