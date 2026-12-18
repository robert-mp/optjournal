/* Replay chart maths: pure functions over plain data, no DOM and no globals.
 *
 * This file exists to be TESTED. A rendered panel shows a wrong string, but a
 * wrong scale renders perfectly and is simply untrue, and whether scrubbing to
 * bar 7 selects bar 7 is arithmetic. Arithmetic wants unit tests, so it lives
 * here and replay-view.js keeps only the markup that wraps it.
 *
 * A function belongs here if it takes data and returns data. The moment it
 * touches document, an element id, or S, it belongs in replay-view.js. That
 * boundary is what makes this file importable by `node --test` without a browser
 * or a DOM shim.
 */

import { domain, scales } from "./chart.js";

/* An empty or single-point series has no shape to draw and no scale to derive.
 * Two points is the minimum that can express a direction. */
export const MIN_POINTS = 2;

/** Vertical domain covering the price path, the strikes, AND the band.
 *
 * The strikes have to be inside it: a strike is the level the whole chart exists
 * to compare against, so a far-OTM one clipped off-canvas would leave a price
 * line and no answer to "how close did it get", which is the question the panel
 * is for.
 */
export function domainOf(points, strikes, band) {
  const values = points.map((p) => p[1]);
  for (const strike of strikes) values.push(strike.strike);
  for (const row of band) values.push(row[1], row[2]);
  return domain(values, 0.07);
}

/** Geometry for one panel: the two scales (`chart.scales`, so x is ordinal) plus
 * a wall-clock lookup. */
export function plotGeometry(points, strikes, band, box) {
  const { lo, hi, span } = domainOf(points, strikes, band);
  const last = points.length - 1;
  const { xAt, yOf } = scales(points.length, { lo, span }, box);
  return {
    lo,
    hi,
    span,
    yOf,
    xs: points.map((_, i) => xAt(i)),
    /* A wall-clock instant onto the ordinal axis: find the bar interval it falls
     * in and interpolate across it. Nearest-bar rounding would drop a fill onto
     * the hour mark, which on a daily chart moves an entry by half a session. */
    at(ts) {
      if (ts == null) return null;
      if (ts <= points[0][0]) return { x: xAt(0), y: yOf(points[0][1]) };
      if (ts >= points[last][0]) return { x: xAt(last), y: yOf(points[last][1]) };
      for (let i = 1; i <= last; i++) {
        if (points[i][0] >= ts) {
          const room = points[i][0] - points[i - 1][0];
          const f = (ts - points[i - 1][0]) / room;
          return {
            x: xAt(i - 1) + f * (xAt(i) - xAt(i - 1)),
            y: yOf(points[i - 1][1] + f * (points[i][1] - points[i - 1][1])),
          };
        }
      }
    },
  };
}

/** Linear x for a fractional position between two bars.
 *
 * Only the GEOMETRY is interpolated. The x axis is ordinal -- bars are evenly
 * spaced by index, not by clock -- so a straight line between neighbouring xs is
 * exactly where the marker belongs, with no assumption about elapsed time. A
 * session gap is one index step like any other, which is why the chart marks
 * breaks separately (sessionBreaks) rather than spacing them out.
 */
export function xAtPosition(xs, position) {
  const low = Math.floor(position);
  const high = Math.min(xs.length - 1, low + 1);
  return xs[low] + (xs[high] - xs[low]) * (position - low);
}

/** Everything the panel shows for one scrub position.
 *
 * `revealWidth` is the clip that HIDES the future: a replay you can see the end
 * of is not reviewing a decision, it is reading an outcome. The half-unit of
 * slack keeps the marker at the revealed edge rather than cutting it in half.
 *
 * `pnl` and `delta` come from the modelled marks, looked up by TIMESTAMP rather
 * than by shared index: the marks series is shorter than the bars whenever a
 * leading bar had no solvable vol, so index alignment would silently report an
 * earlier bar's P&L against a later bar's price.
 *
 * A FRACTIONAL `position` is accepted, and this is the line between smooth motion
 * and fabricated data. `x` and `revealWidth` interpolate, so the marker glides.
 * `index`, `ts`, `price`, `pnl` and `delta` snap to the NEAREST REAL BAR, so
 * every number the panel prints is one a bar actually recorded. Interpolating
 * those would contradict markAt directly, whose whole point is that a
 * neighbouring bar's P&L presented as this bar's is a quiet fabrication -- and a
 * price between two closes is a price the option never traded at.
 */
export function frameAt(state, position) {
  const { points, marks, xs } = state;
  const index = Math.round(position);
  const [ts, price] = points[index];
  const mark = markAt(marks, ts);
  const x = xAtPosition(xs, position);
  return {
    index,
    ts,
    price,
    x,
    revealWidth: x + 1.2,
    pnl: mark ? mark[1] : null,
    delta: mark ? mark[2] : null,
  };
}

/** The modelled mark for an exact bar timestamp, or null when there is none.
 *
 * Exact rather than nearest: a mark exists for a bar or it does not, and a
 * neighbouring bar's P&L presented as this bar's would be a quiet fabrication.
 * Points before the first solvable vol legitimately have none.
 */
export function markAt(marks, ts) {
  for (const row of marks) {
    if (row[0] === ts) return row;
    if (row[0] > ts) return null;
  }
  return null;
}

/** Indices where the ET calendar day changes, for the session rules.
 *
 * Takes the day-resolving function so this stays pure and testable: passing
 * dates in avoids depending on the host's Intl data inside a unit test.
 */
export function sessionBreaks(points, dayOf) {
  const breaks = [];
  for (let i = 1; i < points.length; i++) {
    if (dayOf(points[i][0]) !== dayOf(points[i - 1][0])) breaks.push(i);
  }
  return breaks;
}

/** How far the effective-delta axis reaches each side of zero, or null when there
 * is no delta to draw.
 *
 * Symmetric on purpose: delta-neutral is the state a strangle is opened in, and
 * it should read as the middle of the axis rather than as some arbitrary height.
 * The floor stops a genuinely flat series from being magnified into noise -- a
 * position that never moved off 0.001 should look flat, not dramatic.
 */
export function deltaDomain(marks) {
  const values = marks.map((m) => m[2]).filter((v) => Number.isFinite(v));
  if (!values.length) return null;
  const reach = Math.max(0.05, ...values.map(Math.abs));
  return { reach };
}

/** The delta line as SEGMENTS, split wherever the position was not held.
 *
 * A gap is the statement. `modelled_marks` reports delta as null before the
 * opening fill and after a close takes the position flat, because on a symmetric
 * axis 0.0 means delta-neutral rather than absent. One polyline over those bars
 * would draw a straight line from the last real delta to the first one after the
 * gap, inventing a smooth glide across a stretch holding nothing: the same
 * fabrication in line form that a 0.0 would be in number form.
 *
 * Returns a list of point lists, one per continuous holding period, so a contract
 * closed and later reopened draws two separate lines rather than one joined
 * across the flat. A single held bar yields a one-point segment: the caller draws
 * those as dots, since a polyline of one point renders nothing at all.
 */
export function deltaSegments(marks, geometry, yOf) {
  const segments = [];
  let run = [];
  for (const row of marks) {
    const value = row[2];
    if (!Number.isFinite(value)) {
      if (run.length) segments.push(run);
      run = [];
      continue;
    }
    run.push([geometry.at(row[0]).x, yOf(value)]);
  }
  if (run.length) segments.push(run);
  return segments;
}

/** Pixel span of a strike's holding period, clamped to the plot.
 *
 * A null start or end means "beyond this chart": still held, or an entry date we
 * do not have. Clamping to the edge is the honest rendering of both -- the line
 * runs to where the picture stops, rather than stopping where the data does and
 * implying the position did too.
 */
export function strikeSpan(strike, geometry, box) {
  const from = geometry.at(strike.frm);
  const to = geometry.at(strike.to);
  const x1 = from ? from.x : box.left;
  const x2 = to ? to.x : box.left + box.width;
  return { x1: Math.min(x1, x2), x2: Math.max(x1, x2) };
}

/** Upper and lower edges of the expected-move envelope, as point lists. */
export function bandEdges(band, geometry) {
  const upper = [];
  const lower = [];
  for (const row of band) {
    const spot = geometry.at(row[0]);
    upper.push([spot.x, geometry.yOf(row[2])]);
    lower.push([spot.x, geometry.yOf(row[1])]);
  }
  return { upper, lower };
}

/** Which event annotations the replay has reached at bar `index`.
 *
 * An event is reached at its own bar (`bar`, which the server sends: the first
 * whose close holds it), the frame a card seeks to and playback stops on. By bar
 * rather than by a pixel comparison, but agreeing with one: the fill dots are
 * clipped by the reveal edge, and an event inside a bar lies between the
 * previous point and this one, so its dot is revealed on the frame its card
 * lights.
 *
 * Returns the timestamps rather than the objects, so the caller can toggle
 * existing DOM by key instead of re-rendering cards on every scrub tick.
 */
export function reachedEvents(events, index) {
  return events.filter((e) => e.bar <= index).map((e) => e.ts);
}

/** The bar index playback must not advance past, given where it started.
 *
 * Playback STOPS at a decision rather than sliding through it. A roll is the
 * moment the trade changed shape, and the whole point of a replay is to sit at
 * that moment and read what it did. Sliding through at 4x, a card is lit for a
 * fraction of a second and the reader sees a strike move with no idea why.
 *
 * The bar an event stops on is its own (`bar`), the same one its card seeks to
 * and the first whose frame reveals its dot and lights its card, so the pause
 * lands exactly where the annotation is rather than a bar either side of it.
 *
 * `from` is EXCLUSIVE, which is what lets play resume: standing on a stop and
 * pressing play again looks past it to the next one instead of halting on the
 * spot forever. Returns null when no event lies ahead, meaning "run to the end".
 */
export function nextStop(events, from) {
  let best = null;
  for (const event of events) {
    if (event.bar <= from) continue;
    if (best === null || event.bar < best) best = event.bar;
  }
  return best;
}

/** Bars per millisecond, so a replay's LENGTH does not set its pace.
 *
 * A fixed milliseconds per bar would make one setting a different promise on
 * every trade: at the same pace a 461-bar LEAP takes 19x as long as a 24-bar
 * strangle. The reader's question is "watch this trade", not "watch a fixed slice
 * of each of its bars", so the duration is fixed and the pace follows.
 *
 * `secondsFor` is the wall-clock a whole replay should take at 1x; a speed
 * multiplier divides it. Two bars is the floor `MIN_POINTS` guarantees, so there
 * is always a bar to cross.
 */
export function barsPerMs(length, secondsFor, speed) {
  return (length - 1) / (secondsFor * 1000 / speed);
}

/* ---------------------------------------------------------------- what if I held?
 *
 * The hypothetical the server sends beside a closed card's replay
 * (`replay.WhatIfData`): `series` rows of [close, pnl, source] from the entry's
 * bar, anchored so the row at `exit_ts` is the realised figure. What is here is
 * the arithmetic the panel runs on a keystroke or a drag, so it is tested like
 * the rest of this file; the panel only draws it.
 */

/** The horizons a what-if offers, each with the last bar it runs to, or null
 * where the series does not reach it: +1d, +3d and +1w are the first, third and
 * fifth session after the exit's (`WhatIfData.sessions`), and a 0DTE has one, its
 * own session's close, the settlement.
 *
 * A horizon past the settlement is not offered as a later one: there is nothing
 * after a contract settles to hold, so a series that settles first ends every
 * horizon past it at the settlement, and says it did (`settled`). */
export function horizons(whatif) {
  if (whatif.odte) return [{ key: "close", label: "to the close", end: whatif.settles,
    settled: whatif.settles != null }];
  const last = whatif.series.at(-1)[0];
  return [["1d", "+1d", 0], ["3d", "+3d", 2], ["1w", "+1w", 4]].map(([key, label, n]) => {
    const end = whatif.sessions[n] ?? (whatif.settles ?? null);
    return { key, label, end: end != null && end <= last ? end : null,
      settled: whatif.sessions[n] == null && whatif.settles != null };
  });
}

/** The what-if's row at a bar's close, or null where it has none: before the
 * entry, or past the last bar it reads. Exact, like `markAt`, for its reason. */
export function whatIfAt(whatif, ts) {
  return whatif.series.find((row) => row[0] === ts) ?? null;
}

/** The chart's points with the what-if drawn: the replay's own, then the
 * underlying's bars past them that the what-if reads (`WhatIfData.points`), both
 * cut at `end`, the horizon's last bar. Every point the replay draws without the
 * what-if keeps its index, so a scrubber position means the same bar either way. */
export function whatIfPoints(points, whatif, end) {
  return points.concat(whatif.points).filter((p) => end == null || p[0] <= end);
}

/** Δ from what you took to a what-if figure, and how sure it is: `exact` only when
 * the figure is the settlement, which is a fact. A difference under half a cent is
 * none, which a sum of rounded cents leaves behind. */
export function deltaOf(whatif, row) {
  const d = Math.round((row[1] - whatif.realised) * 100) / 100;
  return { value: Math.abs(d) < 0.005 ? 0 : d, exact: row[2] === "exact" };
}

/** An exit rule's levels as P&L, from the premium the position opened for
 * (`WhatIfData.premium`), or null with no premium to measure against.
 *
 * A credit is the most a seller can keep, so the TARGET is `target` percent of it
 * kept, and the STOP is a buyback at `stop` times it: the position grown that many
 * times against you, a loss of `stop - 1` credits. A debit has no such ceiling, so
 * its levels are the debit paid's, mirrored: the target a gain of `target` percent
 * of the debit, and the stop the position worth the debit over `stop`, a loss of
 * `1 - 1/stop` of it. `basis` names which, for the panel to say. */
export function ruleLevels(premium, { target, stop }) {
  if (!premium || !Number.isFinite(target) || !Number.isFinite(stop) || stop <= 1) return null;
  const paid = Math.abs(premium);
  return premium > 0
    ? { basis: "credit", target: paid * target / 100, stop: -paid * (stop - 1) }
    : { basis: "debit", target: paid * target / 100, stop: -paid * (1 - 1 / stop) };
}

/** Where an exit rule applied from the entry would have closed the position, on
 * the what-if's own series: `{index, ts, pnl, source, why}`.
 *
 * Every row after the entry's is a chance to fire, checked as the reader asked:
 * `daily` checks only a bar the contracts closed a real daily close at (or the
 * settlement), and `hourly` every bar the model marks. On one bar the stop is
 * read first, then the target, then the time stop, so a bar that crosses both a
 * level and the clock says the level, and of two levels the loss: a bar's close is
 * one price, and a rule cannot know it touched the target first.
 *
 * The fill is the row's own figure, at the mark: no slippage, and the commission
 * the real trade paid, which every row but the settlement carries, rather than one
 * of the rule's own. A rule that never fires holds to the settlement, `settled`,
 * or to the last row it may read, `never`.
 *
 * `levels` is `ruleLevels`', `time` a stamp the time stop fires at or after (null
 * for none), and `until` the last bar the rule may read. */
export function ruleExit(series, { from, levels, time = null, check = "daily", until = Infinity }) {
  let last = -1;
  for (let i = 0; i < series.length; i++) {
    const [ts, pnl, source] = series[i];
    if (ts <= from) continue;
    if (ts > until) break;
    last = i;
    const checked = check === "hourly" || source === "close" || source === "exact";
    if (!checked) continue;
    const hit = (why) => ({ index: i, ts, pnl, source, why });
    if (levels && pnl <= levels.stop) return hit("stop");
    if (levels && pnl >= levels.target) return hit("target");
    if (time != null && ts >= time) return hit("time");
    if (source === "exact") return hit("settled");
  }
  if (last < 0) return null;
  const [ts, pnl, source] = series[last];
  return { index: last, ts, pnl, source, why: "never" };
}

/** A clock time on a session, "15:00", as the stamp it names, counted from that
 * session's 09:30 (`WhatIfData.session_open`): a session holds no change of
 * clocks, so the minutes since its open place it. Null for a time that is not a
 * time inside the session. */
export function sessionClock(open, text) {
  const m = /^\s*(\d{1,2})(?::(\d{2}))?\s*$/.exec(String(text ?? ""));
  if (!m) return null;
  const minutes = Number(m[1]) * 60 + Number(m[2] ?? 0);
  if (Number(m[2] ?? 0) > 59 || minutes < 9 * 60 + 30 || minutes > 16 * 60) return null;
  return open + (minutes - (9 * 60 + 30)) * 60;
}
