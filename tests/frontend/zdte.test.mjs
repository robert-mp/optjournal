import assert from "node:assert/strict";
import test from "node:test";

import {
  RAIL_PCTS,
  SIGMA_LABEL,
  VIX_DIVISOR,
  expectedMove,
  ladderRows,
  padReads,
  parseNumber,
  railScores,
  sanitizeLevel,
  scratchLines,
  scratchRead,
  strikeNear,
} from "../../src/optjournal/static/zdte.js";

/* The session the reference implementation was read on: its own screen, copied
   figure by figure, so this suite is a cross-check against a second program
   rather than against itself. Every column it prints is here: the strike, the
   distance in points, the percentage of the close that distance is, and the exact
   level the rail landed on before it was rounded to a listed strike. */
const SPX = 7706.03;
const VIX = 15.67;
/* The ladder as the tab opens it: the opening rails, puts first. */
const OPENING = { showAll: false, desc: false };
const REFERENCE = [
  { side: "put", strike: 7475, points: 231.03, pct: 3.00, exact: 7474.85 },
  { side: "put", strike: 7515, points: 191.03, pct: 2.48, exact: 7513.38 },
  { side: "put", strike: 7550, points: 156.03, pct: 2.02, exact: 7551.91 },
  { side: "put", strike: 7590, points: 116.03, pct: 1.51, exact: 7590.44 },
  { side: "put", strike: 7630, points: 76.03, pct: 0.99, exact: 7630.56 },
  { side: "", strike: SPX, points: 0, pct: 0, exact: SPX },
  { side: "call", strike: 7780, points: 73.97, pct: 0.96, exact: 7781.50 },
  { side: "call", strike: 7785, points: 78.97, pct: 1.02, exact: 7783.09 },
  { side: "call", strike: 7820, points: 113.97, pct: 1.48, exact: 7821.62 },
  { side: "call", strike: 7860, points: 153.97, pct: 2.00, exact: 7860.15 },
  { side: "call", strike: 7900, points: 193.97, pct: 2.52, exact: 7898.68 },
];

const shape = (row) => ({
  side: row.side,
  strike: row.strike,
  points: Number(row.points.toFixed(2)),
  pct: Number(row.pct.toFixed(2)),
  exact: Number(row.exact.toFixed(2)),
});

test("the opening ladder reproduces the reference implementation's own screen", () => {
  const { rows } = ladderRows(SPX, VIX, OPENING);
  assert.deepEqual(rows.map(shape), REFERENCE.map(shape));
});

test("descending sort reverses the same rows rather than rebuilding them", () => {
  const up = ladderRows(SPX, VIX, OPENING).rows;
  const down = ladderRows(SPX, VIX, { ...OPENING, desc: true }).rows;
  assert.deepEqual(down.map(shape), [...up].reverse().map(shape));
});

test("VIX de-annualises by 16, the desk divisor, not by sqrt(252)", () => {
  /* Both rows read from the reference implementation's own stored snapshots. A
     number 0.8% off is invisible in a band and still the wrong one beside a
     platform quoting the other convention. */
  for (const [spx, vix, pct, points] of [
    [7711.76, 15.25, 0.9531, 73.50],
    [7711.76, 14.43, 0.9019, 69.55],
  ]) {
    const move = expectedMove(spx, vix);
    assert.equal(Number(move.pct.toFixed(4)), pct);
    assert.equal(Number(move.points.toFixed(2)), points);
  }
  assert.equal(expectedMove(5000, 16).pct, 1, `VIX ${VIX_DIVISOR} is a 1% session`);
});

test("the 1σ rail is the row the opening view is measured from", () => {
  const { rows } = ladderRows(SPX, VIX, OPENING);
  const base = rows.filter((row) => row.base);
  assert.deepEqual(base.map((row) => row.strike), [7630, 7780], "one a side");
  /* Nothing shown on a side is nearer the money than that side's 1σ row. Stated
     against the ROW rather than against the expected move itself, because
     rounding to a listed strike pulls a rail inside by up to half a step: the 1σ
     lands at 75.47 points and its contract at 73.97. */
  for (const side of ["call", "put"]) {
    const mine = rows.filter((row) => row.side === side);
    const anchor = mine.find((row) => row.base);
    assert.ok(mine.every((row) => row.points >= anchor.points), side);
  }
});

test("show-all reveals every rail, including the ones inside the expected move", () => {
  /* A VIX of 32 puts the 1σ at 2%, so the 1% and 1.5% rails are inside it. The
     reference drops those permanently; here they are only collapsed. */
  const opening = ladderRows(5000, 32, OPENING);
  const all = ladderRows(5000, 32, { ...OPENING, showAll: true });
  const pcts = (rows) => rows.filter((row) => row.side === "call").map((row) => row.pct);
  assert.ok(Math.min(...pcts(opening.rows)) >= 2, "the opening view starts at the 1σ");
  assert.ok(Math.min(...pcts(all.rows)) < 1.1, "the 1% rail is recoverable");
  assert.equal(
    all.rows.filter((row) => !row.current).length,
    opening.rows.filter((row) => !row.current).length + opening.hidden,
    "the toggle offers exactly what it then shows",
  );
  assert.equal(all.hidden, 0, "nothing is left to offer once everything is shown");
});

test("hidden counts the rows a fuller view would add", () => {
  const { rows, hidden } = ladderRows(SPX, VIX, OPENING);
  /* Ten rails a side, less the put-side collision at 7630, less the ten shown. */
  assert.equal(rows.filter((row) => !row.current).length, 10);
  assert.equal(hidden, (RAIL_PCTS.length + 1) * 2 - 1 - 10);
});

test("a zero VIX is a flat ladder, not an absence", () => {
  /* VIX can legitimately be reported low, and zero means "no expected move",
     a real if never-seen reading rather than a missing feed. */
  const move = expectedMove(5000, 0);
  assert.equal(move.pct, 0);
  assert.equal(move.points, 0);
  const { rows } = ladderRows(5000, 0, OPENING);
  assert.deepEqual(
    rows.filter((row) => row.base).map((row) => row.strike),
    [5000, 5000],
    "both 1σ rails land on the money",
  );
});

test("an unusable reading is an absence, not a ladder of zero width", () => {
  for (const [spx, vix] of [
    [null, 16],       // no index close fetched yet
    [5000, null],     // no VIX fetched yet
    ["", 16],         // the field was cleared
    ["7.", ""],       // both mid-edit
    [0, 16],          // a bad index row
    [-1, 16],         // a bad index row
    [5000, -1],       // an impossible VIX
  ]) {
    assert.deepEqual(ladderRows(spx, vix, OPENING), { rows: [], hidden: 0 }, `${spx} / ${vix}`);
    assert.equal(expectedMove(spx, vix), null, `${spx} / ${vix}`);
  }
});

test("a half-typed number is null rather than NaN", () => {
  assert.equal(parseNumber("."), null);
  assert.equal(parseNumber(""), null);
  assert.equal(parseNumber(null), null);
  assert.equal(parseNumber("7706.03"), 7706.03);
  assert.equal(parseNumber(" 15.67 "), 15.67);
  assert.equal(parseNumber(7706.03), 7706.03);
});

/* An index level groups its thousands; a VIX never does. */
const GROUPED = { grouped: true };
const UNGROUPED = { grouped: false };

test("the input mask keeps digits and one decimal point", () => {
  assert.equal(sanitizeLevel("7706.03", GROUPED), "7706.03");
  assert.equal(sanitizeLevel("7,706.03", GROUPED), "7706.03");
  assert.equal(sanitizeLevel("77o6..0.3", GROUPED), "776.03", "the FIRST dot survives");
  assert.equal(sanitizeLevel("-15.67", UNGROUPED), "15.67");
  assert.equal(sanitizeLevel(null, UNGROUPED), "");
});

test("the mask has no default reading of a group of three", () => {
  // 18.250 is a VIX of 18.25 and an index level of 18250; the field must say.
  assert.throws(() => sanitizeLevel("18.250"), TypeError);
  assert.equal(sanitizeLevel("18.250", UNGROUPED), "18.250");
  assert.equal(sanitizeLevel("18.250", GROUPED), "18250");
});

test("a decimal comma is a decimal point, and a thousands separator is dropped", () => {
  /* The mask runs on every keystroke and rewrites the field, so each reading is
     checked pasted whole and typed one character at a time. */
  const typed = (text, mode) => [...text].reduce((field, ch) => sanitizeLevel(field + ch, mode), "");
  const reads = (modes, cases) => {
    for (const mode of modes) {
      const name = mode.grouped ? "level" : "vix";
      for (const [text, level] of cases) {
        assert.equal(sanitizeLevel(text, mode), level, `${name}: pasted ${text}`);
        assert.equal(typed(text, mode), level, `${name}: typed ${text}`);
      }
    }
  };
  reads([UNGROUPED], [
    ["18.250", "18.250"],
    ["9.125", "9.125"],
    ["18,25", "18.25"],
  ]);
  reads([GROUPED], [
    ["7,780", "7780"],
    ["7.780", "7780"],
    ["7,706", "7706"],
  ]);
  reads([GROUPED, UNGROUPED], [
    ["18,5", "18.5"],
    ["7706,03", "7706.03"],
    ["7.706,03", "7706.03"],
    ["7,706.03", "7706.03"],
    ["1.234.567,89", "1234567.89"],
    ["1,234,567.89", "1234567.89"],
    ["7706.03.", "7706.03"],
    ["7,780.5", "7780.5"],
    ["7780,5", "7780.5"],
    ["7780.125", "7780.125"],
    ["7706.030", "7706.030"],
  ]);
  /* Pasted only: typed, "1,234" is already 1234 when ",567" arrives, and
     "1234,567" reads as three decimals, like "7780.125". */
  assert.equal(sanitizeLevel("1,234,567", GROUPED), "1234567");
  /* A VIX typed as 18,5 is a 1.16% move, not 11.56%. */
  assert.equal(expectedMove(SPX, sanitizeLevel("18,5", UNGROUPED)).pct.toFixed(2), "1.16");
  assert.equal(expectedMove(SPX, sanitizeLevel("18.250", UNGROUPED)).pct.toFixed(2), "1.14");
  assert.equal(strikeNear(sanitizeLevel("7,780", GROUPED), "call"), 7780);
});

test("a level resolves to the listed strike nearest it", () => {
  assert.equal(strikeNear(7781.5009), 7780);
  assert.equal(strikeNear(7783.09), 7785);
  assert.equal(strikeNear("7630.56"), 7630);
  assert.equal(strikeNear(""), null);
});

test("a level exactly between two strikes resolves AWAY from the money on both sides", () => {
  /* Math.round sends a half up whatever the side, which is away from the money
     for a call and TOWARD it for a put: on a 7100 close the 2.5% rails land on
     7277.5 and 6922.5, and a put rail rounded that way names the nearer, riskier
     6925. */
  assert.equal(strikeNear(7277.5, "call"), 7280);
  assert.equal(strikeNear(6922.5, "put"), 6920);
  assert.equal(strikeNear(6922.4, "put"), 6920, "no tie, no preference");
  assert.equal(strikeNear(6923.6, "put"), 6925);
  const { rows } = ladderRows("7100", "16", { ...OPENING, showAll: true });
  const rail = (side) => rows.find((row) => row.side === side && row.exact % 5 === 2.5);
  assert.equal(rail("call").strike, 7280);
  assert.equal(rail("put").strike, 6920);
});

test("an in-the-money tie names the pad's strike, the one the ladder marks", () => {
  /* A call typed below the market (or a put above it) exactly between two
     strikes. Rounded by where the level sits on the pad and by the pad on the
     ladder, the pad would say 7630 while the ladder marked 7635. */
  assert.equal(scratchRead(SPX, 7632.5, "call").strike, strikeNear(7632.5, "call"));
  assert.equal(scratchRead(SPX, 7632.5, "call").strike, 7635);
  assert.equal(scratchRead(SPX, 7782.5, "put").strike, 7780);
});

test("a scratch level is measured from the close, and says which side it is", () => {
  const call = scratchRead(SPX, "7781", "call");
  assert.equal(Number(call.points.toFixed(2)), 74.97);
  assert.equal(Number(call.pct.toFixed(2)), 0.97);
  assert.equal(call.strike, 7780);
  assert.equal(call.side, "above");
  const put = scratchRead(SPX, 7630, "put");
  assert.equal(put.side, "below");
  assert.equal(put.strike, 7630);
  assert.equal(scratchRead(SPX, SPX, "call").side, "at");
  assert.equal(scratchRead(SPX, "", "call"), null, "an empty pad reads nothing");
  assert.equal(scratchRead(SPX, 0, "put"), null, "and neither does a zero");
  assert.equal(scratchRead(null, 7780, "call"), null);
});

test("a pad reads its level the same way on the tab and in the companion", () => {
  assert.deepEqual(padReads(scratchRead(SPX, "7781", "call")), [
    ["Points from SPX", "74.97"],
    ["Percent from SPX", "0.97%"],
    ["Closest $5 strike", "7780"],
  ]);
  assert.deepEqual(padReads(null).map(([, text]) => text), ["—", "—", "—"],
    "an empty pad keeps its three cells, so the window does not change height");
});

test("a sold level marks the row it is, or the edge it falls past", () => {
  const { rows } = ladderRows(SPX, VIX, OPENING);
  const edge = (call, put) => scratchLines(rows, call, put)
    .map((line, index) => ({ index, ...line }))
    .filter((line) => line.call || line.put);

  /* A level that IS a shown strike marks that row. */
  assert.deepEqual(edge(7780, null), [{ index: 6, call: "on", put: "" }]);
  assert.deepEqual(edge(null, 7550), [{ index: 2, call: "", put: "on" }]);

  /* Between two shown strikes: the line goes on the edge facing the level. 7800
     sits between 7785 (index 7) and 7820 (index 8). */
  assert.deepEqual(edge(7800, null), [{ index: 7, call: "bottom", put: "" }]);

  /* Inside the expected move, where no rail is shown: the line lands between the
     innermost strike on that side and the current level. */
  assert.deepEqual(edge(7750, null), [{ index: 6, call: "top", put: "" }]);
  assert.deepEqual(edge(null, 7680), [{ index: 4, call: "", put: "bottom" }]);

  /* Past the end of the ladder: the far edge of the last row shown. */
  assert.deepEqual(edge(8200, null), [{ index: 10, call: "bottom", put: "" }]);
  assert.deepEqual(edge(null, 7100), [{ index: 0, call: "", put: "top" }]);

  /* Both pads at once, each on its own side. */
  assert.deepEqual(edge(7780, 7630), [
    { index: 4, call: "", put: "on" },
    { index: 6, call: "on", put: "" },
  ]);
});

test("an in-the-money level is drawn on its own side of the market", () => {
  /* A call typed at 7650 is BELOW a 7706.03 market: the line belongs between the
     innermost put and the current level, where 7650 actually sits. Searching only
     the call rows would draw it on the top edge of the 7780 call, above the
     market. */
  const up = ladderRows(SPX, VIX, OPENING).rows;
  const marked = (rows, call, put) => scratchLines(rows, call, put)
    .map((line, index) => ({ index, strike: rows[index].strike, ...line }))
    .filter((line) => line.call || line.put);
  assert.deepEqual(marked(up, 7650, null), [{ index: 4, strike: 7630, call: "bottom", put: "" }]);
  assert.deepEqual(marked(up, null, 7760), [{ index: 6, strike: 7780, call: "", put: "top" }]);
  /* A level that IS a strike on the other side marks that strike. */
  assert.deepEqual(marked(up, 7630, null), [{ index: 4, strike: 7630, call: "on", put: "" }]);
  const down = ladderRows(SPX, VIX, { ...OPENING, desc: true }).rows;
  assert.deepEqual(marked(down, 7650, null), [{ index: 6, strike: 7630, call: "top", put: "" }]);
});

test("decorations survive a descending ladder and an empty one", () => {
  const down = ladderRows(SPX, VIX, { ...OPENING, desc: true }).rows;
  const lines = scratchLines(down, 7800, null);
  const marked = lines.findIndex((line) => line.call);
  assert.equal(down[marked].strike, 7785);
  assert.equal(lines[marked].call, "top", "further out is UP the list when descending");
  assert.deepEqual(scratchLines([], 7800, 7600), []);
  assert.deepEqual(
    scratchLines(ladderRows(SPX, VIX, OPENING).rows, null, null).filter((l) => l.call || l.put),
    [],
  );
});

/* ---- scoring the rails against sessions that have settled ------------------ */

/* Two sessions off one close, chosen so the 1σ holds on one and breaks on the
   other. VIX 16 makes the expected move exactly 1% (`16 / VIX_DIVISOR`), so the
   rails the outcome has to be read against are round numbers rather than
   arithmetic the reader has to redo. */
const HELD = { prev_close: 7600, vix: 16, close: 7650 };
const BROKE = { prev_close: 7600, vix: 16, close: 7700 };

const rateOf = (rails, label) =>
  rails.find((rail) => rail.label === label);

test("a rail is scored on whether the session moved further than it", () => {
  const rails = railScores([HELD, BROKE]);
  /* 50 points on 7600 is 0.66%, inside the 1% expected move; 100 points is
     1.32%, outside it and outside the 1% rail, inside everything wider. */
  assert.deepEqual(rateOf(rails, SIGMA_LABEL),
    { label: SIGMA_LABEL, tested: 2, held: 1, rate: 0.5 });
  assert.deepEqual(rateOf(rails, "1%"),
    { label: "1%", tested: 2, held: 1, rate: 0.5 });
  assert.deepEqual(rateOf(rails, "1.5%"),
    { label: "1.5%", tested: 2, held: 2, rate: 1 });
  assert.equal(rateOf(rails, "5%").rate, 1, "a 5% rail survives both");
});

test("the 1σ is scored first, then the fixed ladder outward", () => {
  const rails = railScores([HELD]);
  assert.deepEqual(rails.map((rail) => rail.label),
    [SIGMA_LABEL, ...RAIL_PCTS.map((pct) => `${pct}%`)],
    "the expected move leads, because it is the row the ladder is measured from");
});

test("a close landing exactly on a rail is inside it", () => {
  /* A 2% move against a 2% rail, and against a 1σ the VIX puts in the same
     place: the rail is where the expected move ENDS, not where it starts. */
  const rails = railScores([
    { prev_close: 100, vix: 32, close: 102 },
  ]);
  assert.equal(rateOf(rails, SIGMA_LABEL).held, 1, "32 / 16 is a 2% move");
  assert.equal(rateOf(rails, "2%").held, 1);
  assert.equal(rateOf(rails, "1.5%").held, 0, "and the tighter rails still broke");
});

test("no history is an empty table rather than every rail failing", () => {
  assert.deepEqual(railScores([]), []);
});

test("a zero VIX scores a band nothing can land inside unless nothing moved", () => {
  /* Consistent with the ladder, which treats a zero VIX as the real if never-seen
     reading "no expected move" rather than as an absence. */
  const flat = railScores([
    { prev_close: 7600, vix: 0, close: 7600 },
  ]);
  assert.equal(rateOf(flat, SIGMA_LABEL).held, 1, "it did not move");
  const moved = railScores([
    { prev_close: 7600, vix: 0, close: 7601 },
  ]);
  assert.equal(rateOf(moved, SIGMA_LABEL).held, 0);
  assert.equal(rateOf(moved, "1%").held, 1, "the fixed rails are unaffected");
});
