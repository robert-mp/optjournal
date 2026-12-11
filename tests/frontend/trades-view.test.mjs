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
import { S } from "../../src/optjournal/static/state.js";
import { T, review, trades, tradesView } from "../../src/optjournal/static/trades-view.js";
import { contractChips, legRow } from "../../src/optjournal/static/components.js";

/* The window the guard on unsaved text listens on, which shell-drafts.test.mjs tests. */
Object.assign(globalThis, { addEventListener() {}, removeEventListener() {} });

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
    jdraft: {} });
  R.replay = null;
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
    return [tr.dataset.topen, mark && [text(mark), mark.getAttribute("aria-label"),
      mark.getAttribute("title")]];
  }));
  /* "so far" while it is open, since it can roll again. The sentence is the
     tooltip and the accessible name alike. */
  assert.deepEqual(said, {
    1: ["3", "Rolled 3 times", "Rolled 3 times"],
    2: ["1", "Rolled once so far", "Rolled once so far"],
    3: ["2", "Rolled twice so far", "Rolled twice so far"],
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

test("a closed row shows its return on the premium, signed; an open one or one with no premium, none", () => {
  show([lc("1", "closed", { return_pct: 72.4 }), lc("2", "closed", { return_pct: -140 }),
    lc("3", "closed", { return_pct: null }), lc("4", "open", { return_pct: null }),
    lc("5", "closed", { return_pct: 12, pnl_estimated: true })]);
  const col = $$("thead th").findIndex((th) => text(th) === "Return");
  assert.ok(col > 0, "the header names the column");
  const cell = (a) => one(`tr[data-topen="${a}"]`).querySelectorAll("td")[col];
  assert.deepEqual(["1", "2", "3", "4"].map((a) => text(cell(a))), ["+72%", "−140%", "", ""]);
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
  assert.equal(box.getAttribute("maxlength"), String(RULES.symbol_length),
    "the search stops short of a symbol the watchlist stores");
  box.value = "crw";
  box.fire("input");
  assert.equal(T.tsearch, "crw");
  assert.match(text(one("td.empty")), /^No closed position matches “CRW”\./);
  one("[data-tclear]").fire("click");
  assert.deepEqual([T.tshow, T.tsearch, $$("tr[data-topen]").length], ["all", "", 2]);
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
    show([lc("7", "closed")], { topen: new Set(["7"]), jrnl: "7", jdraft: { 7: { lessons: "kept" } } });
    const ids = $$(".jform [data-subject]").map((el) => el.id);
    for (const id of ids) one(`#${id}`).value = id === "j-lessons" ? "kept" : "";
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

/* The server holding its reply until `release()`: what a write looks like while it is out. */
function hold() {
  let release;
  const gate = new Promise((done) => { release = done; });
  globalThis.fetch = async (path, opts) => {
    const body = JSON.parse(opts.body);
    posted.push(body);
    await gate;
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
