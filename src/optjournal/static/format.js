/* Pure presentation helpers, imported by the shell, every view module and the
 * Broker Companion. They reach no DOM, so node runs them in
 * tests/frontend/format.test.mjs: a monetary sign, half strike, or date label can
 * be wrong while the page still renders valid markup.
 */

/* [id, label] per theme. The id is the `data-theme` attribute value, and app.css
 * holds one block per id, so adding a theme is a CSS block plus a line here, with
 * no other JavaScript to touch. Here, where both documents import from, so the
 * Broker Companion reads it without loading the shell's state. Leather is first
 * because it is what `:root` carries: a page whose attribute is absent or
 * unrecognised is already fully styled in it, which is why an unknown id in the
 * URL can heal to nothing rather than needing a fallback stylesheet.
 *
 * The label is what the edition chip shows ("Leather Edition"), and the chip is
 * the control that changes it. */
export const THEMES = [
  ["leather", "Leather"],
  ["admiralty", "Admiralty"],
  ["ledger", "Ledger"],
];

/* How many columns a header row's markup draws, so a row spanning the table, or a
 * part of it, counts the header it sits under rather than restating its width. */
export const columns = (head) => (head.match(/<th[\s>]/g) || []).length;

export const esc = (value) => String(value ?? "").replace(
  /[&<>"]/g,
  (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[char],
);

/** The minus sign every formatter here prints: U+2212, the typographic minus.
 * Nothing parses a formatted figure back into a number (an <input> is filled with
 * `toFixed`), so the hyphen buys nothing. */
const MINUS = "−";

/* `value` at `digits` places without its sign, and whether what prints is ZERO.
 * Zero is decided on the printed text, by the same formatter at the same
 * precision, so a value that rounds away is exactly one that prints as zero:
 * -0.0028 at two places is "0.00", and a minus before it would say it was below
 * something it prints as equal to. */
function figure(value, digits, grouping = true) {
  const options = {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
    useGrouping: grouping,
  };
  const text = Math.abs(value).toLocaleString(undefined, options);
  return { text, zero: text === (0).toLocaleString(undefined, options) };
}

function signed(value, digits, grouping) {
  const amount = Number(value);
  const { text, zero } = figure(amount, digits, grouping);
  return amount < 0 && !zero ? `${MINUS}${text}` : text;
}

export const num = (value, digits = 2) => value == null ? "—" : signed(value, digits);

const CURRENCIES = { EUR: "€", USD: "$", GBP: "£", JPY: "¥", KRW: "₩" };

/** A currency's symbol, "€", or "" for a code that has none. */
export const glyph = (currency) => CURRENCIES[String(currency || "").toUpperCase()] || "";

/* A code with no symbol prints itself only when it is one word: callers write this
   into markup, and the code is whatever text the statement file held. */
function sym(currency) {
  const code = String(currency || "").toUpperCase();
  return glyph(code) || (/^\w+$/.test(code) ? `${code} ` : "");
}

export function dp(value) {
  const amount = Math.abs(Number(value));
  return amount > 0 && amount < 0.005 ? 4 : 2;
}

export function money(value, currency, digits) {
  if (value == null) return "—";
  const amount = Number(value);
  if (!Number.isFinite(amount)) return "—";
  const { text, zero } = figure(amount, digits == null ? dp(amount) : digits);
  return `${amount < 0 && !zero ? MINUS : ""}${sym(currency)}${text}`;
}

/** An amount in at most five characters, for a cell too narrow for `money`: a
 * calendar day on a phone, where "−€1,729.42" is clipped to "−€1,7". No symbol
 * and no cents, because the month's total beside the grid carries the currency
 * and the day's own label carries the exact figure: 716, −198, 1.1k, −3.3k, 12k,
 * 1.0m. Anything that rounds to zero prints without a sign, so there is no "−0".
 *
 * The UNIT rolls over at 999.5 of the one below, which is what keeps the promise
 * above: 999.5k prints "1.0m", never "1,000k". Millions are the last unit, which
 * covers every amount a journal of one account can hold.
 */
export function compact(value) {
  if (value == null) return "—";
  const amount = Number(value);
  if (!Number.isFinite(amount)) return "—";
  const size = Math.abs(amount);
  const [scaled, unit] = size < 999.5 ? [size, ""]
    : size < 999500 ? [size / 1000, "k"]
    : [size / 1e6, "m"];
  /* One decimal below ten of a unit, none above: "9.9k" then "10k", so the digits
     before the suffix never run past three. */
  const body = !unit ? num(Math.round(scaled), 0)
    : scaled < 9.95 ? `${num(scaled, 1)}${unit}`
    : `${num(Math.round(scaled), 0)}${unit}`;
  return `${amount < 0 && body !== "0" ? MINUS : ""}${body}`;
}

/* A figure with BOTH of its signs printed as text, and the class that hues it:
 * {text: "+€12.00", cls: "pos"}, {text: "−€3.10", cls: "neg"}, {text: "€0.00",
 * cls: ""}. One printed figure decides both, at the precision it prints at, so a
 * value that rounds to zero there is neither red nor "+0.00", and a gain copied
 * off the page keeps its "+". The hue alone does not survive red-green colour
 * blindness, which is why a gain carries the glyph at all. */
function withSign(text, value, digits) {
  const amount = Number(value);
  if (value == null || !(amount > 0 || amount < 0) || figure(amount, digits).zero) {
    return { text, cls: "" };
  }
  return amount > 0 ? { text: `+${text}`, cls: "pos" } : { text, cls: "neg" };
}

export const signedMoney = (value, currency, digits) =>
  withSign(money(value, currency, digits), value, digits == null ? dp(value) : digits);

export const signedNum = (value, digits) => withSign(num(value, digits), value, digits);

export const signedPct = (value, digits) => withSign(pct(value, digits), value, digits);

/** An index level or a listed strike, UNGROUPED: 7706.03, never 7,706.03.
 *
 * Its own formatter rather than `num`, and the difference is one separator that
 * matters at the density the 0DTE ladder is read: columns of four-digit levels,
 * scanned for where a strike sits relative to its neighbours, where a thousands
 * comma in every cell is ink that carries nothing (these are always thousands).
 * It is also how every platform quoting SPX prints a strike, and a ladder that has
 * to be checked against a broker screen should not differ from it typographically.
 * Money keeps its grouping, everywhere, through `num`.
 */
export const level = (value, digits = 2) => value == null
  ? "—"
  : signed(value, digits, false);

/** A listed strike wherever a contract is named: as `level` prints it, UNGROUPED,
 * and only to the places it was listed at (267.5, 7755, never 7,755). The contract
 * chips (Trades, the calendar's drill-down, Holdings), the replay chart and the
 * Watchlist name contracts through this, and the 0DTE ladder prints its strikes
 * through `level`, so a strike reads the same on all of them. */
export function strike(value) {
  if (value == null) return "";
  const amount = Number(value);
  if (Number.isInteger(amount)) return level(amount, 0);
  const decimals = String(value).split(".")[1]?.length || 0;
  return level(amount, decimals > 2 ? 2 : decimals);
}

export const pct = (value, digits = 1) => value == null
  ? "—"
  : `${num(value, digits)}%`;

const MONTHS = [
  "Jan", "Feb", "Mar", "Apr", "May", "Jun",
  "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
];

export function monthLabel(month) {
  if (!month) return "All time";
  const [year, number] = month.split("-");
  return `${MONTHS[Number(number) - 1]} ${year}`;
}

/** "7 Aug", or "7 Aug '26" with the year. Reads an ISO day, or the head of a
 * timestamp. */
export function dayLabel(iso, withYear) {
  const parts = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(iso || ""));
  if (!parts) return String(iso || "");
  const [, year, month, day] = parts;
  return `${Number(day)} ${MONTHS[Number(month) - 1]}${
    withYear ? ` '${year.slice(2)}` : ""
  }`;
}

/** "28 Aug 2025", the year whole: when something began, on a line with room for
 * it. Reads what `dayLabel` reads; "" for anything else. */
export function longDay(iso) {
  const parts = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(iso || ""));
  return parts ? `${dayLabel(iso)} ${parts[1]}` : "";
}

/* Stamps are epoch UTC and read in EXCHANGE time, not the reader's. A chart's
 * axis has to agree with the session: a 09:30 ET open rendered in Irish local
 * time reads 14:30, and every "what happened at the open" question then needs
 * mental arithmetic. The server names one zone, the US market's (`clock.facts`),
 * so a stock listed on another exchange reads in it too. Every reading below
 * names its locale too, so a date prints the same on every machine.
 *
 * The zone, the market's date and the server's instant arrive with each payload
 * (`State.clock`, `Pulse.clock`), so no date or age here depends on the
 * browser's own clock: the instant runs on from the payload by the page's
 * monotonic timer. */
const CLOCK = { zone: undefined, today: "", now: 0, last_close: 0, at: 0 };

/** Take a payload's clock facts. An older server sends none, which leaves the last. */
export function setClock(facts) {
  if (facts) Object.assign(CLOCK, facts, { at: performance.now() });
}

/** The server's instant in epoch seconds: as its last payload stated it, plus the
 * time since that payload arrived. */
export const serverNow = () => CLOCK.now + (performance.now() - CLOCK.at) / 1000;

/** The last session's close in epoch seconds, as the server's clock states it. */
export const lastClose = () => CLOCK.last_close;

/** The exchange's calendar day at epoch seconds `ts`, as YYYY-MM-DD. 'en-CA'
 * because it writes that form, so string equality is date equality. */
export const etDay = (ts) => new Date(ts * 1000).toLocaleDateString("en-CA",
  { timeZone: CLOCK.zone });

/** A date as the page writes one: "14 Oct" in `today`'s year, "4 Apr '25" in any
 * other. `today` is an ISO day, the market's own unless given. */
export const shortDay = (iso, today = CLOCK.today) =>
  dayLabel(iso, String(iso || "").slice(0, 4) !== today.slice(0, 4));

/** When a position opened, as `write` writes it, `shortDay` unless given, or
 * "pre-archive" where it opened before the archive began, as `optjournal history`
 * prints it. */
export const openedDay = (at, write = shortDay) => at ? write(at) : "pre-archive";

/** "19:05" on the reader's own clock at epoch seconds `ts`: when this page did
 * something, which is the reader's question rather than the market's. */
export const readerClock = (ts) => new Date(ts * 1000).toLocaleTimeString("en-GB",
  { hour: "2-digit", minute: "2-digit" });

/** "2026-10-21 16:00 UTC" at epoch seconds `ts`. */
export const utcStamp = (ts) =>
  `${new Date(ts * 1000).toISOString().slice(0, 16).replace("T", " ")} UTC`;

/** "14:05": the exchange's 24-hour clock at epoch seconds `ts`. */
export const clock = (ts) => new Date(ts * 1000).toLocaleTimeString("en-GB",
  { timeZone: CLOCK.zone, hour: "2-digit", minute: "2-digit" });

/** A chart point's stamp: its session as `shortDay` writes it, and for a bar
 * inside a session (`intraday`, an hourly one) the clock too ("21 Oct, 11:30").
 *
 * A point is stamped at its bar's CLOSE (`replay._closed_at`), so an hourly one
 * reads 10:30 through 15:30 and then 16:00, and it carries its minutes: an hour
 * alone would label the 11:30 close "11 AM", which beside a card for an 11:10 fill
 * reads as a frame before the fill it already holds. A daily point is 16:00 of
 * its own session, so its date is the day it traded. */
export function stamp(ts, intraday, today) {
  const day = shortDay(etDay(ts), today);
  return intraday ? `${day}, ${clock(ts)}` : day;
}

/** Seconds, in words: "just now", "3m ago", "5h ago", "2d ago", and "never" for
 * no age at all. The wording matters, because an age with no unit reads as a
 * timestamp. */
export function ago(secs) {
  if (secs == null) return "never";
  if (secs < 90) return "just now";
  if (secs < 3600) return `${Math.round(secs / 60)}m ago`;
  if (secs < 48 * 3600) return `${Math.round(secs / 3600)}h ago`;
  return `${Math.round(secs / 86400)}d ago`;
}

/** "1 fill", "3 fills": a count with its noun, singular or plural, `many` where the
 * plural is not the noun with an s ("entries"). */
export const plural = (n, word, many = `${word}s`) => `${n} ${n === 1 ? word : many}`;

/** A stroked glyph on the 24-unit grid every icon here is drawn on, its colour the
 * host's (`klass` sets the stroke), hidden from a screen reader beside the words. */
export const icon = (klass, path) => `<svg class="${klass}" viewBox="0 0 24 24"
  aria-hidden="true" focusable="false"><path d="${path}"/></svg>`;

/* THE `i` THAT CARRIES A PANEL'S EXPLANATION, one call, so a paragraph is as
 * cheap to put behind a tip as under a heading.
 *
 * `wide` by default, because everything routed here is a paragraph rather than a
 * caveat on one figure; the narrow tip (`.tip`'s `--tip`) stays the default for
 * `.stat` keys, and `wide` false gives a heading's `i` that is one caveat long.
 *
 * The tip PINS: the trigger is `tabindex="0"` and `.tipped:focus>.tip` keeps it
 * open, so a click holds it there rather than it vanishing when the pointer drifts.
 *
 * Takes HTML, not text, so callers can keep their `<b>` emphasis. Literal prose
 * only; payload values are escaped by the caller as everywhere else. */
export function infoTip(html, wide = true){
  return `<span class="info tipped" tabindex="0"><span class="tip${wide?' wide':''}"
    >${html}</span>i</span>`;
}

/** A figure or a word that carries its tooltip: `klass` styles the host, `body` is
 * what it shows, and `tip` (HTML, literal prose) what a hover or a tab stop opens. */
export function tipped(klass, body, tip){
  return `<span class="${klass} tipped" tabindex="0">${body}<span class="tip">${tip}</span></span>`;
}

/** A scoreboard of tiles. Its columns must divide its tile count at every
 * width, so the modifier comes from the count: four columns down to one for a
 * multiple of four, three for a multiple of three. Any other count is refused,
 * as no grid here draws it without an empty cell. */
export function statsGrid(cards){
  const n=cards.length, mod=n%4===0?'':n%3===0?' c3':null;
  if(mod===null) throw new RangeError(`no scoreboard grid divides ${n} tiles`);
  return `<div class="stats${mod}">${cards.join('')}</div>`;
}
/* A stat card is a label and a figure. The note (scope, basis, denominator) sits
   in a tooltip rather than under every card: the same six words ("closed round
   trips") repeated across five cards is noise that crowds the figures without
   telling a reader anything new the fifth time.

   The note is a real ELEMENT, not a `title` attribute. A native tooltip needs
   one to two seconds of stationary hover, is easily missed, and does not exist
   on a touch device, so putting always-visible text behind one deletes it in
   practice. A hidden element appears instantly, is styled, stays in the DOM for
   a screen reader, and is markup a test can assert on.

   `tabindex` because a tooltip reachable only by mouse is still hidden from
   anyone driving the page from the keyboard. The dotted underline on the label
   is what advertises that there is anything to reach at all.

   `tile` is the dashboard registry's key, emitted as `data-tile` so a rendered
   scoreboard names which tile is which (the tests count and order them by it),
   and a data attribute rather than a class because it identifies rather than
   styles. */
export function statCard(k,v,note,klass,tile){
  return `<div class="stat${note?' tipped':''}"${tile?` data-tile="${tile}"`:''}${
    note?' tabindex="0"':''}>
    <div class="k${note?' hint':''}">${esc(k)}</div>
    <div class="v fig ${klass||''}">${v}</div>
    ${note?`<div class="tip">${esc(note)}</div>`:''}</div>`;
}

/* Two vocabularies the page draws as hues, each through one map, so a value no
   rule styles falls to no class rather than to one it guessed. */
const SIDE_HUE = { BUY: "buy", LONG: "buy", SELL: "sell", SHORT: "sell" };
/** A side's hue, a fill's BUY/SELL or a position's Long/Short: "buy", "sell", or ""
 * for neither. Its host (`.act`, a fill's badge, or `.side`, a word) draws it. */
export const sideHue = (side) => SIDE_HUE[String(side || "").toUpperCase()] || "";
const RIGHT_HUE = { P: "put", C: "call" };
/** A contract's right as its hue: "put", "call", or "" for neither. */
export const rightClass = (right) => RIGHT_HUE[String(right || "").toUpperCase()] || "";
/** A leg's action as an order ticket names it: "STO", "BTC", and for a fill with
 * no open/close marker (`action` null) its side alone, "SELL" or "BUY". */
export const TICKET = { SELL: { open: "STO", close: "STC" }, BUY: { open: "BTO", close: "BTC" } };
export function actLabel(l){
  const bs=String(l.buy_sell||'').toUpperCase();
  if(!TICKET[bs]) return '—';
  return TICKET[bs][l.action]||bs;
}

/* The importance dot's class for a place on a scale where 1 is highest: the
   feed's grade on the Market tab, the journal's tier on the 0DTE strip. */
export const rankDot = (rank) => (rank === 1 ? "hi" : rank === 2 ? "md" : "lo");
