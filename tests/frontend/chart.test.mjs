/* Unit tests for the geometry every page chart shares, run by `node --test`. */

import assert from "node:assert/strict";
import test from "node:test";

import { domain, niceTicks, scales, tickDigits } from "../../src/optjournal/static/chart.js";
import { lineFrame } from "../../src/optjournal/static/components.js";
import { S } from "../../src/optjournal/static/state.js";

/* ---------------------------------------------------------------- domain */

test("the domain covers every value with its padding either side", () => {
  const { lo, hi, span } = domain([100, 110, 105], 0.07);
  assert.ok(Math.abs(lo - 99.3) < 1e-9 && Math.abs(hi - 110.7) < 1e-9, `${lo}..${hi}`);
  assert.ok(Math.abs(span - (hi - lo)) < 1e-9);
});

test("a flat series is one unit either side, then padded like any other", () => {
  // A month of opening fills only: every running total is zero. Two units of
  // range keep niceTicks on whole steps ([-1, 0, 1]). One unit each side with no
  // padding gives a half step and prints "−€1, −€1, €0, €1, €1".
  const flat = domain([0, 0, 0], 0.12);
  assert.ok(Math.abs(flat.lo - -1.24) < 1e-9 && Math.abs(flat.hi - 1.24) < 1e-9);
  assert.ok(flat.span > 0);
  assert.deepEqual(niceTicks(flat.lo, flat.hi), [-1, 0, 1]);
  const price = domain([50, 50], 0.07);
  assert.ok(price.lo < 50 && price.hi > 50 && (price.lo + price.hi) / 2 === 50);
});

/* ---------------------------------------------------------------- scales */

// The money charts' plot area: 1400 by 230 less their margins.
const BOX = { left: 76, top: 16, width: 1306, height: 186 };

test("x is ordinal and spans the plot, first point to last", () => {
  const { xAt } = scales(3, { lo: 0, span: 10 }, BOX);
  assert.equal(xAt(0), 76);
  assert.equal(xAt(1), 76 + 653);
  assert.equal(xAt(2), 76 + 1306);
});

test("a single point sits in the middle of the plot", () => {
  assert.equal(scales(1, { lo: 0, span: 10 }, BOX).xAt(0), 76 + 653);
});

test("y is inverted: the domain's top is the plot's top", () => {
  const { yOf } = scales(2, { lo: -40, span: 400 }, BOX);
  assert.equal(yOf(-40), 16 + 186);
  assert.equal(yOf(360), 16);
  assert.ok(yOf(200) < yOf(100), "a higher value sits lower on screen");
});

/* ---------------------------------------------------------------- niceTicks
   An axis labelled at the data's own padded extremes gives a reader
   "€1,626 / €726 / −€174", three numbers nobody chose, all of which move on every
   fill. */

test("every tick is a round multiple a person would say out loud", () => {
  // A real performance chart's domain, and the demo journal's.
  assert.deepEqual(niceTicks(-174, 1626), [0, 500, 1000, 1500]);
  assert.deepEqual(niceTicks(-443, 4138), [0, 2000, 4000]);
  assert.deepEqual(niceTicks(0, 37), [0, 10, 20, 30]);
});

test("ticks stay inside the domain, so none is drawn off the plot", () => {
  // The domain is deliberately NOT extended to whole steps: rounding
  // [-174, 1626] out to [-500, 2000] would leave the series using 69% of the
  // card's height and read as a smaller move than happened.
  for (const [lo, hi] of [[-174, 1626], [-820, -12], [-0.4, 2.1], [3, 9]]) {
    for (const t of niceTicks(lo, hi)) {
      assert.ok(t >= lo && t <= hi, `${t} outside ${lo}..${hi}`);
    }
  }
});

test("an all-negative range is labelled without inventing a positive tick", () => {
  const got = niceTicks(-820, -12);
  assert.ok(got.length > 0, "a losing account still needs an axis");
  assert.ok(got.every((t) => t <= 0));
});

test("an end tick is kept when float error puts it a hair outside the domain", () => {
  // 3 * 0.1 is 0.30000000000000004 and 1.1 / 0.1 is 11.000000000000002, so a
  // naive comparison drops the ticks AT each end of these domains.
  assert.deepEqual(niceTicks(0, 0.3), [0, 0.1, 0.2, 0.3]);
  assert.deepEqual(niceTicks(1.1, 1.5), [1.1, 1.2, 1.3, 1.4, 1.5]);
  assert.deepEqual(niceTicks(-0.3, 0), [-0.3, -0.2, -0.1, 0]);
});

test("the tick count stays near the target across six orders of magnitude", () => {
  // A round step is worth little if it yields one tick on one chart and eleven on
  // the next; the axis has to look like the same axis at every scale.
  for (const hi of [1, 10, 100, 1000, 10000, 100000, 1e6]) {
    const n = niceTicks(0, hi).length;
    assert.ok(n >= 2 && n <= 7, `${n} ticks for 0..${hi}`);
  }
});

test("a tick prints to the decimals its step needs, and no more", () => {
  assert.equal(tickDigits(niceTicks(-174, 1626)), 0);
  assert.equal(tickDigits(niceTicks(99.96, 100.64)), 1, "a 0.2 step");
  assert.equal(tickDigits(niceTicks(0, 1)), 2, "a 0.25 step");
});

test("a chart frame is no wider than its viewBox, by its own width", () => {
  S.state = { fx: { base: "EUR", quotes: [] } };
  const { svg } = lineFrame(["2026-10-01", "2026-10-02"], [1, 2], 0.1, "Cumulative P&L");
  const [, width, box] = svg("").match(/<svg class="chart" width="(\d+)" viewBox="0 0 (\d+) /);
  assert.equal(width, box, "the chart may scale above 1:1 on a wide card");
});

test("a money axis over a narrow range prints as many decimals as its ticks carry", () => {
  S.state = { fx: { base: "EUR", quotes: [] } };
  const { svg } = lineFrame(["2026-10-01", "2026-10-02"], [0.4, 1.4, 0], 0.12, "Cumulative P&L");
  const labels = [...svg("").matchAll(/text-anchor="end">(€[^<]*)</g)]
    .map((m) => m[1]);
  assert.deepEqual(labels, ["€0.0", "€0.5", "€1.0", "€1.5"]);
});
