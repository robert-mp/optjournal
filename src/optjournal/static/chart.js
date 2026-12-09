/* What the page's line charts share: the vertical domain, the two
 * scales across a box, and round axis values, pure functions over plain numbers so
 * `node --test` checks the arithmetic that a rendered page draws perfectly whether
 * or not it is true. */

/** The vertical domain covering `values`, padded by `padFrac` of their range on
 * each side.
 *
 * A flat series has zero range, which would divide by zero and collapse every
 * point onto one line, so it is given one unit either side and then padded like
 * any other: drawn on the centre line, with the same proportion of room. */
export function domain(values, padFrac) {
  let low = Math.min(...values);
  let high = Math.max(...values);
  if (low === high) {
    low -= 1;
    high += 1;
  }
  const pad = (high - low) * padFrac;
  return { lo: low - pad, hi: high + pad, span: high - low + 2 * pad };
}

/** x and y for `n` points across `box`, over the domain `dom`.
 *
 * x is ORDINAL -- the point's position, not elapsed time. Measured on this
 * journal's own TSLA trade, a linear time axis spent 80.9% of a replay's width on
 * hours the market was shut, and all five of its largest visual moves were
 * overnight or weekend gaps rather than anything that happened while trading. A
 * single point sits in the middle. y is inverted, so a higher value sits higher
 * on screen. */
export function scales(n, { lo, span }, { left, top, width, height }) {
  const last = n - 1;
  return {
    xAt: (i) => left + (last < 1 ? width / 2 : (i * width) / last),
    yOf: (v) => top + height - ((v - lo) * height) / span,
  };
}

/** Round axis values inside a domain: the "nice number" rule every charting
 * library uses.
 *
 * Labelling `[hi, (hi+lo)/2, lo]`, the data's own padded extremes, reads
 * "€1,626 / €726 / −€174": three numbers nobody chose, which change on every
 * fill, and none of them the one value that matters on a cumulative P&L chart:
 * zero.
 *
 * The step comes from {1, 2, 2.5, 5, 10} x 10^n, so a label is always a figure a
 * person would say out loud. Ticks are then the multiples of that step which fall
 * INSIDE the domain. The domain is NOT extended to whole steps, which is the
 * other common approach and costs real plot height here: rounding [-174, 1626]
 * out to [-500, 2000] would leave the series under three quarters of the card's
 * height and read as a smaller move than happened. So the line keeps the full
 * height and the labels are still round; the top gridline simply need not be
 * flush with the frame.
 *
 * Zero lands on a gridline whenever it is in range, which is free: it is a
 * multiple of every step.
 *
 * @param {number} lo domain minimum
 * @param {number} hi domain maximum
 * @returns {number[]} ascending round values within [lo, hi], about four
 */
export function niceTicks(lo, hi) {
  const raw = (hi - lo) / 4;
  const mag = 10 ** Math.floor(Math.log10(raw));
  // The first multiple that covers `raw`. 2.5 is in the list because a 250 step
  // is a figure people read fluently and a 200 or 300 step is not.
  const step = [1, 2, 2.5, 5, 10].find((m) => raw <= m * mag) * mag;
  const out = [];
  // Both ends compared with a billionth of a step to spare, because the division
  // and the product each carry float error: 3 * 0.1 is 0.30000000000000004, so
  // `niceTicks(0, 0.3)` would drop its top tick, and 1.1 / 0.1 is
  // 11.000000000000002, which `ceil` would take past the bottom one.
  const slack = 1e-9;
  // `Math.round(v / step) * step` rather than accumulating `v += step`: adding a
  // float repeatedly drifts, and a tick at 1499.9999999999998 formats as a round
  // number while sitting a hair off its own gridline.
  for (let k = Math.ceil(lo / step - slack); k * step <= hi + step * slack; k += 1) {
    // `+ 0` normalises NEGATIVE ZERO. `Math.ceil(-174 / 500)` is -0, and -0 *
    // step stays -0, which `toLocaleString` renders with a minus sign: the axis
    // would label break-even "−€0".
    out.push(Math.round(k * step * 1e6) / 1e6 + 0);
  }
  return out;
}

/** The decimals that print each of `niceTicks`' values exactly: none on a whole
 * step, one on a step of 0.5 or 2.5, two on 0.25. Fewer would label two
 * gridlines alike, and more would pad a round number with zeros. */
export function tickDigits(ticks) {
  return Math.max(...ticks.map((t) => (String(t).split(".")[1] || "").length));
}

/* A legend's key: a run of the line it names, wearing that line's classes, so
   the rules that draw the line draw its key. A band is its fill between its two
   edges. */
export function legendKey(line,band=''){
  const run=y=>`<line class="${line}" x1="0" y1="${y}" x2="18" y2="${y}"/>`;
  return `<svg class="lkey" viewBox="0 0 18 8" aria-hidden="true">${
    band?`<rect class="${band}" width="18" height="8"/>${run(0.5)}${run(7.5)}`:run(4)}</svg>`;
}
