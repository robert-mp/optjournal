/* The 0DTE calculator's arithmetic: the strike ladder a same-day seller reads.
 *
 * One of the page's pure modules (`MODULES` in tests/test_frontend.py): plain
 * numbers in, plain data out, no DOM and no globals, so `node --test` runs
 * every figure on this tab. It lives in JavaScript rather than in Python because
 * the two inputs are TYPED. A seller checks the ladder against a moving tape and
 * overrides the close or the VIX by hand, so the numbers are recomputed on a
 * keystroke; a server round trip per character, or a second copy of these
 * formulas in the page, are the two worse answers. The payload carries only the
 * two readings the feed supplies, and this module is the one place that turns
 * them into levels.
 *
 * Nothing here is modelled in the pricing sense: every figure is the close times
 * a percentage. The percentages are either FIXED -- the 1% to 5% rails a 0DTE
 * desk quotes as habit -- or VIX read as exactly what it already is.
 *
 * WHY `VIX / 16`, AND NOT `VIX / sqrt(252)`. VIX is an annualised standard
 * deviation in percent, and volatility scales with the square root of time, so the
 * textbook one-session figure is `VIX / sqrt(252)` = `VIX / 15.87`. Desks quote
 * `VIX / 16` instead -- the same de-annualisation with the root rounded to a number
 * you can do in your head -- and that is the convention this journal follows,
 * because the figure's whole purpose is to be the one a seller is already looking
 * at. Checked against the reference implementation on two sessions: VIX 15.25
 * gives 0.9531% (16) not 0.9607% (sqrt 252), and 14.43 gives 0.9019% not 0.9090%,
 * both matching to four decimals on `/16`. The gap is ~0.8% of the figure, which
 * is invisible in a band and would still be the wrong number on a screen next to a
 * platform quoting the other one.
 *
 * The 1σ rail is a ONE-SIGMA move: about a 68% chance the close lands inside it,
 * which is the reading, not a guarantee, and the page says so.
 *
 * TWO NUMBERS PER ROW, AND THEY DISAGREE ON PURPOSE. `exact` is where the
 * percentage actually lands (7781.5009...), and `strike` is the listed contract
 * nearest it (7780). Every row therefore carries `points` and `pct` measured from
 * the STRIKE, not from the rail: what a seller is choosing between is strikes, so
 * "how far out is this contract" has to be answered about the thing that can be
 * sold. The 3% rail on a 7706.03 close reads 7475 at 2.998%, and printing 3.00%
 * against a strike that is not quite 3% away would be the small lie this avoids.
 *
 * ONE DEVIATION FROM THE REFERENCE, DELIBERATE. Its ladder starts at the 1σ and
 * works outward, and rails TIGHTER than the 1σ -- every rail under 2% on a
 * VIX-32 day -- are dropped from the table and cannot be recovered. Here they are
 * merely collapsed: the opening view is the reference's (the 1σ outward, five rows
 * a side), and `showAll` reveals everything the rails produced, inner ones
 * included. A rail that exists and cannot be shown is a rail the reader cannot
 * check.
 */

import { level, pct } from "./format.js";

/** The desk divisor that turns annualised VIX into a one-session move. */
export const VIX_DIVISOR = 16;

/** The fixed rails, in percent. A desk quotes these whatever the VIX is doing,
 * and where the 1σ sits among them is the read. */
export const RAIL_PCTS = [1, 1.5, 2, 2.5, 3, 3.5, 4, 4.5, 5];

/** SPX index options list on $5 centres, so every rail resolves to one of these
 * before it can be sold. Named because it is a market fact, not a rounding taste. */
export const STRIKE_STEP = 5;

/** Rows per side in the opening view, counted from the 1σ outward. */
const ROWS_PER_SIDE = 5;

/* ---- scoring the rails, once the session has closed -------------------------
 *
 * WHAT THIS IS FOR. Everything above draws a band. Nothing above says whether the
 * band was ever any good, and a journal that prints a 68% reading without ever
 * checking it against its own history is asserting a number rather than measuring
 * one. This scores the rails against sessions that have since settled: the 1σ is
 * supposed to hold about two days in three, and the only way to know whether it
 * does on THIS account's index is to count.
 *
 * NO NEW TABLE, AND NO SECOND COPY OF THE ARITHMETIC. The reference
 * implementation persists a row per session with all ten of its derived levels
 * (`zdte_snapshots`: the 1σ pair, the 2% pair, the 3% pair, the points, rounded to
 * two decimals as strings). It therefore starts counting the day the feature was
 * switched on, and can never re-score a rail it did not store. This journal
 * already has the only two inputs a band needs -- `price_bars` keeps the daily
 * ^GSPC and ^VIX closes and is a cache that only ever grows -- so the levels are
 * recomputed from `expectedMove` and `RAIL_PCTS` rather than stored beside them,
 * and the whole bar history is scorable retroactively. Persisting a derived level
 * is what makes the stored copy and the drawn copy able to disagree.
 *
 * COMPARED AS PERCENTAGES, WHICH IS THE SAME TEST DONE WITHOUT LEVELS. A rail sits
 * at `prev_close * (1 ± pct/100)`, so "the close landed inside it" is exactly
 * "the session moved no more than `pct`". Measuring the move against the close the
 * band was drawn from keeps the rails as the single definition of where they are.
 *
 * ONE HONEST LIMIT, AND IT IS IN THE DATA RATHER THAN HERE. The live tab reads the
 * CURRENT VIX against the prior close (see `odte.odte_context_data`), and a
 * daily bar history cannot reproduce an intraday reading -- the only settled VIX
 * available before a session opens is the previous session's close. So a score is
 * what the rails would have said drawn from the last settled readings, which is
 * not quite the ladder the tab showed at 09:40 that morning. Near enough to be
 * worth counting, and different enough that it must be said rather than implied:
 * the reference's own row for 2026-09-24 carries VIX 16.33 where the tab was read
 * at 15.67 on the same close.
 */

/** The label the VIX rail scores under, which no fixed rail can collide with. */
export const SIGMA_LABEL = "1σ";

/** How often each rail held, over sessions that have settled.
 *
 * Takes `{prev_close, vix, close}` per session (the close the band was drawn
 * from, the VIX it was drawn at, and what the index actually did) and returns one
 * row per rail, the 1σ first and the fixed ladder after it, each
 * `{label, tested, held, rate}`: none when there is no session, rather than a
 * table of zeros claiming every rail failed.
 *
 * Each session is one `odte.odte_scoring_data` found usable, by the rule each
 * series has there, so every session is scored and no reading is checked again
 * here: this module checks only what the reader types.
 */
export function railScores(sessions) {
  const tally = new Map();
  for (const session of sessions) {
    const move = expectedMove(session.prev_close, session.vix);
    const pct = Math.abs(session.close - session.prev_close) / session.prev_close * 100;
    const rails = [
      { label: SIGMA_LABEL, pct: move.pct },
      ...RAIL_PCTS.map((rail) => ({ label: `${rail}%`, pct: rail })),
    ];
    for (const rail of rails) {
      /* Inclusive: a close that lands exactly ON the rail is inside it. The rail
         is where the move stops being expected, not where it starts. */
      const inside = pct <= rail.pct;
      const row = tally.get(rail.label)
        || { label: rail.label, tested: 0, held: 0 };
      row.tested += 1;
      if (inside) row.held += 1;
      tally.set(rail.label, row);
    }
  }
  /* Every rail in the tally was tested by the session that put it there, so a
     rate is always available: there is no "scored nothing" rail to guard against. */
  return [...tally.values()].map((row) => ({
    ...row,
    rate: row.held / row.tested,
  }));
}

/** A finite number from a typed string, or null. Never NaN, which is the value a
 * half-typed field yields and the one that renders as "NaN" in a cell. */
export function parseNumber(text) {
  if (text == null || text === "") return null;
  const value = typeof text === "number" ? text : Number.parseFloat(String(text).trim());
  return Number.isFinite(value) ? value : null;
}

/** An input mask: digits and at most one decimal point.
 *
 * Applied on every keystroke rather than validated on blur, because the ladder is
 * recomputed as you type -- a stray letter has to be refused at the moment it
 * would otherwise blank the table, not once the field is left.
 *
 * A comma is a decimal point too: the page prints levels in the reader's locale
 * ("7706,03", "7.706,03") and a phone's decimal keypad offers one. A separator
 * with exactly three digits before the next separator groups thousands and is
 * dropped, so "7,706.03" and "7.706,03" read alike, typed or pasted. The first
 * separator left is the point; any after it are dropped.
 *
 * `grouped` is the field's to choose, and it has no default. In an index level
 * (`grouped: true`) a whole number grouped in threes, "7,780" or "1,234,567", is
 * that number: a level is above 1000, so 7.78 is never what it means, while
 * "7780.125" keeps its point. A VIX (`grouped: false`) is never quoted in
 * thousands, so there "18.250" stays 18.25.
 *
 * @param {string|null} text
 * @param {{grouped: boolean}} mode
 */
export function sanitizeLevel(text, { grouped }) {
  const kept = String(text ?? "").replace(/[^\d.,]/g, "");
  if (grouped && /^\d{1,3}([.,])\d{3}(?:\1\d{3})*$/.test(kept)) {
    return kept.replace(/[.,]/g, "");
  }
  const cleaned = kept.replace(/[.,](?=\d{3}[.,])/g, "").replace(/,/g, ".");
  const dot = cleaned.indexOf(".");
  return dot === -1
    ? cleaned
    : cleaned.slice(0, dot + 1) + cleaned.slice(dot + 1).replace(/\./g, "");
}

/** The listed strike nearest a level, or null when the level is not a number.
 *
 * A level exactly between two strikes resolves AWAY from the money: up for a
 * "call", down for a "put", the further of the two contracts a seller could
 * mean. `Math.round` alone sends every half up, which is away from the money for
 * a call and toward it for a put, so the two sides of one ladder would break ties
 * in opposite directions. Any other `side` rounds a tie up, as a call does.
 */
export function strikeNear(level, side) {
  const value = parseNumber(level);
  if (value == null) return null;
  const steps = value / STRIKE_STEP;
  const below = Math.floor(steps);
  if (steps - below === 0.5) return (side === "put" ? below : below + 1) * STRIKE_STEP;
  return Math.round(steps) * STRIKE_STEP;
}

/** Whether a close and a VIX can produce a ladder at all.
 *
 * A zero VIX is USABLE and means "no expected move" -- a real, if never-seen,
 * reading. A zero or negative close is a bad row and a negative VIX is
 * impossible, so both fail closed, and so does a field mid-edit.
 */
function readings(spx, vix) {
  const close = parseNumber(spx);
  const level = parseNumber(vix);
  if (close == null || close <= 0) return null;
  if (level == null || level < 0) return null;
  return { close, vix: level };
}

/** The one-session expected move: `{pct, points}`, or null on an unusable input.
 *
 * Unrounded, both of them. The page prints two decimals; rounding here would put
 * a figure in the caption that the rails were not drawn from.
 */
export function expectedMove(spx, vix) {
  const read = readings(spx, vix);
  if (!read) return null;
  const pct = read.vix / VIX_DIVISOR;
  return { pct, points: read.close * pct / 100 };
}

function rowAt(close, exact, base, side) {
  const strike = strikeNear(exact, side);
  const points = Math.abs(close - strike);
  return { side, base, current: false, exact, strike, points, pct: points / close * 100 };
}

/** One row per STRIKE, not one per rail.
 *
 * Two rails round to one contract often -- on a 7706.03 close the 1σ (0.9794%)
 * and the 1% rail both land on 7630 below the market -- and two rows naming the
 * same strike would read as two things to sell. The survivor is the 1σ where one
 * of them is it, because that is the row the opening view is measured from;
 * otherwise it is whichever rail lands nearest the listed strike, so the printed
 * `exact` is the best claim available about where that contract sits.
 */
function dedupe(rows) {
  const best = new Map();
  for (const row of rows) {
    const held = best.get(row.strike);
    if (!held || beats(row, held)) best.set(row.strike, row);
  }
  return [...best.values()];
}

function beats(row, held) {
  if (row.base !== held.base) return row.base;
  return Math.abs(row.exact - row.strike) < Math.abs(held.exact - held.strike);
}

/** The rows to show on one side, nearest the money first. */
function shown(rows, showAll) {
  const ordered = [...rows].sort((a, b) => a.points - b.points);
  if (showAll) return ordered;
  /* From the 1σ OUTWARD. The rails inside it are the ones a seller has already
     decided against by looking at the VIX, so they are the first thing to
     collapse -- and the opening view then always starts at the expected move
     whatever the VIX is doing, rather than at a fixed percentage that is inside
     it on a quiet day and outside it on a loud one. */
  const base = ordered.find((row) => row.base);
  const outward = base ? ordered.filter((row) => row.points >= base.points) : ordered;
  return outward.slice(0, ROWS_PER_SIDE);
}

/** The ladder for one session: `{rows, hidden}`.
 *
 * `rows` is in DISPLAY order -- by strike, ascending unless `desc` -- and carries
 * the current level as a row of its own (`current: true`) so the page renders one
 * list and the marker cannot drift away from the rows it separates. Puts sit
 * above it and calls below, because that is what sorting by strike does and
 * because it is how a ladder is read: further from the money is further from the
 * middle.
 *
 * `hidden` counts the rows a fuller view would add, so the page can label the
 * toggle honestly rather than always offering more.
 */
export function ladderRows(spx, vix, { showAll, desc }) {
  const read = readings(spx, vix);
  if (!read) return { rows: [], hidden: 0 };
  const { close } = read;
  const rails = [
    { pct: read.vix / VIX_DIVISOR, base: true },
    ...RAIL_PCTS.map((pct) => ({ pct, base: false })),
  ];
  const calls = [];
  const puts = [];
  for (const rail of rails) {
    const away = close * rail.pct / 100;
    calls.push(rowAt(close, close + away, rail.base, "call"));
    puts.push(rowAt(close, close - away, rail.base, "put"));
  }
  const held = [dedupe(calls), dedupe(puts)];
  const keep = held.map((side) => shown(side, showAll));
  const rows = [
    ...keep[0],
    ...keep[1],
    { side: "", base: false, current: true, exact: close, strike: close, points: 0, pct: 0 },
  ].sort((a, b) => a.strike - b.strike);
  if (desc) rows.reverse();
  const hidden = held[0].length + held[1].length - (keep[0].length + keep[1].length);
  return { rows, hidden };
}

/** What a scratch level is, measured from the close: `{level, points, pct,
 * strike, side}`, or null when either number is unusable.
 *
 * `side` is "above", "below" or "at" rather than "call"/"put": this function is
 * told a level, not an intention, and a level typed into the call pad that sits
 * below the market is a fact the page should be able to show as one.
 *
 * `pad` ("call" or "put") names the pad the level was typed into. The strike is
 * rounded by ITS side, as the ladder's line is (`scratchLines`), so an
 * in-the-money level exactly between two strikes names the same one in both
 * places.
 */
export function scratchRead(spx, level, pad) {
  const close = parseNumber(spx);
  const entry = parseNumber(level);
  if (close == null || close <= 0 || entry == null || entry <= 0) return null;
  const points = Math.abs(close - entry);
  return {
    level: entry,
    points,
    pct: points / close * 100,
    strike: strikeNear(entry, pad),
    side: entry > close ? "above" : entry < close ? "below" : "at",
  };
}

/** A scratch pad's three figures for `zs` (a `scratchRead`, or null), as
 * `[label, text]` pairs: how far out the level is in points, the same distance as
 * a percentage (which is what compares to the expected move), and the listed
 * contract it is. A dash in each when there is no read. The 0DTE tab and the
 * Broker Companion both print these, so the window floated over a broker's
 * ticket cannot disagree with the tab it was opened from. */
export function padReads(zs) {
  return [
    ["Points from SPX", zs ? level(zs.points) : "—"],
    ["Percent from SPX", zs ? pct(zs.pct, 2) : "—"],
    [`Closest $${STRIKE_STEP} strike`, zs ? level(zs.strike, 0) : "—"],
  ];
}

/** The Broker Companion's whole vocabulary: three levels and the theme it is drawn
 * in, under the same four keys in the window's hash (which the tab opens it with,
 * and the window then keeps itself) and in every message the tab posts into it. */
export const COMPANION_KEYS = ["spx", "call", "put", "theme"];

/** The companion's hash for `levels`, keyed by `COMPANION_KEYS`. An empty level
 * and the default theme stay out, as every default stays out of the page's own. */
export function companionHash(levels, defaultTheme) {
  const hs = new URLSearchParams();
  for (const key of COMPANION_KEYS) {
    if (levels[key] && !(key === "theme" && levels[key] === defaultTheme)) hs.set(key, levels[key]);
  }
  return hs.toString();
}

/** Where a sold level falls in the ladder, as a decoration per row.
 *
 * Returns one `{call, put}` per row of `rows`, each either "" (nothing), "on"
 * (this row IS the level's strike) or "top"/"bottom" (the level lies past this
 * row's upper or lower edge, so a line is drawn there). A boundary rather than a
 * highlight because a sold level is almost never a shown strike, and the useful
 * fact is which rows it sits between: the ones above the line are still yours.
 *
 * Computed against the DISPLAY list, so it is correct under either sort without
 * knowing which one is in force. Placed by where the level SITS in that list,
 * whichever side's rows those are: a call typed below the market is an
 * in-the-money call, and its line belongs below the market row, not on the
 * nearest call.
 */
export function scratchLines(rows, callLevel, putLevel) {
  const lines = rows.map(() => ({ call: "", put: "" }));
  for (const [side, level] of [["call", callLevel], ["put", putLevel]]) {
    const mark = edgeFor(rows, side, level);
    if (mark) lines[mark.index][side] = mark.edge;
  }
  return lines;
}

function edgeFor(rows, side, level) {
  const target = strikeNear(level, side);
  if (target == null || !rows.length) return null;
  const hit = rows.findIndex((row) => !row.current && row.strike === target);
  if (hit !== -1) return { index: hit, edge: "on" };
  /* The two neighbouring rows the level lies between, which may be the current
     level and a row of either side: a put sold inside the expected move belongs
     between the innermost put shown and the market. The line goes on whichever
     of the two is a strike row and nearer the level, on the edge facing the
     other. A level AT the market goes between it and the pad's own side. */
  for (let at = 0; at + 1 < rows.length; at += 1) {
    const pair = [rows[at], rows[at + 1]];
    const [low, high] = [Math.min(pair[0].strike, pair[1].strike),
      Math.max(pair[0].strike, pair[1].strike)];
    const atMarket = pair.some((row) => row.current && row.strike === target)
      && pair.some((row) => row.side === side);
    if (!(low < target && target < high) && !atMarket) continue;
    const upper = !pair[0].current && (pair[1].current
      || Math.abs(pair[0].strike - target) <= Math.abs(pair[1].strike - target));
    return upper ? { index: at, edge: "bottom" } : { index: at + 1, edge: "top" };
  }
  /* Nothing shown lies either side, so the level is past an end of the ladder:
     the line goes on the far edge of the row at that end, which is the direction
     the reader is looking when a sold strike is further out than anything on
     screen. */
  const last = rows.length - 1;
  return Math.abs(target - rows[0].strike) < Math.abs(target - rows[last].strike)
    ? { index: 0, edge: "top" }
    : { index: last, edge: "bottom" };
}
