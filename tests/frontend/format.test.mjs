import assert from "node:assert/strict";
import test from "node:test";

import {
  actLabel,
  statsGrid,
  ago,
  clock,
  compact,
  dayLabel,
  dp,
  esc,
  etDay,
  icon,
  infoTip,
  level,
  money,
  monthLabel,
  num,
  pct,
  plural,
  serverNow,
  setClock,
  rightClass,
  shortDay,
  sideHue,
  tipped,
  signedMoney,
  signedNum,
  signedPct,
  stamp,
  statCard,
  strike,
} from "../../src/optjournal/static/format.js";
import { render } from "./dom.mjs";

setClock({ now: Date.parse("2026-10-21T18:00:00Z") / 1000, today: "2026-10-21",
  zone: "America/New_York" });

test("a compact amount fits five characters and keeps its sign", () => {
  assert.equal(compact(715.74), "716");
  assert.equal(compact(-198.14), "−198");
  assert.equal(compact(-1729.42), "−1.7k");
  assert.equal(compact(-3266.6), "−3.3k");
  assert.equal(compact(12345), "12k");
  assert.equal(compact(-123456), "−123k");
  for (const v of [715.74, -198.14, -1729.42, -9949, -99499]) {
    assert.ok(compact(v).length <= 5, `${compact(v)} is too wide for a phone's day`);
  }
});

test("a compact amount rolls over at its edges instead of printing 1000 or 10.0k", () => {
  assert.equal(compact(999.4), "999");
  assert.equal(compact(999.5), "1.0k");
  assert.equal(compact(9949), "9.9k");
  assert.equal(compact(9950), "10k");
  /* And into millions at the same edge, one unit up. From 999.5k, thousands
     would print "1,000k", six characters in a cell that has room for five. */
  assert.equal(compact(999499), "999k");
  assert.equal(compact(999500), "1.0m");
  assert.equal(compact(-999500), "−1.0m");
  assert.equal(compact(9949999), "9.9m");
  assert.equal(compact(9950000), "10m");
  assert.equal(compact(123456789), "123m");
});

test("no compact amount a journal can hold is wider than five characters", () => {
  /* The rule the docstring states, checked across the whole range rather than at
     its edges: every step of a decade, both signs. */
  for (let size = 0.5; size < 1e9; size *= 1.7) {
    for (const v of [size, -size]) {
      assert.ok(compact(v).length <= 5,
                `compact(${v}) is "${compact(v)}", too wide for a day cell`);
    }
  }
});

test("a compact amount that rounds to zero has no sign, and absence is a dash", () => {
  assert.equal(compact(-0.4), "0");
  assert.equal(compact(0), "0");
  assert.equal(compact(null), "—");
  assert.equal(compact(Number.NaN), "—");
});

test("escaping covers every character interpolated into markup", () => {
  assert.equal(esc('&<>"'), "&amp;&lt;&gt;&quot;");
});

test("money keeps the minus outside the currency symbol", () => {
  assert.equal(money(-1.84, "EUR"), "−€1.84");
  assert.equal(money(null, "EUR"), "—");
  assert.equal(money(Number.NaN, "EUR"), "—");
});

test("a currency code that holds markup prints no symbol, and a code a statement carries prints as before", () => {
  const hostile = "<img src=x onerror=alert(1)>";
  for (const out of [money(2.2, hostile), signedMoney(2.2, hostile).text]) {
    assert.equal(esc(out), out, `${out} holds markup`);
  }
  assert.equal(money(2.2, hostile), "2.20");
  assert.equal(money(2.2, "EUR"), "€2.20");
  assert.equal(money(-2.2, "SEK"), "−SEK 2.20");
  assert.equal(signedMoney(2.2, "sek").text, "+SEK 2.20");
});

test("an absent figure is a dash in every numeric formatter", () => {
  // In a template literal a null prints the word "null", so no formatter here
  // hands one back for a caller to guard.
  for (const absent of [null, undefined]) {
    assert.equal(num(absent), "—");
    assert.equal(num(absent, 0), "—");
    assert.equal(level(absent), "—");
    assert.equal(pct(absent), "—");
    assert.equal(money(absent, "EUR"), "—");
    assert.equal(compact(absent), "—");
  }
});

test("tiny non-zero charges remain visible", () => {
  assert.equal(dp(0.004), 4);
  assert.equal(money(0.004, "EUR"), "€0.0040");
});

test("strikes keep meaningful fractional precision", () => {
  assert.equal(strike(267.5), "267.5");
  assert.equal(strike(268), "268");
});

test("a strike is ungrouped on every tab, as the 0DTE ladder prints it", () => {
  /* The ladder prints a listed strike through `level` (7755), so the Trades
     tab, the replay chart and the Watchlist print the same contract that way and
     not through `num` (7,755). `level`'s own rule is that a strike carries no
     grouping. */
  assert.equal(strike(7755), "7755");
  assert.equal(strike(7755), level(7755, 0));
  assert.equal(strike(7250.125), "7250.13");
  assert.equal(strike("12500"), "12500");
  assert.equal(strike(null), "");
});

test("a signed figure prints both signs as text and hues them", () => {
  assert.deepEqual(signedMoney(1, "USD"), { text: "+$1.00", cls: "pos" });
  assert.deepEqual(signedMoney(-1, "USD"), { text: "−$1.00", cls: "neg" });
  assert.deepEqual(signedMoney(0, "USD"), { text: "$0.00", cls: "" });
  assert.deepEqual(signedMoney(null, "USD"), { text: "—", cls: "" });
  assert.deepEqual(signedNum(-2, 0), { text: "−2", cls: "neg" });
  assert.deepEqual(signedPct(4.756, 2), { text: "+4.76%", cls: "pos" });
});

test("a value that prints as zero prints no sign", () => {
  /* A delta of -0.0028 must not read "Δ -0.00", nor a watchlist change of
     -0.004% a red "-0.00%", nor money keep its minus on a figure it prints as
     zero. */
  assert.equal(num(-0.0028, 2), "0.00");
  assert.equal(num(-0), "0.00");
  assert.equal(pct(-0.04), "0.0%");
  assert.equal(pct(-0.004, 2), "0.00%");
  assert.equal(money(-0.00001, "USD"), "$0.0000");
  assert.equal(money(-0.001, "USD", 2), "$0.00");
  assert.equal(level(-0.001), "0.00");
  /* A real negative still has its sign, at every precision it shows. */
  assert.equal(money(-0.004, "USD"), "−$0.0040");
  assert.equal(num(-0.006, 2), "−0.01");
});

test("the class that colours a figure agrees with the figure", () => {
  /* Red and a leading + are both claims about the sign, so they follow what is
     PRINTED: at money's own precision by default, at the caller's when given. */
  const cls = (value, digits) => signedNum(value, digits ?? dp(value)).cls;
  assert.equal(signedMoney(-0.00001, "USD").cls, "", "money prints $0.0000 for it");
  assert.equal(signedMoney(-0.004, "USD").cls, "neg", "money prints −$0.0040 for it");
  assert.equal(cls(-0.004, 2), "", "num(v, 2) prints 0.00 for it");
  assert.deepEqual(signedNum(0.04, 1), { text: "0.0", cls: "" }, "no +0.0");
  assert.equal(cls(0.05, 1), "pos");
  assert.equal(cls(-0), "");
  assert.equal(cls(Number.NaN), "");
});

test("a count says its noun once or many times, and a tip host carries its tip", () => {
  assert.deepEqual([plural(1, "fill"), plural(0, "fill"), plural(3, "fill"),
    plural(1, "entry", "entries"), plural(2, "entry", "entries")],
  ["1 fill", "0 fills", "3 fills", "1 entry", "2 entries"]);
  const doc = render(`${infoTip("why", false)}${tipped("pill", "charged <b>€1</b>", "billed")}`);
  assert.equal(doc.querySelector(".info .tip").className, "tip", "a narrow tip came out wide");
  const pill = doc.querySelector(".pill.tipped");
  assert.deepEqual([pill.getAttribute("tabindex"), pill.querySelector(".tip").textContent],
    ["0", "billed"]);
  assert.match(icon("wico", "M0 0h1"), /^<svg class="wico" viewBox="0 0 24 24"[^>]*aria-hidden="true"/);
});

test("one minus sign, the typographic one, across every number formatter", () => {
  /* Every formatter uses U+2212, so one card never reads "−€174" beside
     "-12.5%". Nothing parses these strings back: inputs are filled with toFixed
     (see the 0DTE pads), never with a formatted figure. */
  assert.equal(num(-1.5), "−1.50");
  assert.equal(pct(-12.46), "−12.5%");
  assert.equal(level(-3, 0), "−3");
  assert.equal(money(-174, "EUR", 0), "−€174");
});

test("date labels are short and unambiguous", () => {
  assert.equal(monthLabel("2026-08"), "Aug 2026");
  assert.equal(dayLabel("2026-08-07", false), "7 Aug");
  assert.equal(dayLabel("2026-08-07", true), "7 Aug '26");
  assert.equal(dayLabel("2026-10-14 09:30:00", true), "14 Oct '26", "a timestamp's day");
  assert.equal(dayLabel("latest", false), "latest", "anything else passes through");
});

/* ---------------------------------------------------------------- dates */

// Wednesday 21 Oct 2026, 22:30 ET: already the 22nd in UTC and in Dublin.
const LATE = Date.UTC(2026, 9, 22, 2, 30) / 1000;

test("a stamp's day is the exchange's, whatever the reader's zone", () => {
  assert.equal(etDay(LATE), "2026-10-21");
  // Either side of the March switch to daylight time, 16:00 ET is the same day.
  assert.equal(etDay(Date.UTC(2026, 2, 6, 21) / 1000), "2026-03-06");
  assert.equal(etDay(Date.UTC(2026, 2, 9, 20) / 1000), "2026-03-09");
});

test("a date carries its year only outside today's", () => {
  assert.equal(shortDay("2026-10-21", "2026-10-21"), "21 Oct");
  assert.equal(shortDay("2025-04-04", "2026-10-21"), "4 Apr '25");
  assert.equal(shortDay("2026-01-05T09:30:00", "2026-10-21"), "5 Jan");
  assert.equal(shortDay(null, "2026-10-21"), "");
});

test("the exchange's clock is 24-hour, midnight included", () => {
  assert.equal(clock(LATE), "22:30");
  assert.equal(clock(Date.UTC(2026, 9, 22, 4) / 1000), "00:00");
  assert.equal(clock(Date.UTC(2026, 9, 21, 13, 5) / 1000), "09:05");
});

test("a chart point is dated like every other date, with the close's clock when hourly", () => {
  assert.equal(stamp(LATE, false, "2026-10-21"), "21 Oct");
  assert.equal(stamp(LATE, false, "2027-01-04"), "21 Oct '26");
  assert.equal(stamp(Date.UTC(2026, 9, 21, 15, 30) / 1000, true, "2026-10-21"),
    "21 Oct, 11:30");
});

test("dates and ages are judged by the server's clock, never the browser's", () => {
  const real = Date.now;
  Date.now = () => Date.UTC(2031, 0, 1);  // the browser's clock, years off
  try {
    // The year a date is elided in is the server's today, as its payload says.
    assert.equal(shortDay("2026-10-21"), "21 Oct");
    assert.equal(stamp(LATE, false), "21 Oct");
    setClock({ now: Date.UTC(2027, 0, 4, 15) / 1000, today: "2027-01-04",
      zone: "Europe/Dublin" });
    assert.equal(shortDay("2026-10-21"), "21 Oct '26");
    // And so is the zone a day and a time are read in.
    assert.equal([etDay(LATE), clock(LATE)].join(" "), "2026-10-22 03:30");
    // The server's instant runs on from its payload, not from the browser's clock.
    const at = serverNow();
    assert.ok(at >= Date.UTC(2027, 0, 4, 15) / 1000 && at < Date.UTC(2027, 0, 4, 15, 1) / 1000);
  } finally {
    Date.now = real;
    setClock({ now: Date.parse("2026-10-21T18:00:00Z") / 1000, today: "2026-10-21",
      zone: "America/New_York" });
  }
});

test("an age reads in words", () => {
  assert.equal(ago(null), "never");
  assert.equal(ago(89), "just now");
  assert.equal(ago(150), "3m ago");
  assert.equal(ago(5 * 3600), "5h ago");
  assert.equal(ago(47 * 3600), "47h ago");
  assert.equal(ago(3 * 86400), "3d ago");
});

test("a stat card's note is a focusable element beside the figure, not a title", () => {
  const card = render(statCard("Closes", "12", "closed <round> trips", "sm", "trades"))
    .querySelector(".stat");
  assert.deepEqual([card.className, card.getAttribute("tabindex"), card.dataset.tile],
    ["stat tipped", "0", "trades"]);
  assert.equal(card.getAttribute("title"), null, "a native title waits seconds and skips touch");
  assert.deepEqual(card.children.map((el) => [el.className, el.textContent]),
    [["k hint", "Closes"], ["v fig sm", "12"], ["tip", "closed <round> trips"]]);
  const bare = render(statCard("Closes", "12")).querySelector(".stat");
  assert.deepEqual([bare.className, bare.getAttribute("tabindex"), bare.children.length],
    ["stat", null, 2]);
});

test("an info tip is a focusable i that holds its prose as markup", () => {
  const tip = render(infoTip("why <b>this</b>")).querySelector(".info");
  assert.deepEqual([tip.className, tip.getAttribute("tabindex")], ["info tipped", "0"]);
  const prose = tip.querySelector(".tip.wide");
  assert.equal(prose.querySelector("b").textContent, "this");
});

test("a leg's action reads as the order ticket names it, and its class by side", () => {
  const leg = (buy_sell, action) => actLabel({ buy_sell, action });
  assert.deepEqual([leg("SELL", "open"), leg("sell", "close"), leg("BUY", "open"),
    leg("BUY", "close")], ["STO", "STC", "BTO", "BTC"]);
  assert.deepEqual([leg("SELL", null), leg("buy", null)], ["SELL", "BUY"],
    "a fill with no open/close marker is named by its side alone, not as a close");
  assert.deepEqual([leg(null, "open"), leg(null, null)], ["—", "—"]);
  assert.deepEqual([sideHue("BUY"), sideHue("sell"), sideHue("Short"), sideHue("LONG"), sideHue(null)],
    ["buy", "sell", "sell", "buy", ""]);
  assert.deepEqual([rightClass("P"), rightClass("c"), rightClass(""), rightClass("X")],
    ["put", "call", "", ""], "one fallback for a right that is neither");
});


test("a scoreboard takes the columns its tile count divides, whatever view draws it", () => {
  const grid = (n) => render(statsGrid(Array.from({ length: n }, (_, i) => `<div>${i}</div>`)))
    .querySelector(".stats");
  assert.deepEqual([4, 8, 12, 3, 6].map((n) => grid(n).className),
    ["stats", "stats", "stats", "stats c3", "stats c3"]);
  assert.equal(grid(3).children.length, 3, "a tile went missing");
  for (const n of [2, 10]) assert.throws(() => grid(n), /divides/, `${n} tiles drew a grid with a hole`);
});
