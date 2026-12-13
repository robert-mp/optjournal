/* The 0DTE tab as the reader meets it, run by `node --test`.
 *
 * Each test renders `odte()` over a payload into a stand-in document whose
 * gestures run the tab's registered actions, and presses what a reader would. The
 * shell's `draw` renders again; `fetch` and `window.open` are recorded.
 */

import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

import { fieldIds, render } from "./dom.mjs";
import { setClock } from "../../src/optjournal/static/format.js";
import { S, runPolls } from "../../src/optjournal/static/state.js";
import { Z, odte, odteView } from "../../src/optjournal/static/zdte-view.js";

const NOW = Date.parse("2026-10-21T18:00:00Z");
const COHORT = { closes: 0, total_trades: 0, wins: 0, losses: 0, win_rate: null,
  net_pnl: { base: 0, native: null, ccy: null }, avg_pnl: null };
function context(over = {}) {
  return { spx_prev_close: 7706.02978515625, spx_date: "2026-10-20", vix: 18.25,
    vix_date: "2026-10-20", events_today: [], events_hidden: 0, events_ahead: false,
    events_stored: true, today: "2026-10-21",
    vix_fetched_ts: Date.parse("2026-10-21T17:55:00Z") / 1000, live: true, fresh: true,
    stale_reason: null, ...over };
}

/* What makes a round trip 0DTE, as the 0DTE block says it (`scope.ODTE`). */
const DEFINITION = "A round trip is 0DTE when it was opened on its own expiry date.";

let doc, draws, posts, reply, opened, sent;
const svc = { draw: () => draw() };
function draw() { draws++; doc = render(odte(), { actions: [odteView.actions], ctx: svc }); }
function show(ctx, view = {}) {
  Object.assign(S, { tab: "odte", theme: null });
  Object.assign(Z, { zspx: null, zvix: null, zcall: null, zput: null, zsort: "asc",
    zall: false, zat: NOW, zbusy: false, zerr: null, zpop: null });
  for (const [k, v] of Object.entries(view)) (k in Z ? Z : S)[k] = v;
  Object.assign(S, { state: { odte: { context: ctx, history: [], cohort: COHORT, rest: COHORT,
    same_session: null, definition: DEFINITION }, fx: { base: "EUR", quotes: [] },
    scheduler: { scheduled: true, jobs: [
      { job: "bars_daily", role: "prices", label: "daily prices", schedule: "on weekdays" },
      { job: "market", role: "calendar", label: "calendar", schedule: "every morning" }] } } });
  draw();
  draws = 0;
  return doc;
}
const $$ = (sel) => doc.querySelectorAll(sel);
const one = (sel) => doc.querySelector(sel);
/* Inside the calculator card and outside the rail scores under it. */
const inCalculator = (sel) => one(".zcalc").querySelectorAll(sel)
  .filter((el) => !one(".zscore").contains(el));

beforeEach(() => {
  draws = 0; posts = []; opened = []; sent = [];
  reply = { ok: true, error: null, context: context({ vix: 19.1 }) };

  globalThis.fetch = async (path, opts = {}) => {
    posts.push([path, opts.method]);
    return { ok: true, status: 200, json: async () => reply };
  };
  globalThis.location = { origin: "http://127.0.0.1:8765" };
  globalThis.window = {
    open(url, name, features) {
      const pop = { url, name, features, closed: false, focused: 0,
        focus() { this.focused++; }, postMessage(m, origin) { sent.push([m, origin]); } };
      opened.push(pop);
      return pop;
    },
  };
  Date.now = () => NOW;
  setClock({ now: NOW / 1000, today: "2026-10-21", zone: "America/New_York" });
});

test("the expected move's tip says why the VIX and the close are from different days", () => {
  const tip = (gap) => {
    show(context({ spx_date: "2026-10-20", vix_date: "2026-10-21", date_gap: gap }));
    return odte().replace(/\s+/g, " ");
  };
  const live = tip("session");
  assert.doesNotMatch(live, /next fetch aligns them/, "no fetch aligns a live VIX with a settled close");
  assert.match(live, /differ until this session settles/);
  assert.match(tip("lag"), /the next fetch aligns them/);
});

test("every control the calculator draws is bound, and pressing it does what it says", async () => {
  // Stale, typed, with both pads and the outer rails open: every hook on screen.
  show(context({ fresh: false, stale_reason: "the S&P close is from Friday" }),
    { zspx: "7710.5", zvix: "19.4", zcall: "7800", zput: "7650", zall: true });
  assert.deepEqual(fieldIds(doc).filter((id) => !odteView.preserve().includes(id)), [],
    "a field the calculator draws is lost on the next redraw");
  const hooks = new Set($$("*").flatMap((el) => Object.keys(el.attrs))
    .filter((k) => /^data-z[a-z]+$/.test(k)));
  assert.deepEqual([...hooks].sort(), ["data-zall", "data-zpop", "data-zread", "data-zreset",
    "data-zretry", "data-zsort", "data-zstrike"]);

  const spx = one("input[data-zread=spx]");
  spx.value = "7712";
  spx.fire("input");
  assert.equal(Z.zspx, "7712");
  one("[data-zsort]").fire("click");
  assert.equal(Z.zsort, "desc");
  one("[data-zall]").fire("click");
  assert.equal(Z.zall, false);
  const strike = $$("[data-zstrike]").find((el) => Number(el.dataset.zstrike) < 7600);
  strike.fire("dblclick");
  assert.equal(Z.zput, strike.dataset.zstrike, "a strike below the level is a put");
  one("[data-zpop=call]").fire("click");
  assert.equal(opened.length, 1);
  one("[data-zreset=spx]").fire("click");
  assert.equal(Z.zspx, null, "the feed's reading is not one click away");
  one("[data-zretry]").fire("click");
  await new Promise((r) => setTimeout(r, 0));
  assert.deepEqual(posts, [["/api/odte/refresh", "POST"]]);
  assert.equal(Z.refreshed.context.vix, 19.1, "the refreshed reading is swapped in");
  assert.notEqual(S.state.odte.context.vix, 19.1, "the payload is the last /api/state reply");
});

test("the current level's row spans each side of the ladder the header draws", () => {
  show(context());
  const heads = $$("table.zlad thead th");
  const centre = heads.findIndex((th) => th.className === "center");
  assert.deepEqual(one("tr.zcur").querySelectorAll("td")
    .map((td) => Number(td.getAttribute("colspan") ?? 1)), [centre, 1, heads.length - centre - 1]);
});

test("a refresh that fails says so whether the reading in hand is current or not", async () => {
  for (const fresh of [true, false]) {
    const ctx = context({ fresh, stale_reason: fresh ? null : "the S&P close is from Friday" });
    show(ctx, { zat: 0 });
    reply = { ok: true, error: "the feed timed out", context: ctx };
    runPolls([odteView], false, svc);
    await new Promise((r) => setTimeout(r, 0));
    assert.match(one(".zstat").textContent.replace(/\s+/g, " "),
      /the refresh failed: the feed timed out/i, fresh ? "over a current reading" : "over a stale one");
  }
});

test("a refused refresh keeps the reading in hand and says the server's sentence", async () => {
  const ctx = context();
  show(ctx, { zat: 0 });
  globalThis.fetch = async () => ({ ok: false, status: 503,
    json: async () => ({ ok: false, kind: "locked", message: "the journal is locked by another writer; try again in a moment." }) });
  runPolls([odteView], false, svc);
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(S.state.odte.context, ctx);
  assert.match(one(".zstat").textContent, /the refresh failed: the journal is locked/i);
});

test("typing a reading masks it, redraws, and puts the caret back less the mask", () => {
  show(context());
  assert.deepEqual($$("input[data-zread]").map((el) => el.id), ["zspx", "zvix", "zcall", "zput"]);
  const spx = one("#zspx");
  spx.value = "77a06";
  spx.selectionStart = 3;
  spx.fire("input");
  assert.deepEqual([spx.value, spx.selectionStart, Z.zspx, draws], ["7706", 2, "7706", 1]);
  const vix = one("#zvix");
  vix.value = "18.250";
  vix.fire("input");
  assert.equal(Z.zvix, "18.250", "a VIX is not grouped in thousands");
});

test("a pad warns of an in-the-money level only for one on the money's side of the close", () => {
  const warned = [];
  for (const [zcall, zput] of [["7800", "7600"], ["7600", "7800"], ["7700", "7700"]]) {
    show(context(), { zspx: "7700", zcall, zput });
    warned.push($$(".zwarn").map((w) => w.textContent.replace(/\s+/g, " ")));
  }
  assert.deepEqual(warned, [[], ["That level is below the current level, so this is an in-the-money call.",
    "That level is above the current level, so this is an in-the-money put."], []]);
});

test("a reading field is bound to its state, so the render's value stands", () => {
  show(context());
  for (const field of $$("input[data-zread]")) {
    assert.ok(field.getAttribute("data-bound") != null, `${field.id} is not data-bound`);
  }
  assert.deepEqual([one("#zspx").value, one("#zvix").value], ["7706.03", "18.25"]);
});

test("the companion is one window, opened at a first size and kept in step", () => {
  show(context(), { zcall: "7800", zput: "7650", theme: "ledger" });
  one("[data-zpop=call]").fire("click");
  assert.equal(opened.length, 1);
  const [pop] = opened;
  assert.deepEqual([pop.url, pop.name, pop.features],
    ["/companion#spx=7706.03&call=7800&put=7650&theme=ledger", "bitacora-companion",
      "width=330,height=392"]);
  one("[data-zpop=put]").fire("click");
  assert.equal(opened.length, 1, "a second click opens a second window");
  assert.equal(pop.focused, 1);
  Z.zcall = "7810";
  odteView.bind(svc);
  assert.deepEqual(sent.at(-1), [{ spx: "7706.03", call: "7810", put: "7650", theme: "ledger" },
    "http://127.0.0.1:8765"]);
  pop.closed = true;
  const before = sent.length;
  odteView.bind(svc);
  assert.equal(sent.length, before, "a closed window is posted into");
  Z.zpop = null;
  show(context(), { zcall: "7800" });
  one("[data-zpop=call]").fire("click");
  assert.equal(opened.at(-1).url, "/companion#spx=7706.03&call=7800");
});

test("the calculator explains itself in two focusable tips and keeps the expected move", () => {
  show(context(), { zcall: "7800" });
  const tips = inCalculator(".tip.wide");
  assert.equal(tips.length, 2, "the calculator's two explanations are not both in hovers");
  for (const tip of tips) assert.equal(tip.parentElement.getAttribute("tabindex"), "0");
  assert.equal(inCalculator(".note").length, 0, "prose is back on the tab");
  assert.ok(tips.some((tip) => tip.textContent.includes(DEFINITION)),
    "the calculator says what 0DTE is in its own words");
  assert.ok(tips.some((tip) => tip.textContent.replace(/\s+/g, " ")
    .includes("resolved to the nearest listed $5 strike")),
    "the rails' strike step is not the one the ladder resolves to");
  const move = one(".zmove");
  assert.match(move.children[0].textContent, /expected move/);
  assert.ok(move.querySelectorAll(".zfig").length === 2
    && move.querySelectorAll(".zfig").every((fig) => !fig.parentElement.classList.contains("tip")));
  show(null);
  const notes = inCalculator(".note");
  assert.equal(notes.length, 1);
  assert.match(notes[0].textContent, /^Not available yet\./);
});

test("the cohorts say what a close is in the server's words, as the Dashboard does", () => {
  show(context());
  const decided = { ...COHORT, closes: 3, total_trades: 4, wins: 2, losses: 1, win_rate: 66.7,
    avg_pnl: { base: 3, native: null, ccy: null } };
  Object.assign(S.state, { close_rule: "A close is what the server says one is." });
  Object.assign(S.state.odte, { cohort: decided, rest: decided });
  draw();
  const tip = one(".duo").parentElement.querySelector("h2 .tip").textContent.replace(/\s+/g, " ");
  assert.match(tip, /Counted in closes, as on the Dashboard\. A close is what the server says one is\. A round trip/);
});

test("the cohorts' caption says what the server says of same-session fills, as the Dashboard's does", () => {
  show(context());
  Object.assign(S.state.odte, { cohort: { ...COHORT, closes: 1, total_trades: 1, wins: 1 } });
  draw();
  const caption = () => one(".duo").parentElement.querySelector(".crow .sub").textContent
    .replace(/\s+/g, " ").trim();
  assert.equal(caption(), `0DTE against everything else, over the whole journal. ${DEFINITION}`);
  S.state.odte.same_session = { count: "3 same-session fills (newest 12 Oct)",
    means: "Their P&L is estimated." };
  draw();
  assert.equal(caption(), `0DTE against everything else, over the whole journal. ${DEFINITION} `
    + "3 same-session fills (newest 12 Oct). Their P&L is estimated.");
});

test("the strip shows the server's chips, dotted by tier, and accounts for the rest", () => {
  const chip = (n, tier) => ({ at: ["08:30", "09:30", "10:30"][n], title: `US print ${n}`,
    impact: "Low", tier, tier_says: `tier ${tier}'s words`, count: 1 });
  show(context({ events_today: [chip(0, 1), chip(1, 2), chip(2, 3)], events_hidden: 2 }));
  const chips = $$(".zevent").filter((el) => !el.classList.contains("dim2"));
  assert.deepEqual(chips.map((el) => el.textContent.trim().split(/\s+/).join(" ")),
    ["08:30 US print 0", "09:30 US print 1", "10:30 US print 2"]);
  assert.deepEqual(chips.map((el) => el.querySelector(".impdot").className),
    ["impdot hi", "impdot md", "impdot lo"]);
  assert.equal(one(".zevent.dim2").textContent, "+2 more US");
  assert.deepEqual(chips.map((el) => el.getAttribute("title").split(",")[0]),
    ["tier 1's words", "tier 2's words", "tier 3's words"],
    "a chip says what its tier means in the server's words");
});

test("an empty strip says whether the session's calendar was fetched at all", () => {
  /* The Market tab tells "No events stored for this week yet" apart from a quiet
     day, and so does this strip: "No US release" over a session no calendar is
     stored for would claim a quiet day. */
  show(context({ events_today: [], events_stored: false, events_ahead: true }));
  assert.match(one(".zevents").textContent, /not fetched/);
  assert.ok(!one(".zevents").textContent.includes("No US release"));
  show(context({ events_today: [], events_stored: true }));
  assert.match(one(".zevents").textContent, /^No US release on the calendar for 21 Oct/);
});

test("an empty strip names the session the server chose, which after the settle is tomorrow's", () => {
  show(context({ events_today: [], events_stored: true, today: "2026-10-22" }));
  assert.match(one(".zevents").textContent, /^No US release on the calendar for 22 Oct —/);
  assert.match(one(".zcalc .sub").textContent, /for 22 Oct/);
});

test("the feed is checked when the tab opens and then at most once a minute", async () => {
  show(context(), { zat: 0 });
  runPolls([odteView], false, svc);
  await new Promise((r) => setTimeout(r, 0));
  assert.deepEqual([posts.length, Z.zat, draws], [1, NOW, 1]);
  runPolls([odteView], false, svc);
  assert.equal(posts.length, 1, "a second check inside the minute");
  Z.zat = 0;
  document.visibilityState = "hidden";
  runPolls([odteView], false, svc);
  assert.equal(posts.length, 1, "a hidden page spends the feed");
});

test("the rail scores say how many settled sessions they scored", () => {
  show(context());
  S.state.odte.history = [{ prev_close: 7600, vix: 16, close: 7650 },
    { prev_close: 7600, vix: 16, close: 7700 }];
  draw();
  assert.equal(one(".zscore .sub").textContent.replace(/\s+/g, " ").trim(),
    "2 settled sessions, scored against what the index did next.");
});
