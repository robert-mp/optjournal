/* The Trades tab and its journal layer as the reader meets them, run by `node --test`.
 *
 * Each test draws `trades()` over a payload into a stand-in document that runs the
 * tab's actions, and presses what a reader would press. The shell's `draw` renders
 * again; `load`, `note`, `confirm` and `fetch` are recorded.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { beforeEach, test } from "node:test";

import { fieldIds, render } from "./dom.mjs";
import { setClock } from "../../src/optjournal/static/format.js";
import { R } from "../../src/optjournal/static/replay-view.js";
import { S, pending } from "../../src/optjournal/static/state.js";
import { T, review, reviewView, trades, tradesView } from "../../src/optjournal/static/trades-view.js";
import { contractChips, legRow } from "../../src/optjournal/static/components.js";

/* The window the guard on unsaved text listens on, as what it listens for now;
   shell-drafts.test.mjs tests the guard through the page's own leaving. */
const listening = new Set();
Object.assign(globalThis, { addEventListener: (type) => listening.add(type),
  removeEventListener: (type) => listening.delete(type) });

const NOW = Date.parse("2026-10-15T15:00:00Z");
/* The rules block as `watchlist.rules_data` sends it, which test_frontend holds
   this file to. */
const RULES = JSON.parse(readFileSync(new URL("./watch-rules.json", import.meta.url), "utf8"));
/* The field kinds the server sends, which test_frontend holds to Python. */
const [TEXT, CHOICE, TRIGGER] = JSON.parse(readFileSync(new URL("./sent.json", import.meta.url),
  "utf8")).field_kinds;
/* Each tap in words of its own, apart from its key and its label. */
const TRIGGERS = [
  { key: "target", label: "Hit the profit target", tap: "on target" },
  { key: "time", label: "Time-based (approaching expiry)", tap: "near expiry" },
  { key: "other", label: "Other", tap: "something else" },
];
const ADHERENCE = [{ key: "yes", label: "yes" }, { key: "no", label: "no" }, { key: "na", label: "N/A" }];
/* The write-up form as `journal_data` sends it. */
const FIELDS = [
  ["plan_target", "entry", "Exit plan — target", TEXT],
  ["plan_invalidation", "entry", "Exit plan — invalidation", TEXT],
  ["entry_note", "entry", "Why this trade", TEXT],
  ["followed_target", "close", "Followed the target plan?", CHOICE],
  ["why_not_target", "close", "If not, why", TEXT],
  ["followed_invalidation", "close", "Followed the invalidation plan?", CHOICE],
  ["why_not_invalidation", "close", "If not, why", TEXT],
  ["exit_trigger", "close", "What actually took it off", TRIGGER],
  ["exit_trigger_other", "close", "Other — what", TEXT],
  ["lessons", "close", "Key lessons", TEXT],
  ["close_note", "close", "Closing notes", TEXT],
].map(([name, at, label, kind]) => ({ name, at, label, kind, hint: "" }));
const money = (base, native = null, ccy = null) => ({ base, native, ccy });

function leg(over = {}) {
  return {
    buy_sell: "SELL", action: "open", underlying_symbol: "CRWD", underlying: "CRWD",
    symbol: "CRWD  261120P00220000",
    strike: 220, expiry: "2026-11-20", put_call: "P", quantity: -1, avg_price: 4.23,
    currency: "USD", money: { proceeds: money(380.07) }, ...over,
  };
}
/* An event as the server sends it: `shape` names what its legs form, `kind` what
   it did, `label` the two for a reader, and an opening no realised P&L. */
function event(shape, kind = "open", over = {}) {
  const label = kind === "roll" ? "Roll" : kind === "close" ? `${shape} close` : shape;
  return { label, kind, shape, first_fill_at: "2026-10-14 10:38:17", order_ids: ["1310361346"],
    realized_pnl: kind === "open" ? null : money(0), pnl_estimated: false,
    orders: [{ legs: [leg()] }], ...over };
}
function lc(anchor, status, over = {}) {
  return {
    underlying: "GOOG", label: "Short put", status, anchor, links: [], link_candidates: [],
    rolls: 0,
    opened_at: "2026-09-24 10:00:00", closed_at: status === "closed" ? "2026-10-09 15:00:00" : null,
    realized_pnl: status === "closed" ? money(100) : null, unrealized: null,
    pnl_estimated: false, events: [], ...over,
  };
}

/* A replay with no bar stored, as the server sends one for every card's anchor. */
const unbarred = (key) => ({ key, underlying: "GOOG", currency: "USD", bars: "no", intraday: false,
  points: [], strikes: [], band: [], marks: [], fills: [], events: [],
  opened_ts: null, closed_ts: null });

let doc, draws, loads, notes, posted, reply;
const ctx = { draw: () => draw() };
function draw() { draws++; doc = render(trades(), { actions: [tradesView.actions], ctx }); }
function show(lcs, { journal = {}, ...view } = {}) {
  Object.assign(S, { tab: "trades", type: null, ccy: null });
  Object.assign(T, { tshow: "all", tsearch: "", topen: new Set(), jrnl: null, lnk: null,
    jdraft: {}, jfrom: {}, jstray: [], eventEditor: null, eventDraft: new Map() });
  R.replay = null;
  listening.clear();
  for (const [k, v] of Object.entries(view)) (k === "replay" ? R : k in T ? T : S)[k] = v;
  Object.assign(S, {
    state: {
      lifecycles: lcs, replays: Object.fromEntries(lcs.map((c) => [c.anchor, unbarred(c.anchor)])),
      fx: { base: "EUR", quotes: [] }, watch_rules: RULES,
      journal: { entries: {}, fields: FIELDS, triggers: TRIGGERS, adherence: ADHERENCE, orphans: [],
        orphan_links: [], ...journal },
    },
  });
  draw();
  draws = 0;
  return doc;
}
const $$ = (sel) => doc.querySelectorAll(sel);
const one = (sel) => doc.querySelector(sel);
const text = (el) => el.textContent.replace(/\s+/g, " ").trim();
const jrow = (anchor) => $$(".jrow").find((r) => r.querySelector(`[data-jopen="${anchor}"]`));
/* A handler that starts a write and does not return it: wait for the write's reload. */
const settled = () => new Promise((done) => setTimeout(done, 0));
const entry = (filed, over = {}) => ({ key: ["U1", filed], ...over });

beforeEach(() => {
  /* A story that fails while its write is out never ends that write, and its card
     would stay out for every story after it. */
  pending.clear();
  draws = 0; loads = 0; notes = []; posted = []; reply = null;
  ctx.load = async () => { loads++; draw(); };
  ctx.note = (said, kind) => notes.push([kind, said]);
  globalThis.confirm = () => true;
  /* The server as it answers: a link reply, or the entry as stored after a merge on
     key presence, which is null once every field is empty. */
  globalThis.fetch = async (path, opts = {}) => {
    const body = JSON.parse(opts.body);
    posted.push({ path, body });
    if (reply) return { ok: true, json: async () => (typeof reply === "function" ? reply() : reply) };
    if (path === "/api/links") {
      return { ok: true, json: async () => ({ ok: true, ...(body.unlink ? { removed: true } : {}) }) };
    }
    const { anchor, shows, ...values } = body;
    const was = S.state.journal.entries[anchor] || entry(anchor);
    const merged = { ...was, ...values };
    const kept = Object.entries(merged).some(([k, v]) =>
      !["key", "fill", "order"].includes(k) && v);
    return { ok: true, json: async () => ({ ok: true, entry: kept ? merged : null }) };
  };
  setClock({ now: NOW / 1000, today: "2026-10-15", zone: "America/New_York" });
});

test("an open row's card and the empty row span every column the header draws", () => {
  show([lc("a", "open")], { topen: new Set(["a"]) });
  const cols = $$("thead th").length;
  assert.equal(Number(one("tr.ldrawer td").getAttribute("colspan")), cols);
  show([lc("a", "open")], { tsearch: "ZZZ" });
  assert.equal(Number(one("td.empty").getAttribute("colspan")), cols);
});

test("a rolled position says how often beside its name, and a plain one says nothing", () => {
  show([lc("1", "closed", { rolls: 3 }), lc("2", "open", { rolls: 1 }),
    lc("3", "open", { rolls: 2 }), lc("4", "closed")]);
  const said = Object.fromEntries($$("tr[data-topen]").map((tr) => {
    const mark = tr.querySelector(".rolls");
    return [tr.dataset.topen, mark && [text(mark), mark.getAttribute("role"),
      mark.getAttribute("aria-label"), mark.getAttribute("title")]];
  }));
  /* "so far" while it is open, since it can roll again. The sentence is the
     tooltip and the accessible name alike, which an element names by
     `aria-label` only with a role. */
  assert.deepEqual(said, {
    1: ["3", "img", "Rolled 3 times", "Rolled 3 times"],
    2: ["1", "img", "Rolled once so far", "Rolled once so far"],
    3: ["2", "img", "Rolled twice so far", "Rolled twice so far"],
    4: null,
  });
  const first = (anchor) => text($$("tr[data-topen]").find((tr) =>
    tr.dataset.topen === anchor).querySelectorAll("td")[0]);
  assert.deepEqual([first("1"), first("4")], ["▸ GOOG 3", "▸ GOOG"]);
});

test("an empty list names the trade type in view, whichever the control chose", () => {
  for (const label of ["Equities", "0DTE", "Options"]) {
    show([]);
    S.state.trade_type_label = label;
    draw();
    assert.equal(text(one(".card .empty")), `No positions in ${label}`);
  }
});

test("a position opened before the archive is dated pre-archive, as optjournal history says", () => {
  show([lc("1", "closed", { opened_at: null }), lc("2", "open", { opened_at: null }),
    lc("3", "open")]);
  const dates = Object.fromEntries($$("tr[data-topen]").map((tr) =>
    [tr.dataset.topen, text(tr.querySelectorAll("td")[3])]));
  assert.deepEqual(dates, { 1: "pre-archive to 9 Oct", 2: "pre-archive", 3: "since 24 Sep" });
});

test("a closed row shows its return on the premium, signed; one with no premium, none", () => {
  show([lc("1", "closed", { return_pct: 72.4 }), lc("2", "closed", { return_pct: -140 }),
    lc("3", "closed", { return_pct: null }),
    lc("5", "closed", { return_pct: 12, pnl_estimated: true })]);
  const col = $$("thead th").findIndex((th) => text(th) === "Return");
  assert.ok(col > 0, "the header names the column");
  const cell = (a) => one(`tr[data-topen="${a}"]`).querySelectorAll("td")[col];
  assert.deepEqual(["1", "2", "3"].map((a) => text(cell(a))), ["+72%", "−140%", ""]);
  assert.equal(cell("1").querySelector(".pos") !== null, true);
  assert.equal(cell("2").querySelector(".neg") !== null, true);
  assert.equal(text(cell("5")), "≈+12%", "an estimated P&L marks its return too");
});

test("an open row's return says it is so far and names the statement its mark is from", () => {
  show([lc("1", "open", { return_pct: 45.2, marked_on: "2026-12-09", unrealized: money(-127) }),
    lc("2", "open", { return_pct: null, marked_on: null })]);
  const col = $$("thead th").findIndex((th) => text(th) === "Return");
  const cell = (a) => one(`tr[data-topen="${a}"]`).querySelectorAll("td")[col];
  assert.equal(text(cell("1")), "+45%");
  assert.match(cell("1").querySelector(".sofar").getAttribute("title"), /So far, not final.*9 Dec/);
  assert.equal(text(cell("2")), "");
});

test("an estimated P&L marks the return made of it on an open row and on its step's chip", () => {
  show([lc("1", "open", { return_pct: 12, marked_on: "2026-12-09", pnl_estimated: true,
    realized_pnl: money(50), unrealized: money(10), events: [event("Short put"),
      event("Short put", "close", { realized_pnl: money(50), return_pct: 12,
        pnl_estimated: true })] })], { topen: new Set(["1"]) });
  const col = $$("thead th").findIndex((th) => text(th) === "Return");
  assert.equal(text(one('tr[data-topen="1"]').querySelectorAll("td")[col]), "≈+12%");
  assert.equal(text(one(".grp .gret")), "≈+12%", "the chip reads as final");
  assert.equal(text($$(".grp .gh")[1]).replace(/^.* — \S+ ?/, ""), "≈+12%≈+€50.00",
    "the money keeps its own mark");
});

test("a roll's and a close's line carry their own return beside what they booked", () => {
  show([lc("1", "closed", { events: [event("Short put"),
    event("Short put", "roll", { realized_pnl: money(-585), return_pct: -84 }),
    event("Short put", "close", { realized_pnl: money(597), return_pct: 61.8 })] })],
  { topen: new Set(["1"]) });
  assert.deepEqual($$(".grp .gh").map((h) => text(h).replace(/^.* — \S+ ?/, "")),
    ["", "−84%−€585.00", "+62%+€597.00"]);
  assert.deepEqual($$(".grp .gret").map((c) => c.className.split(" ").at(-1)), ["neg", "pos"]);
});

test("a row opens its card and closing it closes the replay and editors it held", () => {
  show([lc("7", "closed")], { journal: { entries: { 7: entry("7") } } });
  one("tr[data-topen]").fire("click");
  assert.equal(draws, 1);
  assert.ok(T.topen.has("7") && one("tr.ldrawer"), "the card is drawn under its row");
  R.replay = "7";
  Object.assign(T, { jrnl: "7", lnk: "7" });
  one("tr[data-topen]").fire("click");
  assert.deepEqual([T.topen.has("7"), R.replay, T.jrnl, T.lnk], [false, null, null, null]);
  assert.equal(one("tr.ldrawer"), null);
});

test("a row opens its card on Enter and closes it on Space, pressed on the row, as a button does", () => {
  show([lc("7", "closed")]);
  let prevented = 0;
  const key = (k) => one("tr[data-topen]").fire("keydown", { key: k, preventDefault: () => prevented++ });
  key("Enter");
  assert.ok(one("tr.ldrawer"), "Enter on the row did not open its card");
  key(" ");
  assert.equal(one("tr.ldrawer"), null, "Space on the row did not close its card");
  assert.equal(prevented, 2);
});

test("a card's replay button opens its replay and closes it", () => {
  show([lc("7", "closed")], { topen: new Set(["7"]) });
  S.state.scheduler = { scheduled: true,
    jobs: [{ role: "prices", label: "daily prices", schedule: "each weekday" }] };
  draw();
  one("button[data-replay]").fire("click");
  assert.ok(one('[data-rpanel="7"]'), "the button opened no replay");
  one("button[data-replay]").fire("click");
  assert.equal(one('[data-rpanel="7"]'), null, "the button closed no replay");
});

test("a replay Holdings opened opens its card on Trades, so the tab shows the chart the URL names", () => {
  show([lc("7", "open")]);
  S.state.scheduler = { scheduled: true,
    jobs: [{ role: "prices", label: "daily prices", schedule: "each weekday" }] };
  R.replay = "7";
  S.tab = "positions";
  tradesView.url.heal();
  assert.equal(T.topen.has("7"), false, "Holdings draws the chart under its own row");
  S.tab = "trades";
  tradesView.url.heal();
  draw();
  const hs = new URLSearchParams();
  tradesView.url.write(hs);
  assert.equal(hs.get("replay"), "7");
  assert.ok(one('[data-rpanel="7"]'), "the card holding it is open, as a reload of this URL opens it");
});

test("the open replay's card is drawn whatever the list's view or search would hide", () => {
  for (const view of [{ tshow: "closed" }, { tsearch: "TSLA" }]) {
    show([lc("7", "open"), lc("8", "closed")], view);
    S.state.scheduler = { scheduled: true,
      jobs: [{ role: "prices", label: "daily prices", schedule: "each weekday" }] };
    R.replay = "7";
    tradesView.url.heal();
    draw();
    assert.ok(one('[data-rpanel="7"]'), `the chart the URL names is drawn under ${JSON.stringify(view)}`);
  }
  assert.deepEqual($$("tr[data-topen]").map((tr) => tr.dataset.topen), ["7"],
    "the search still hides every other row");
});

test("closing a card with an unsaved write-up asks first, and keeps the text when told no", () => {
  show([lc("7", "closed")], { topen: new Set(["7"]), jrnl: "7", jdraft: { 7: { lessons: "half" } } });
  let asked = 0;
  globalThis.confirm = () => (asked++, false);
  one("tr[data-topen]").fire("click");
  assert.equal(asked, 1);
  assert.deepEqual([T.topen.has("7"), T.jdraft[7]], [true, { lessons: "half" }]);
  globalThis.confirm = () => true;
  one("tr[data-topen]").fire("click");
  assert.deepEqual([T.topen.has("7"), T.jdraft[7], T.jrnl], [false, undefined, null]);
});

test("the list's views, its search and its Show all write the list's state and redraw", () => {
  show([lc("1", "open", { underlying: "CRWD" }), lc("2", "closed")]);
  one("[data-tshow=closed]").fire("click");
  assert.equal(T.tshow, "closed");
  assert.deepEqual($$("tr[data-topen]").map((tr) => tr.dataset.topen), ["2"]);
  const box = one("#tsearch");
  assert.equal(box.getAttribute("maxlength"), null,
    "a search can combine a strategy, a ticker, a strike and a date");
  box.value = "crw";
  box.fire("input");
  assert.equal(T.tsearch, "crw");
  assert.match(text(one("td.empty")), /^No closed position matches “CRW”\./);
  one("[data-tclear]").fire("click");
  assert.deepEqual([T.tshow, T.tsearch, $$("tr[data-topen]").length], ["all", "", 2]);
});

test("trade search combines strategy, disposition, rolls, dates and exact strikes", () => {
  const rolled = lc("1", "closed", { rolls: 2, dispositions: ["ASSIGNED"],
    label: "Cash-secured put", events: [event("Short put")], leaps: true });
  const plain = lc("2", "open", { underlying: "GOOGL", rolls: 1, label: "Short call",
    events: [event("Short call","open",{orders:[{legs:[leg({put_call:"C"})]}]}), event("Roll","roll")] });
  const cases = [
    ["rolled puts assigned 220.00 2026-11", ["1"]], ["cash-secured LEAPS", ["1"]],
    ["rolled short puts", ["1"]], ["rolled puts", ["2","1"]],
    ["Nov 220", ["2","1"]], ["22", []], ["expired GOOG", []], ["googl", ["2"]],
  ];
  for (const [query, expected] of cases) {
    show([rolled, plain], { tsearch: query });
    assert.deepEqual($$("tr[data-topen]").map(tr=>tr.dataset.topen), expected, query);
  }
});

test("a card says what each event did, keeps its order ids in a tooltip, and draws its legs", () => {
  show([lc("7", "closed", {
    underlying: "CRWD", events: [
      event("Short put"),
      event("Short put", "close", { order_ids: ["1", "2"], realized_pnl: money(55.5),
        orders: [{ legs: [leg({ buy_sell: "BUY", action: "close" })] }, { legs: [leg()] }] }),
      event("Put calendar", "roll"),
    ],
  })], { topen: new Set(["7"]) });
  const heads = $$(".ldrawer .grp .gl");
  assert.deepEqual(heads.map((gl) => gl.textContent), ["14 Oct — Opened", "14 Oct — Closed", "14 Oct — Roll"]);
  assert.deepEqual(heads.map((gl) => gl.getAttribute("title")), ["order 1310361346", "orders 1, 2", "order 1310361346"]);
  assert.deepEqual($$(".ldrawer .grp").map((g) => g.querySelectorAll(".leg").length), [1, 2, 1]);
  assert.ok(!text(one(".ldrawer")).includes("1310361346"), "an order id is in the visible text");
  assert.deepEqual($$(".ldrawer .grp").map((g) => g.querySelectorAll(".gh .fig").length), [0, 1, 1],
    "an event that closed nothing states no realised figure");
});

test("an event whose orders the statement gave no id says so in its tooltip", () => {
  show([lc("t:9", "open", { events: [event("Short put", "open", { order_ids: [] })] })],
    { topen: new Set(["t:9"]) });
  assert.equal(one(".ldrawer .grp .gl").getAttribute("title"), "no order id");
});

test("only a close of the card's own shape reads Closed", () => {
  show([lc("7", "closed", { label: "Strangle", events: [
    event("Strangle"), event("Strangle", "roll"), event("Short call", "close"),
    event("Strangle", "close")] })],
  { topen: new Set(["7"]) });
  assert.deepEqual($$(".ldrawer .grp .gl").map((gl) => gl.textContent),
    ["14 Oct — Opened", "14 Oct — Roll", "14 Oct — Short call close", "14 Oct — Closed"]);
});

test("a card whose first event did not open captions its events by what each did", () => {
  const heads = () => $$(".ldrawer .grp .gl").map((gl) => gl.textContent);
  show([lc("7", "closed", { events: [event("Short put", "close")] })],
    { topen: new Set(["7"]) });
  assert.deepEqual(heads(), ["14 Oct — Closed"]);
  show([lc("8", "open", { label: "Put calendar", events: [event("Put calendar", "roll"),
    event("Put calendar", "close")] })], { topen: new Set(["8"]) });
  assert.deepEqual(heads(), ["14 Oct — Roll", "14 Oct — Closed"]);
});

test("a fill shows the cash it moved, signed and in the text colour, as charged where it can", () => {
  S.state = { fx: { base: "EUR", quotes: [{ code: "USD", per_base: 1.13, source: "position snapshot", as_of: "2026-10-14" }] } };
  S.ccy = null;
  const flow = (html) => render(html).querySelectorAll(".leg .fig").at(-1);
  const sold = flow(legRow(leg()));
  const bought = flow(legRow(leg({ buy_sell: "BUY", action: "close", money: { proceeds: money(-537.88) } })));
  assert.deepEqual([sold.textContent, bought.textContent], ["+€380.07", "−€537.88"]);
  for (const fig of [sold, bought]) assert.doesNotMatch(fig.className, /\b(pos|neg)\b/);
  S.ccy = "USD";
  assert.equal(flow(legRow(leg({ money: { proceeds: money(336.35, 380.07, "USD") } }))).textContent, "+$380.07");
});

test("a leg with a strategy label wedged in is the six-column variant", () => {
  S.state = { fx: { base: "EUR", quotes: [] } };
  const plain = render(legRow(leg())).querySelector(".leg");
  const ctx = render(legRow(leg(), '<span class="dim">Strangle</span>')).querySelector(".leg");
  assert.deepEqual([plain.className, plain.children.length], ["leg", 5]);
  assert.deepEqual([ctx.className, ctx.children.length], ["leg", 6]);
});

test("a contract keeps a half strike, a whole one bare, and a stock only its name", () => {
  const chips = (ctr) => render(contractChips(ctr));
  const half = chips({ underlying: "NVDA", strike: 267.5, expiry: "2026-03-20", put_call: "p" });
  assert.equal(half.querySelector(".kstrike").textContent, "267.5");
  assert.equal(half.querySelector(".kchip.put").textContent, "P");
  assert.equal(chips({ underlying: "NVDA", strike: 268, expiry: "2026-03-20", put_call: "C" })
    .querySelector(".kstrike").textContent, "268");
  const stock = chips({ underlying: "AAPL", strike: null, expiry: null });
  assert.equal(stock.querySelector(".mono").textContent, "AAPL");
  assert.equal(stock.querySelectorAll(".kchip").length, 0);
});

test("a closed card asks why it came off in one tap, and a second tap on the choice clears it", async () => {
  show([lc("7", "closed"), lc("8", "open")], {
    topen: new Set(["7", "8"]),
    journal: { entries: { 7: entry("7", { exit_trigger: "time" }) } },
  });
  const closed = jrow("7"), open = jrow("8");
  assert.deepEqual(closed.querySelectorAll("[data-jtrig]").map((b) => [b.dataset.jtrig, text(b)]),
    TRIGGERS.map((t) => [t.key, t.tap]), "each chip names its trigger by its tap");
  assert.deepEqual(closed.querySelectorAll("[data-jtrig][aria-pressed=true]").map((b) => b.dataset.jtrig), ["time"]);
  assert.match(text(closed), /Why it came off:/);
  assert.doesNotMatch(text(closed), /not written up/);
  assert.match(text(open), /not written up/);
  assert.equal(open.querySelectorAll("[data-jtrig]").length, 0);
  await one('[data-jtrig=target][data-anchor="7"]').fire("click");
  assert.equal(one('[data-jtrig=target][data-anchor="7"]').getAttribute("aria-pressed"), "true");
  assert.equal(S.state.journal.entries[7].exit_trigger, "time",
    "the write is drawn over the payload, which stays the server's last reply");
  await one('[data-jtrig=target][data-anchor="7"]').fire("click");
  assert.deepEqual(posted.map((p) => p.body), [
    { anchor: "7", shows: ["U1", "7"], exit_trigger: "target" },
    { anchor: "7", shows: ["U1", "7"], exit_trigger: "" },
  ]);
  assert.equal(loads, 2);
});

test("a tap takes the place of the trigger drafted in the open editor, so Save sends the tapped one", async () => {
  show([lc("7", "closed")], { topen: new Set(["7"]), jrnl: "7" });
  type("#j-exit_trigger", "time");
  type("#j-lessons", "kept");
  await one('[data-jtrig=target][data-anchor="7"]').fire("click");
  assert.deepEqual([T.jdraft[7], one("#j-exit_trigger").value], [{ lessons: "kept" }, "target"]);
  await one("[data-jsave]").fire("click");
  assert.deepEqual([posted[1].body.exit_trigger, posted[1].body.lessons], ["target", "kept"]);
});

test("a closed card's badge counts the words its entry says it holds, an open card's every field it fills", () => {
  const both = { exit_trigger: "time", lessons: "sized right", plan_target: "half",
                 filled: 3, written: 2 };
  show([lc("7", "closed"), lc("8", "open")], {
    topen: new Set(["7", "8"]),
    journal: { entries: { 7: entry("7", both), 8: entry("8", both) } },
  });
  const badge = (anchor) => text(jrow(anchor).querySelector(".pill.ok"));
  assert.deepEqual([badge("7"), badge("8")], ["written up 2", "written up 3"],
    "the closed card shows its trigger as the pressed chip, so its badge leaves it out");
  assert.equal(text(jrow("7").querySelector("[data-jopen]")), "edit the write-up");
  show([lc("7", "closed")], { topen: new Set(["7"]),
    journal: { entries: { 7: entry("7", { exit_trigger: "time", filled: 1, written: 0 }) } } });
  assert.deepEqual([jrow("7").querySelector(".pill.ok"), text(jrow("7").querySelector("[data-jopen]"))],
    [null, "write this up"], "a tap alone is not a write-up");
});

test("one press opens one editor, the pressed card's, where one GTC order opened two cards", () => {
  /* GTC 5040 opened A, then filled again a week later and opened B. The server
     files A under the order and B under its own first fill (test_journal_keys). */
  const gtc = (anchor, status) => lc(anchor, status, { underlying: "QQQ", label: "Long call" });
  show([gtc("5040", "closed"), gtc("t:t3", "open")], { topen: new Set(["5040", "t:t3"]) });
  one('[data-jopen="t:t3"]').fire("click");
  assert.deepEqual($$("#j-entry_note").map((box) => box.dataset.subject), ["t:t3"]);
});

test("an unsaved write-up is held as it is typed, drawn again, and marked as the reader's", () => {
  show([lc("7", "closed")], {
    topen: new Set(["7"]), jrnl: "7", journal: { entries: { 7: entry("7", { lessons: "first" }) } },
  });
  assert.equal(one("#j-lessons").textContent, "first");
  const box = one("#j-lessons");
  box.value = "took it at half";
  box.fire("input");
  assert.deepEqual(T.jdraft, { 7: { lessons: "took it at half" } });
  draw();
  assert.equal(one("#j-lessons").textContent, "took it at half");
  assert.ok("bound" in one("#j-lessons").dataset, "the preserver would put the old text back");
});

test("every field is one element with an id, naming its decision, with the payload's vocabulary", () => {
  show([lc("7", "closed")], {
    topen: new Set(["7"]), jrnl: "7",
    journal: { triggers: [{ key: "drift", label: "Drifted out of the plan", tap: "drift" }] },
  });
  const fields = $$("[data-jdraft]");
  assert.ok(fields.length > 0 && fields.every((el) => el.id === `j-${el.dataset.jdraft}`
    && el.dataset.subject === "7" && "bound" in el.dataset
    && ["TEXTAREA", "SELECT"].includes(el.tagName)));
  assert.equal($$(".jform input").length, 0, "a radio has no id for the preserver to key on");
  const options = (id) => one(id).querySelectorAll("option").map((o) => o.textContent);
  assert.deepEqual(options("#j-exit_trigger"), ["—", "Drifted out of the plan"]);
  assert.deepEqual(options("#j-followed_target"), ["—", "yes", "no", "N/A"]);
});

test("a save posts every field by its id; a failure keeps the editor, the draft and the text", async () => {
  const press = async (answer) => {
    show([lc("7", "closed")], { topen: new Set(["7"]), jrnl: "7" });
    const ids = $$(".jform [data-subject]").map((el) => el.id);
    for (const id of ids) one(`#${id}`).value = id === "j-lessons" ? "kept" : "";
    one("#j-lessons").fire("input");
    globalThis.fetch = async (path, opts) => { posted.push(JSON.parse(opts.body)); return answer(); };
    posted = []; loads = 0; notes = [];
    await one("[data-jsave]").fire("click");
    return { ids, open: T.jrnl, draft: T.jdraft[7] ?? null, loads, notes, button: one("[data-jsave]") };
  };
  for (const answer of [() => { throw new Error("offline"); },
    () => ({ json: async () => ({ ok: false, message: "refused" }) })]) {
    const failed = await press(answer);
    assert.deepEqual([failed.open, failed.draft, failed.loads], ["7", { lessons: "kept" }, 0]);
    assert.equal(failed.notes.length, 1);
    assert.match(failed.notes[0][1], /still on screen/);
    assert.equal(failed.button.disabled, false, "the Save button is handed back");
  }
  const done = await press(() => ({ ok: true, json: async () => ({ ok: true, entry: {} }) }));
  assert.deepEqual([done.open, done.draft, done.loads], [null, null, 1]);
  const { anchor, shows, ...values } = posted[0];
  assert.deepEqual([anchor, shows, values.lessons], ["7", null, "kept"]);
  assert.deepEqual(Object.keys(values).sort(), done.ids.map((id) => id.slice(2)).sort());
});

test("a save with nothing typed closes its editor, as one that leaves nothing typed does", async () => {
  show([lc("7", "closed")], { topen: new Set(["7"]), jrnl: "7",
    journal: { entries: { 7: entry("7", { lessons: "as stored" }) } } });
  await one("[data-jsave]").fire("click");
  assert.deepEqual([posted.map(({ body }) => body.lessons), T.jrnl, notes],
    [["as stored"], null, [["ok", "Written up."]]]);
});

/* The server holding its reply until `release()`: what a write looks like while it is
   out. It answers with the entry as stored, or with `refusal` where one is given. */
function hold(refusal = null) {
  let release;
  const gate = new Promise((done) => { release = done; });
  globalThis.fetch = async (path, opts) => {
    const body = JSON.parse(opts.body);
    posted.push(body);
    await gate;
    if (refusal) return { ok: true, json: async () => refusal };
    const { anchor, shows, ...values } = body;
    return { ok: true, json: async () => ({ ok: true, entry: { ...entry(anchor), ...values } }) };
  };
  return () => release();
}
const type = (id, value) => { one(id).value = value; one(id).fire("input"); };

test("a save clears only the text it sent, so what is typed while it is out stays in the editor", async () => {
  show([lc("7", "closed")], { topen: new Set(["7"]), jrnl: "7" });
  type("#j-plan_target", "half the credit");
  type("#j-lessons", "first thought");
  const release = hold();
  const saving = one("[data-jsave]").fire("click");
  await settled();
  type("#j-lessons", "first thought, and a second sentence typed while it saves");
  release();
  await saving;
  assert.equal(posted[0].lessons, "first thought");
  assert.deepEqual(T.jdraft[7], { lessons: "first thought, and a second sentence typed while it saves" },
    "the sent target is stored and its draft gone; the later sentence is the reader's still");
  assert.equal(T.jrnl, "7", "the editor stays open on the text that is not saved");
  assert.equal(one("#j-lessons").textContent, "first thought, and a second sentence typed while it saves");
  assert.equal(one("#j-plan_target").textContent, "half the credit", "drawn from what the server stored");
});

/* The payload in hand, as a reload brings it with `journal`, `lifecycles` and any
   other key changed, healed and drawn as the shell's draw does. */
const reloaded = ({ entries = S.state.journal.entries, lifecycles = S.state.lifecycles,
  ...changed } = {}) => {
  S.state = { ...S.state, ...changed, lifecycles, journal: { ...S.state.journal, entries } };
  tradesView.url.heal();
  draw();
};
const strays = () => $$(".note").filter((n) => n.querySelector("[data-jstray],[data-jdrop]"))
  .map(text);

test("a save whose reload lands before its reply keeps as a draft only what it did not send", async () => {
  show([lc("7", "closed")], { topen: new Set(["7"]), jrnl: "7" });
  type("#j-lessons", "first thought");
  const release = hold();
  const saving = one("[data-jsave]").fire("click");
  await settled();
  reloaded({ entries: { 7: entry("7", { lessons: "first thought" }) } });
  type("#j-close_note", "typed after the reload");
  release();
  await saving;
  assert.deepEqual(T.jdraft[7], { close_note: "typed after the reload" },
    "typed on over the row the save made, so the save settles what it sent");
  reloaded({ entries: { 7: entry("7", { lessons: "rewritten in another window" }) } });
  assert.equal(one("#j-lessons").textContent, "rewritten in another window");
});

test("a draft whose card shows another row since it began is listed with its text and saved nowhere until discarded", async () => {
  show([lc("30", "closed")], { topen: new Set(["30"]), jrnl: "30" });
  type("#j-lessons", "mine");
  reloaded({ entries: { 30: entry("t:y1", { lessons: "theirs" }) } });
  assert.equal(one("#j-lessons").textContent, "theirs", "the draft is drawn over another row");
  assert.deepEqual(strays(), ["GOOG Short put · opened 24 Sep Key lessons: mine Discard"]);
  globalThis.confirm = () => false;
  await one("[data-jstray]").fire("click");
  assert.equal(strays().length, 1, "discarded without asking");
  globalThis.confirm = () => true;
  await one("[data-jstray]").fire("click");
  assert.deepEqual([strays(), T.jstray, T.jdraft, listening.has("beforeunload")],
    [[], [], {}, false], "nothing is left to lose, so leaving stops asking");
});

test("a draft whose card the list leaves out is listed, and is back in its editor with the card", async () => {
  const both = [lc("7", "closed"), lc("8", "closed", { underlying: "META" })];
  show(both, { topen: new Set(["7"]), jrnl: "7" });
  type("#j-lessons", "kept");
  reloaded({ lifecycles: [both[1]] });
  assert.deepEqual(strays(), ["GOOG Short put · opened 24 Sep Key lessons: kept Discard"]);
  reloaded({ lifecycles: both });
  assert.deepEqual([strays(), one("#j-lessons").textContent], [[], "kept"]);
  reloaded({ lifecycles: [both[1]] });
  await one('[data-jdrop="7"]').fire("click");
  assert.deepEqual([strays(), T.jdraft, listening.has("beforeunload")], [[], {}, false],
    "nothing is left to lose, so leaving stops asking");
});

/* Text typed on card `anchor`'s editor, opened for it. */
const typeOn = (anchor, value, field = "#j-lessons") => {
  T.topen.add(anchor); T.jrnl = anchor; draw(); type(field, value);
};
/* Each listed draft by the underlying of the card it was typed on. */
const listedBy = () => strays().map((s) => s.split(" ")[0]);

test("drafts on two cards that trade rows are both kept, the one whose new card holds a draft listed", () => {
  const x = entry("t:x1", { lessons: "x stored" }), w = entry("t:w1", { lessons: "w stored" });
  show([lc("30", "closed"), lc("40", "closed", { underlying: "META" })],
    { journal: { entries: { 30: x, 40: w } } });
  typeOn("30", "typed over x");
  typeOn("40", "typed over w");
  reloaded({ entries: { 30: w, 40: x } });
  const kept = [...Object.values(T.jdraft), ...T.jstray.map((st) => st.draft)];
  assert.deepEqual(kept.map((d) => d.lessons).sort(), ["typed over w", "typed over x"],
    "neither text is lost");
  assert.deepEqual([T.jdraft, T.jfrom[30]?.key, T.jrnl, one("#j-lessons").textContent],
    [{ 30: { lessons: "typed over w" } }, w.key, "30", "typed over w"],
    "40's draft goes with w's row to 30, and its editor with it");
  assert.deepEqual(strays(), ["GOOG Short put · opened 24 Sep Key lessons: typed over x Discard"],
    "30's, typed over x, is listed: x's card, 40, held a draft of its own when it was placed");
});

test("a listed draft prints what was typed, the card it was typed on and the trade type it was typed under, as text", () => {
  const typed = '<img src=x onerror="alert(1)"><i>half</i> & "q"';
  const cards = [lc("30", "closed", { underlying: "<i>GOOG</i>", label: "<em>Short</em> put" }),
    lc("40", "closed", { underlying: "META" })];
  show(cards);
  Object.assign(S.state, { trade_type: "all", trade_type_label: "<u>All</u> trades" });
  typeOn("30", typed);
  typeOn("40", "left out");
  reloaded({ entries: { 30: entry("t:y1", { lessons: "theirs" }) }, lifecycles: [cards[0]],
    trade_type: "equities", trade_type_label: "Equities" });
  const notes = $$(".note").filter((n) => n.querySelector("[data-jstray],[data-jdrop]"));
  assert.deepEqual(notes.map((n) => ["img", "i", "em", "u"].map((tag) => n.querySelectorAll(tag).length)),
    [[0, 0, 0, 0], [0, 0, 0, 0]]);
  assert.deepEqual(notes.map(text), [
    `<i>GOOG</i> <em>Short</em> put · opened 24 Sep Key lessons: ${typed} Discard`,
    "META Short put · opened 24 Sep Key lessons: left out Typed under <u>All</u> trades: choose "
    + "it again to bring back its card, with this text in its editor. Discard"]);
});

test("Discard asks, then drops only the draft it is pressed on", async () => {
  const cards = [lc("30", "closed"), lc("40", "closed", { underlying: "META" }),
    lc("50", "closed", { underlying: "TSLA" }), lc("60", "closed", { underlying: "AMD" })];
  show(cards);
  typeOn("30", "first");
  typeOn("40", "second");
  typeOn("60", "left out");
  typeOn("50", "in its editor");
  reloaded({ lifecycles: cards.slice(0, 3), entries: { 30: entry("t:y1", { lessons: "theirs" }),
    40: entry("t:y2", { lessons: "theirs too" }) } });
  assert.deepEqual(listedBy(), ["GOOG", "META", "AMD"]);
  let asked = 0;
  globalThis.confirm = () => (asked++, false);
  await $$("[data-jstray]")[1].fire("click");
  await one('[data-jdrop="60"]').fire("click");
  assert.deepEqual([asked, listedBy()], [2, ["GOOG", "META", "AMD"]], "told no, both stay");
  globalThis.confirm = () => true;
  await $$("[data-jstray]")[1].fire("click");
  assert.deepEqual(listedBy(), ["GOOG", "AMD"]);
  await one('[data-jdrop="60"]').fire("click");
  assert.deepEqual(listedBy(), ["GOOG"]);
  assert.deepEqual(T.jdraft, { 50: { lessons: "in its editor" } }, "the draft in an editor stays");
});

test("a draft that emptied a field, on a card that shows another row since, is dropped and leaving stops asking", () => {
  show([lc("30", "closed")], { journal: { entries: { 30: entry("t:x1", { lessons: "x" }) } } });
  typeOn("30", "");
  assert.ok(listening.has("beforeunload"), "emptying a stored field is text the server does not hold");
  reloaded({ entries: { 30: entry("t:y1", { lessons: "theirs" }) } });
  assert.deepEqual([strays(), T.jstray, T.jdraft, listening.has("beforeunload")], [[], [], {}, false]);
});

test("the drafts not saved say how to keep one, and one the trade type leaves out names the type it was typed under", () => {
  const both = [lc("30", "closed"), lc("40", "closed", { underlying: "META" })];
  show(both);
  Object.assign(S.state, { trade_type: "all", trade_type_label: "All trades" });
  typeOn("30", "typed over nothing");
  typeOn("40", "left out");
  reloaded({ entries: { 30: entry("t:y1", { lessons: "theirs" }) }, lifecycles: [both[0]] });
  assert.equal(text(one(".card .sub")), "2 drafts, kept as typed. To keep a draft, copy its "
    + "text into a card's write-up and save it there.");
  assert.deepEqual(strays(), ["GOOG Short put · opened 24 Sep Key lessons: typed over nothing Discard",
    "META Short put · opened 24 Sep Key lessons: left out Discard"],
    "a card a statement since leaves out is not one a trade type brings back");
  reloaded({ lifecycles: [], trade_type: "equities", trade_type_label: "Equities" });
  assert.deepEqual(strays(), ["GOOG Short put · opened 24 Sep Key lessons: typed over nothing Discard",
    "META Short put · opened 24 Sep Key lessons: left out Typed under All trades: choose it "
    + "again to bring back its card, with this text in its editor. Discard"]);
});

test("a draft typed back to what its card holds is not listed when the list leaves the card out", () => {
  show([lc("30", "closed"), lc("40", "closed", { underlying: "META" })],
    { journal: { entries: { 30: entry("t:x1", { lessons: "x" }) } } });
  typeOn("30", "y");
  typeOn("30", "x");
  reloaded({ lifecycles: [lc("40", "closed", { underlying: "META" })] });
  assert.deepEqual(strays(), []);
});

test("a listed draft typed over a row stays listed while its card's editor is open on no row", () => {
  show([lc("40", "closed", { underlying: "META" })],
    { journal: { entries: { 40: entry("t:y1", { lessons: "Y lesson" }) } } });
  typeOn("40", "typed over Y");
  reloaded({ entries: {} });
  assert.deepEqual([strays(), T.jrnl, one("#j-lessons").textContent, T.jdraft],
    [["META Short put · opened 24 Sep Key lessons: typed over Y Discard"], "40", "", {}],
    "a row deleted since is not the one a Save there would write");
});

test("a listed draft typed over no row does not take its card's editor from a draft typed there since", async () => {
  const z = lc("30", "closed"), y = lc("100", "closed", { underlying: "META" });
  const Y = entry("t:y1", { lessons: "Y lesson" });
  show([z, y], { journal: { entries: { 100: Y } } });
  typeOn("30", "typed over nothing");
  reloaded({ lifecycles: [z], entries: { 30: Y } });
  type("#j-lessons", "typed over Y");
  const release = hold();
  const saving = one("[data-jsave]").fire("click");
  await settled();
  reloaded({ lifecycles: [z, y], entries: { 100: Y } });
  const kept = [...Object.values(T.jdraft), ...T.jstray.map((st) => st.draft)];
  assert.deepEqual(kept.map((d) => d.lessons).sort(), ["typed over Y", "typed over nothing"],
    "the save is out on 30 and its draft stays there, so the listed one waits");
  release();
  await saving;
});

test("a draft typed over no row never moves to a card a save since left with no row", async () => {
  const x = entry("t:x1", { lessons: "x" });
  show([lc("30", "closed"), lc("40", "closed", { underlying: "META" })],
    { journal: { entries: { 40: x } } });
  typeOn("30", "typed on 30");
  let drop;
  globalThis.fetch = async (path, opts) => {
    const body = JSON.parse(opts.body);
    if (body.anchor === "30") { await new Promise((done) => { drop = done; }); throw new Error("dropped"); }
    return { ok: true, json: async () => ({ ok: true, entry: null }) };
  };
  const saving = one('[data-jsave="30"]').fire("click");
  await settled();
  /* The server stored 30's save, and a reload shows it before the reply is lost. */
  reloaded({ entries: { 30: entry("t:z1", { lessons: "typed on 30" }), 40: x } });
  typeOn("40", "");
  await one('[data-jsave="40"]').fire("click");
  /* 30's reply is lost while 40's reload is still out: drawn over the payload 40's
     save was written over. */
  drop();
  await saving;
  tradesView.url.heal();
  draw();
  assert.deepEqual([T.jdraft, strays()],
    [{}, ["GOOG Short put · opened 24 Sep Key lessons: typed on 30 Discard"]],
    "40, emptied by its own save, was never what it was typed over; a save whose reply "
    + "was lost cannot be told from another write-up saying the same, so it is listed");
});

test("a draft saying what the write-up a link then shows says is listed, and back in its editor once unlinked", () => {
  const z = lc("30", "closed"), y = lc("100", "closed", { underlying: "META" });
  for (const [field, typed] of [["followed_target", "yes"], ["lessons", "Y lesson"]]) {
    const Y = entry("t:y1", { [field]: typed });
    show([z, y], { journal: { entries: { 100: Y } } });
    typeOn("30", typed, `#j-${field}`);
    reloaded({ lifecycles: [z], entries: { 30: Y } });
    assert.deepEqual([listedBy(), listening.has("beforeunload")], [["GOOG"], true],
      `${field}: Y's copy of it is not the reader's, so it is kept`);
    reloaded({ lifecycles: [z, y], entries: { 100: Y } });
    assert.deepEqual([strays(), T.jdraft, T.jrnl], [[], { 30: { [field]: typed } }, "30"], field);
  }
});

/* Z (30) with no write-up and Y (100) with one, a lesson typed on Z, and its Save
   out until the server refuses it, as it refuses a write a link has made stale.
   Answers the release and the press. */
const savingOverALink = () => {
  const z = lc("30", "closed"), y = lc("100", "closed", { underlying: "META" });
  const Y = entry("t:y1", { lessons: "Y lesson" });
  show([z, y], { journal: { entries: { 100: Y } } });
  typeOn("30", "typed over nothing");
  const release = hold({ ok: false, kind: "stale", message: "That card shows another write-up now." });
  const saving = one("[data-jsave]").fire("click");
  return { z, Y, release, saving };
};

test("text typed while a save is out, after a link shows its card another write-up, is not typed over that one", async () => {
  const { z, Y, release, saving } = savingOverALink();
  await settled();
  reloaded({ lifecycles: [z], entries: { 30: Y } });
  type("#j-close_note", "typed while it saves");
  release();
  await saving;
  reloaded({ lifecycles: [z], entries: { 30: Y } });
  assert.deepEqual([T.jdraft, strays()], [{}, ["GOOG Short put · opened 24 Sep Key lessons: typed over "
    + "nothingClosing notes: typed while it saves Discard"]],
    "the draft began over no row, and a Save on the joined card would write it over Y's");
});

test("a draft typed back to what its card shows while a save is out begins again over that row", async () => {
  const { z, Y, release, saving } = savingOverALink();
  await settled();
  reloaded({ lifecycles: [z], entries: { 30: Y } });
  type("#j-lessons", "Y lesson");
  type("#j-close_note", "typed over Y");
  release();
  await saving;
  reloaded({ lifecycles: [z], entries: { 30: Y } });
  assert.deepEqual([T.jdraft, T.jfrom[30]?.key, strays()],
    [{ 30: { lessons: "Y lesson", close_note: "typed over Y" } }, Y.key, []]);
});

test("a write out on another card does not keep a draft on its card through a reload", async () => {
  show([lc("30", "closed"), lc("40", "closed", { underlying: "META" })]);
  typeOn("40", "on 40");
  const release = hold();
  const saving = one('[data-jsave="40"]').fire("click");
  await settled();
  typeOn("30", "typed over nothing");
  reloaded({ entries: { 30: entry("t:y1", { lessons: "theirs" }) } });
  assert.deepEqual([strays(), one("#j-lessons").textContent],
    [["GOOG Short put · opened 24 Sep Key lessons: typed over nothing Discard"], "theirs"]);
  release();
  await saving;
});

/* The server's reply held until `release()`, then answered by `answer` as the
   default server would, at the moment it is released. */
const holdThen = (answer = globalThis.fetch) => {
  let release;
  const gate = new Promise((done) => { release = done; });
  globalThis.fetch = async (...asked) => { await gate; return answer(...asked); };
  return () => release();
};

test("a save that empties every field keeps what is typed while it is out, typed over no row", async () => {
  show([lc("7", "closed")], { topen: new Set(["7"]), jrnl: "7",
    journal: { entries: { 7: entry("t:x1", { lessons: "stored" }) } } });
  type("#j-lessons", "");
  const release = holdThen();
  const saving = one("[data-jsave]").fire("click");
  await settled();
  type("#j-close_note", "typed while it deletes");
  release();
  await saving;
  reloaded({ entries: {} });
  assert.deepEqual([T.jdraft, strays(), T.jrnl], [{ 7: { close_note: "typed while it deletes" } }, [], "7"],
    "the save left the card no row, which is what the note is typed over, and Save there writes it");
});

test("a draft a reload moves onto a card while its save is out keeps all it holds, its editor closed or not", async () => {
  const z = lc("30", "closed"), y = lc("100", "closed", { underlying: "META" });
  const Y = entry("t:y1", { entry_note: "Y note", lessons: "Y lesson" });
  const typed = { lessons: "typed on Y", entry_note: "" };
  for (const closed of [false, true]) {
    show([z, y], { journal: { entries: { 100: Y } } });
    typeOn("100", "typed on Y");
    type("#j-entry_note", "");
    T.topen.add("30"); T.jrnl = "30"; draw();
    const release = holdThen();
    const saving = one('[data-jsave="30"]').fire("click");
    await settled();
    if (closed) await one('[data-jopen="30"]').fire("click");
    reloaded({ lifecycles: [z], entries: { 30: Y } });
    release();
    await saving;
    assert.deepEqual(T.jdraft, { 30: typed }, `editor closed: ${closed}`);
    reloaded({ lifecycles: [z, y], entries: { 100: Y } });
    assert.deepEqual(T.jdraft, { 100: typed }, `editor closed: ${closed}`);
  }
});

test("a listed draft back in its editor while a tap is out keeps all it holds", async () => {
  const x = entry("t:x1", { lessons: "theirs" });
  const typed = { lessons: "typed over nothing", exit_trigger: "time" };
  show([lc("7", "closed")], { topen: new Set(["7"]), jrnl: "7" });
  type("#j-lessons", typed.lessons);
  type("#j-exit_trigger", typed.exit_trigger);
  reloaded({ entries: { 7: x } });
  const release = holdThen(async () => ({ ok: true, json: async () => ({ ok: true,
    entry: { ...x, exit_trigger: "target" } }) }));
  const tapping = one('[data-jtrig=target][data-anchor="7"]').fire("click");
  await settled();
  reloaded({ entries: {} });
  assert.deepEqual([strays(), T.jdraft], [[], { 7: typed }], "back in its editor: 7 shows no row again");
  release();
  await tapping;
  reloaded({ entries: {} });
  assert.deepEqual([strays(), T.jdraft, T.jfrom[7]?.key], [[], { 7: typed }, null],
    "typed over no row before the tap was sent, not over the row the tap wrote");
});

test("a redraw while a save is out draws Save disabled, and a second press sends nothing", async () => {
  show([lc("7", "closed")], { topen: new Set(["7"]), jrnl: "7" });
  type("#j-lessons", "first thought");
  const release = hold();
  const saving = one("[data-jsave]").fire("click");
  await settled();
  draw();
  const save = one("[data-jsave]");
  assert.equal(save.disabled, true);
  await save.fire("click");
  release();
  await saving;
  assert.equal(posted.length, 1);
  assert.deepEqual([one("[data-jopen]").disabled, T.jrnl], [false, null]);
});

test("a tap while its card's write is out is drawn disabled across a redraw and sends nothing", async () => {
  show([lc("7", "closed")], { topen: new Set(["7"]) });
  const release = hold();
  const tapping = one('[data-jtrig=target][data-anchor="7"]').fire("click");
  await settled();
  draw();
  assert.ok($$("[data-jtrig]").every((b) => b.disabled));
  await one('[data-jtrig=time][data-anchor="7"]').fire("click");
  release();
  await tapping;
  assert.deepEqual(posted.map((b) => b.exit_trigger), ["target"]);
  assert.ok($$("[data-jtrig]").every((b) => !b.disabled), "the taps are handed back");
});

test("a refused save says the server's sentence as sent, then what stays on screen", async () => {
  /* The page adds nothing to the server's sentence: a refused write-up says
     nothing was saved, and a bug's 500, which cannot know, does not. */
  for (const said of [
    { kind: "stale", message: "no fill in this journal is 7, so no position is filed under it. Copy what you typed before you reload the page, since reloading closes this editor. Nothing was saved." },
    { kind: "internal", message: "KeyError: 'lessons'" },
  ]) {
    show([lc("7", "closed")], { topen: new Set(["7"]), jrnl: "7" });
    reply = { ok: false, ...said };
    notes = [];
    await one("[data-jsave]").fire("click");
    assert.deepEqual(notes, [["bad", `${said.message} Your text is still on screen.`]]);
  }
});

test("a save says which row its card shows, by the row's own key and not the card's anchor", async () => {
  /* Order 100 closed a holding from before the archive; a history import since
     brought its opening fill, order 50, so the card answers to 50 and its row is still 100's. */
  show([lc("50", "closed")], {
    topen: new Set(["50"]), jrnl: "50", journal: { entries: { 50: entry("100", { lessons: "x" }) } },
  });
  await one('[data-jsave="50"]').fire("click");
  assert.deepEqual(posted.map(({ path, body }) => [path, body.anchor, body.shows]),
    [["/api/journal", "50", ["U1", "100"]]]);
});

test("a roll is linked from the card's form and unlinked from its pill by one pair, and its cards reopen", async () => {
  const goog = (anchor, links = []) => lc(anchor, "closed",
    { filed: `t:${anchor}`, links,
      link_candidates: ["7", "9"].filter((other) => other !== anchor) });
  show([goog("7"), goog("9"), lc("5", "closed", { underlying: "TSLA" })],
    { topen: new Set(["7"]) });
  one('[data-lopen="7"]').fire("click");
  assert.equal(T.lnk, "7");
  T.jrnl = "7"; draw();
  assert.deepEqual(fieldIds(doc).filter((id) => !tradesView.preserve().includes(id)), [],
    "a field the card draws is lost on the next redraw");
  T.jrnl = null; draw();
  const pick = one("#lk-pick");
  assert.deepEqual(pick.querySelectorAll("option").map((o) => o.attrs.value), ["9"],
    "only another card the server says it may join is offered");
  pick.value = "9";
  /* The server answers, and the reload brings the cards as they are now: the
     card the link makes answers to the other card's anchor. */
  const then = (lcs, said) => () => { S.state.lifecycles = lcs; return said; };
  reply = then([goog("9", [["t:7", "t:9"]])], { ok: true });
  one('[data-lsave="7"]').fire("click");
  await settled();
  assert.deepEqual([T.lnk, loads, T.topen.has("9")], [null, 1, true]);
  assert.match(notes.at(-1)[1], /^Linked\./);
  reply = then([goog("7"), goog("9")], { ok: true, removed: true });
  one('[data-lunlink="t:7|t:9"]').fire("click");
  await settled();
  assert.deepEqual([T.topen.has("7"), T.topen.has("9")], [true, true],
    "both cards the undo parted are open");
  assert.equal(notes.at(-1)[1], "Link removed.");
  assert.deepEqual(posted.map(({ body }) => body),
    [{ pair: ["t:7", "t:9"] }, { pair: ["t:7", "t:9"], unlink: true }]);
});

test("an inferred roll can be split at its event and restored from either resulting card", async () => {
  const pair = ["t:82", "t:91"];
  const rolled = lc("7", "closed", { events: [event("Put", "roll", { split_pair: pair })] });
  show([rolled], { topen: new Set(["7"]) });
  const split = one('[data-lsplit="t:82|t:91"]');
  assert.equal(text(split), "Not a roll");
  reply = () => {
    S.state.lifecycles = ["7", "9"].map((anchor) => lc(anchor, "closed", { splits: [pair] }));
    return { ok: true };
  };
  await split.fire("click");
  assert.equal($$('[data-lrestore="t:82|t:91"]').length, 2);
  reply = () => { S.state.lifecycles = [rolled]; return { ok: true }; };
  await $$('[data-lrestore="t:82|t:91"]')[1].fire("click");
  assert.ok(one('[data-lsplit="t:82|t:91"]'));
  assert.deepEqual(posted.map(({ body }) => body),
    [{ pair, split: true }, { pair, split: true, unlink: true }]);
});

test("a link or an undo pressed while a link write is out is drawn disabled across a redraw and sends nothing", async () => {
  show([lc("7", "closed", { filed: "t:7", links: [["t:7", "t:8"]], link_candidates: ["9"] }),
    lc("9", "closed", { filed: "t:9" })], { topen: new Set(["7"]), lnk: "7" });
  const release = hold();
  const linking = one('[data-lsave="7"]').fire("click");
  await settled();
  draw();
  const link = one('[data-lsave="7"]'), undo = one('[data-lunlink="t:7|t:8"]');
  assert.deepEqual([link.disabled, undo.disabled], [true, true]);
  await link.fire("click");
  await undo.fire("click");
  release();
  await linking;
  assert.equal(posted.length, 1);
  assert.equal(one('[data-lunlink="t:7|t:8"]').disabled, false, "the undo is handed back");
});

test("a card offers to link only the cards the server says it may join", () => {
  /* 7 and 9 both show a write-up, so the server refuses joining them; 11 may join
     either. 7's form lists 11 alone, and 9, with nothing it may join, offers none. */
  const written = { 7: entry("t:7", { lessons: "x" }), 9: entry("t:9", { lessons: "y" }) };
  show([lc("7", "closed", { link_candidates: ["11"] }), lc("9", "closed", { link_candidates: [] }),
    lc("11", "closed", { link_candidates: ["7", "9"] })],
  { topen: new Set(["7", "9"]), lnk: "7", journal: { entries: written } });
  assert.deepEqual($$("#lk-pick option").map((o) => o.attrs.value), ["11"]);
  assert.equal(one('[data-lopen="9"]'), null, "a card that may join none offers no link");
});

test("an unlink that found no link says so rather than claiming it removed one", async () => {
  show([lc("7", "closed", { links: [["7", "9"]] })], { topen: new Set(["7"]) });
  reply = { ok: true, removed: false };
  one('[data-lunlink="7|9"]').fire("click");
  await settled();
  assert.deepEqual(notes.at(-1), ["warn", "That link was already gone."]);
  assert.equal(loads, 1, "the page reloads to show the cards as they are");
});

test("notes no card claims are drawn on an empty and a full tab, every typed value escaped", () => {
  const orphans = [{ ...entry("t:42~C"), fill: "42", order: null, underlying: "<b>TSLA</b>",
    opened_on: "2025-11-03", lessons: "<i>sized</i> right", plan_target: "" },
  { ...entry("5040"), fill: null, order: "5040", underlying: "QQQ", opened_on: "2025-11-04" },
  { ...entry("t:43"), fill: "43", order: null, underlying: "SPY", opened_on: null }];
  for (const lcs of [[], [lc("7", "closed")]]) {
    show(lcs, { journal: { orphans } });
    const card = $$(".card")[0];
    assert.match(text(card), /Notes no position claims/);
    assert.match(text(card), /<b>TSLA<\/b> opened 3 Nov '25 · fill 42 /);
    assert.match(text(card), /QQQ opened 4 Nov '25 · order 5040/);
    assert.match(text(card), /SPY opened pre-archive · fill 43/, "as its card says");
    assert.match(text(card), /Key lessons: <i>sized<\/i> right/);
    assert.doesNotMatch(text(card), /Exit plan — target/, "an empty field is left out");
    assert.equal(card.querySelectorAll("i").length, 0);
  }
});

test("a link no card holds is listed by the fills it names, and undone from the list", async () => {
  const orphanLinks = [{ pair: ["t:42~C", "5040"], fills: ["42", null] }];
  for (const lcs of [[], [lc("7", "closed")]]) {
    show(lcs, { journal: { orphan_links: orphanLinks } });
    const card = $$(".card")[0];
    assert.match(text(card), /Links no position holds/);
    assert.match(text(card), /fill 42 · order 5040/);
  }
  one('[data-lunlink="t:42~C|5040"]').fire("click");
  await settled();
  assert.deepEqual(posted.at(-1), { path: "/api/links",
    body: { pair: ["t:42~C", "5040"], unlink: true } });
  assert.deepEqual([notes.at(-1), loads], [["ok", "Link removed."], 1]);
});

test("the review names each adherence answer as the write-up form offers it", () => {
  show([lc("7", "closed")], { topen: new Set(["7"]), jrnl: "7" });
  const offered = one("#j-followed_target").querySelectorAll("option").slice(1)
    .map((o) => o.textContent);
  const none = { count: 0, wins: 0, losses: 0, win_rate: null, pnl: 0 };
  S.state.journal.review = { closed: 1, written: 0, planned: 0, reviewed: 1,
    adherence: { target: { yes: 0, no: 1, na: 0 }, invalidation: { yes: 0, no: 0, na: 1 } },
    triggers: [], untriggered: none,
    plan: { held: none, broken: { ...none, count: 1 }, unreviewed: none },
    breaks: "no", holds: "yes" };
  const [yes, no, na] = offered;
  const d = render(review());
  assert.equal(text(d.querySelector(".sub.mono")),
    `target ${yes} 0 · ${no} 1 · ${na} 0 invalidation ${yes} 0 · ${no} 0 · ${na} 1`);
  /* The rule's sentence names the answers the review sends, whatever they are. */
  Object.assign(S.state.journal.review, { breaks: "nope", holds: "yep" });
  assert.ok(render(review()).querySelectorAll(".tip").map(text).includes("Held: neither "
    + "half answered nope, and at least one answered yep. Broken: either half answered nope. "
    + "A position with no answer is not reviewed, which is not the same as held."));
});

test("the review counts closed positions by trigger and by plan, and says when nothing closed", () => {
  const tally = (count, wins, pnl, losses = count - wins) => ({ count, wins, losses,
    win_rate: wins + losses ? wins / (wins + losses) * 100 : null, pnl });
  S.state = { fx: { base: "EUR", quotes: [] }, journal: { adherence: ADHERENCE, review: { closed: 0 } } };
  S.type = null;
  assert.match(text(render(review()).root), /^Nothing has closed yet/);
  const rv = { closed: 5, written: 3, planned: 2, reviewed: 2,
    adherence: { target: { yes: 1, no: 1, na: 0 }, invalidation: { yes: 0, no: 0, na: 2 } },
    triggers: [{ key: "target", label: "Hit the profit target", ...tally(2, 2, 150) }],
    untriggered: tally(3, 1, -20),
    plan: { held: tally(1, 1, 90), broken: tally(1, 0, -40), unreviewed: tally(3, 2, 30) },
    same_session: null };
  S.state.journal.review = rv;
  const d = render(review());
  const rows = (table) => table.querySelectorAll("tbody tr")
    .map((tr) => tr.querySelectorAll("td").map((td) => td.textContent));
  const [triggers, plan] = d.querySelectorAll("table");
  assert.deepEqual(rows(triggers), [["Hit the profit target", "2", "100%", "+€150.00"],
    ["Not answered yet", "3", "33%", "−€20.00"]]);
  assert.deepEqual(rows(plan).map((r) => r[0]), ["Plan held", "Plan broken", "Not reviewed"]);
  rv.plan = { held: tally(0, 0, 0), broken: tally(0, 0, 0), unreviewed: tally(5, 3, 130) };
  assert.equal(render(review()).querySelectorAll("table").length, 1, "no plan table before a plan is answered");
});

test("the review's caption says what the server says of same-session fills, as the Dashboard's does", () => {
  const none = { count: 0, wins: 0, losses: 0, win_rate: null, pnl: 0 };
  S.state = { fx: { base: "EUR", quotes: [] }, journal: { adherence: ADHERENCE, review: {
    closed: 2, written: 0, planned: 0, reviewed: 0,
    adherence: { target: { yes: 0, no: 0, na: 0 }, invalidation: { yes: 0, no: 0, na: 0 } },
    triggers: [], untriggered: none, plan: { held: none, broken: none, unreviewed: none },
    same_session: null } } };
  S.type = null;
  const caption = () => text(render(review()).querySelector(".crow .sub"));
  assert.equal(caption(), "Over 2 closed positions.");
  S.state.journal.review.same_session = { count: "3 same-session fills (newest 12 Oct)",
    means: "Their P&L is estimated." };
  assert.equal(caption(), "Over 2 closed positions. 3 same-session fills (newest 12 Oct). Their P&L is estimated.");
});

test("the review prints the rate it is sent, of the positions that won or lost, labelled per position", () => {
  S.state = { fx: { base: "EUR", quotes: [] }, journal: { adherence: ADHERENCE, review: {
    closed: 3, written: 0, planned: 0, reviewed: 0,
    adherence: { target: { yes: 0, no: 0, na: 0 }, invalidation: { yes: 0, no: 0, na: 0 } },
    triggers: [{ key: "target", label: "Hit the profit target",
      count: 3, wins: 1, losses: 1, win_rate: 50, pnl: 20 }],
    untriggered: { count: 0, wins: 0, losses: 0, win_rate: null, pnl: 0 },
    plan: { held: { count: 0 }, broken: { count: 0 }, unreviewed: { count: 3 } },
    same_session: null } } };
  S.type = null;
  const d = render(review());
  assert.deepEqual(d.querySelectorAll("tbody td").map((td) => td.textContent),
    ["Hit the profit target", "3", "50%", "+€20.00"], "a scratch is neither a win nor a loss");
  assert.deepEqual(d.querySelectorAll("th").map((th) => th.textContent),
    ["trigger", "positions", "win rate per position", "realised"]);
});

test("reusing a similar earlier plan fills only empty plan fields and requires Save", async () => {
  const prior = entry("t:9", { plan_target: "50% credit", plan_invalidation: "Above 110", lessons: "Old lesson" });
  show([lc("7", "open", { opened_at: "2026-10-15" }),
    lc("8", "closed", { opened_at: "2026-10-10", underlying: "SPY" }),
    lc("9", "closed", { opened_at: "2026-09-09" }), lc("10", "open", { opened_at: "2026-10-16" })],
  { topen: new Set(["7"]), jrnl: "7", journal: { entries: { 9: prior,
    8: entry("t:8", { plan_invalidation: "Different ticker" }), 10: entry("t:10", { plan_target: "Future" }) } } });
  type("#j-plan_target", "My existing target");
  assert.equal(one("[data-reuse-plan]").dataset.from, "9");
  await one("[data-reuse-plan]").fire("click");
  assert.deepEqual([one("#j-plan_target").value, one("#j-plan_invalidation").value, one("#j-lessons").value],
    ["My existing target", "Above 110", ""]);
  assert.equal(posted.length, 0);
  await one("[data-jsave]").fire("click");
  assert.equal(posted[0].body.plan_invalidation, "Above 110");
  assert.equal(S.state.journal.entries["9"], prior);
});

test("the journal's next review opens the scoped closed card and focuses its close review", async () => {
  show([lc("7", "closed")], { tsearch: "other", tshow: "open" });
  const target = render('<button data-review-next="7">Review next</button>',
    { actions: [reviewView.actions], ctx }).querySelector("[data-review-next]");
  await target.fire("click");
  assert.deepEqual([S.tab, T.tshow, T.tsearch, T.jrnl], ["trades", "closed", "", "7"]);
  assert.equal(doc.activeElement.id, "j-followed_target");
});

test("a roll saves only edited observations, pairs the timestamp and retains its text on failure", async () => {
  const roll = { fill: "21", kind: "roll", reasons: [{ fill: "21", reason: null }], legs: [
    { fill: "21", symbol: "SPY 500P", put_call: "P", action: "close", delta: null, observed_at: null },
    { fill: "22", symbol: "SPY 490P", put_call: "P", action: "open", delta: null, observed_at: null }] };
  show([lc("7", "open", { events: [event("Put diagonal", "roll")] })], {
    topen: new Set(["7"]), journal: { events: { 7: [roll] } } });
  await one("[data-event-open]").fire("click");
  type("#je-21-reason", "Extend expiry");
  type("#je-22-delta", "-0.274");
  await one("[data-event-save]").fire("click");
  assert.equal(posted.length, 0);
  type("#je-22-observed_at", "2026-10-14T14:38:03");
  draw();
  assert.deepEqual(fieldIds(doc).filter(id => !tradesView.preserve().includes(id)), []);
  reply = { ok: false, message: "Cannot save." };
  await one("[data-event-save]").fire("click");
  assert.equal(one("#je-21-reason").value, "Extend expiry");
  reply = { ok: true };
  await one("[data-event-save]").fire("click");
  assert.deepEqual(posted.at(-1), { path: "/api/journal/event", body: {
    anchor: "7", event: "21", trade_type: "all", reasons: { 21: "Extend expiry" },
    deltas: { 22: { delta: "-0.274", observed_at: "2026-10-14T14:38:03Z" } } } });
  assert.equal(T.eventDraft.size, 0);
  assert.equal(one("[data-event-save]"), null);
});

test("Save and review next moves only after saving and reading the refreshed queue", async () => {
  const queue = { next_anchor: "7", closed: 2, reviewed: 0 };
  show([lc("7", "closed"), lc("8", "closed")],
    { jrnl: "7", topen: new Set(["7"]), journal: { review: queue } });
  type("#j-followed_target", "yes");
  reply = { ok: false, message: "Write failed." };
  await one("[data-advance]").fire("click");
  assert.equal(T.jrnl, "7");
  reply = { ok: true, entry: entry("t:7", { followed_target: "yes" }) };
  ctx.load = async () => {
    S.state = { ...S.state, journal: { ...S.state.journal, review: { ...queue, next_anchor: "8", reviewed: 1 } } };
    draw();
  };
  await one("[data-advance]").fire("click");
  assert.deepEqual([T.jrnl, T.tshow, one("#j-followed_target").dataset.subject], ["8", "closed", "8"]);
});


test("post-sync prompts open an event editor or dismiss a group without navigating", async () => {
  const entered = { fill: "01", kind: "open", ts: 100, first_fill_at: "2026-10-19",
    reasons: [], legs: [], prompt_fills: ["01", "02"] };
  const rolled = { fill: "05", kind: "roll", ts: 200, first_fill_at: "2026-10-20",
    reasons: [{ fill: "05", reason: null }], legs: [], prompt_fills: ["06"] };
  const events = { 7: [entered, rolled] };
  show([lc("7", "open", { events: [event("Short put"), event("Put diagonal", "roll")] })],
    { journal: { events } });
  assert.equal(tradesView.prompt.render(), "");
  S.state.settings = { journal_prompts: true };
  S.tab = "dashboard";
  const banner = () => render(tradesView.prompt.render(), {
    actions: [{ click: { "data-journal-prompt": handle } }], ctx });
  const handle = (el, ev, context) => tradesView.prompt.act(el, context);
  assert.match(text(banner().root), /new entry.*2 entries or rolls/);
  reply = { ok: true };
  await banner().querySelector('[data-journal-prompt="dismiss"]').fire("click");
  assert.equal(S.tab, "dashboard");
  assert.deepEqual(posted[0].body.fills, ["01", "02"]);
  delete entered.prompt_fills;
  await banner().querySelector('[data-journal-prompt="open"]').fire("click");
  assert.deepEqual([S.tab, T.eventEditor, T.topen.has("7")], ["trades", { anchor: "7", fill: "05" }, true]);
  assert.deepEqual(posted[1].body.fills, ["06"]);
});
