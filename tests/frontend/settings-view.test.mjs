/* The Settings panel as the reader meets it, run by `node --test`.
 *
 * Each test renders `settingsPanel()` over a payload into a stand-in document that
 * runs the panel's actions, and presses what a reader would press. The shell's
 * `draw` renders again; `load`, `note` and `fetch` are recorded.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { afterEach, beforeEach, mock, test } from "node:test";

import { render } from "./dom.mjs";
import { setClock } from "../../src/optjournal/static/format.js";
import { S, STALE } from "../../src/optjournal/static/state.js";
import { P, settingsPanel, settingsView } from "../../src/optjournal/static/settings-view.js";

const NOW = Date.parse("2026-10-21T18:00:00Z") / 1000;
/* The run tones the server sends (test_frontend holds the file to Python). */
const SENT = JSON.parse(readFileSync(new URL("./sent.json", import.meta.url), "utf8"));

let doc, loads, notes, posted;
const ctx = { draw: () => draw() };
/* The panel under the shell's cog, whose press closes it while it is open. */
function draw() {
  doc = render(`<button id="cog"></button>${settingsPanel()}`, { actions: [settingsView.actions], ctx });
}
const one = (sel) => doc.querySelector(sel);
/* The reader reading on, past the seconds a passing word is held ("saved"), by a day so no cap can hold it. */
const clock = Date.now;
const later = () => { const at = clock() + 86_400_000; Date.now = () => at; };

/* A held word's clearing timer is the panel's own; a real one would keep node
   running for its four seconds after the last test. */
afterEach(() => mock.timers.reset());

beforeEach(() => {
  mock.timers.enable({ apis: ["setTimeout"] });
  Date.now = clock;
  setClock({ now: NOW, today: "2026-10-21", zone: "America/New_York" });
  loads = 0; notes = []; posted = [];
  ctx.load = async () => { loads++; draw(); };
  ctx.note = (said, kind) => notes.push([kind, said]);
  Object.assign(P, { advOpen: false, tiledraft: null, tiledrag: null, held: {}, token: null,
    tasty: null });
  STALE.clear();
  S.state = {
    dev: false, version: "0.5.4", db: "/j/journal.db", archive: "/j/raw", generated_at: "now",
    statements: [], sync: { last_fetch: null, cooldown_s: 900, cooldown_ends: null },
    history_plan: { chunks: [], floor: "2021-01-01", runs: "", pause_s: 10 },
    scheduler: { scheduled: true, ever_ran: false, running: false, heartbeat_age_s: null,
      stale_after_s: 120, jobs: [{ job: "history", role: "history", label: "history import",
        schedule: null, last_run: null, last_status: null, consecutive_failures: 0 }] },
    settings: { query_id: "1234567", query_id_writable: true, query_id_length: 12,
      query_id_note: null, query_page: "", confirm_query_id: null,
      confirm_query_id_writable: true, confirm_query_id_note: null, token_page: "Client Portal",
      tiles: null, tile_default: ["net_pnl", "trades", "win_rate", "profit_factor"],
      tile_keys: ["net_pnl", "trades", "win_rate", "profit_factor"], tile_step: 4 },
  };
  draw();
});

/* The server holding its reply to a token save until `release(reply)`. */
function hold() {
  let release;
  const gate = new Promise((done) => { release = done; });
  globalThis.fetch = async (path, opts) => {
    posted.push([path, JSON.parse(opts.body)]);
    const reply = await gate;
    return { ok: reply.ok, json: async () => reply };
  };
  return (reply) => release(reply);
}

test("a redraw while the token is being stored still says so, and a second press sends nothing", async () => {
  const release = hold();
  one("#tok").value = " a-token ";
  const saving = one("#toksave").fire("click");
  draw();
  assert.deepEqual([one("#toksave").disabled, one("#tokmsg").textContent], [true, "storing…"]);
  one("#tok").value = "a-token";
  await one("#toksave").fire("click");
  release({ ok: true, present: true, account: "reader", message: "Token stored." });
  await saving;
  assert.deepEqual(posted, [["/api/settings/token", { token: "a-token" }]]);
  assert.deepEqual([one("#toksave").disabled, one("#tokmsg").textContent], [false, ""]);
  assert.match(one("#toksave").parentElement.parentElement.textContent, /stored/);
  assert.deepEqual(notes, [["ok", "Token stored."]]);
});

test("a refused token keeps the server's sentence across a redraw", async () => {
  const release = hold();
  one("#tok").value = "a-token";
  const saving = one("#toksave").fire("click");
  release({ ok: false, kind: "token", message: "That is not a Flex token." });
  await saving;
  later();
  draw();
  assert.equal(one("#tokmsg").textContent, "That is not a Flex token.");
  assert.equal(loads, 0);
  const again = hold();
  one("#tok").value = "a-token";
  const resaving = one("#toksave").fire("click");
  again({ ok: true, present: true, account: "reader", message: "Token stored." });
  await resaving;
  assert.equal(one("#tokmsg").textContent, "", "a save that lands ends the refusal");
});

test("Save with no token pasted asks for one and sends nothing", async () => {
  hold();
  await one("#toksave").fire("click");
  draw();
  assert.deepEqual([one("#tokmsg").textContent, posted], ["paste a token first", []]);
});

test("what Save said of the token holds until the field is typed into", async () => {
  hold();
  await one("#toksave").fire("click");
  later();
  draw();
  assert.equal(one("#tokmsg").textContent, "paste a token first");
  one("#tok").value = "a";
  await one("#tok").fire("input");
  assert.equal(one("#tokmsg").textContent, "");
});

test("tastytrade credentials are sent as a pair, cleared once stored, and the Watchlist is told", async () => {
  const release = hold();
  one("#ttsecret").value = " a-secret ";
  one("#ttrefresh").value = "a-refresh-token\n";
  const saving = one("#ttsave").fire("click");
  draw();
  assert.deepEqual([one("#ttsave").disabled, one("#ttmsg").textContent],
    [true, "asking tastytrade…"]);
  await one("#ttsave").fire("click");
  release({ ok: true, present: true, account: "reader", message: "tastytrade accepted them." });
  await saving;
  assert.deepEqual(posted, [["/api/settings/tastytrade",
    { client_secret: "a-secret", refresh_token: "a-refresh-token" }]]);
  /* Neither secret is left in a field in a tab left open. */
  assert.deepEqual([one("#ttsecret").value, one("#ttrefresh").value], ["", ""]);
  assert.match(one("#ttcheck").parentElement.textContent, /stored for reader/);
  assert.deepEqual(notes, [["ok", "tastytrade accepted them."]], "the server's sentence, as sent");
  assert.ok(STALE.has("quotes"), "the Watchlist is not told to ask for its ranks again");
});

test("a pair tastytrade refuses keeps both fields and the server's sentence", async () => {
  const release = hold();
  one("#ttsecret").value = "a-secret";
  one("#ttrefresh").value = "a-refresh-token";
  const saving = one("#ttsave").fire("click");
  release({ ok: false, kind: "tastytrade", message: "tastytrade refused that pair." });
  await saving;
  later();
  draw();
  assert.equal(one("#ttmsg").textContent, "tastytrade refused that pair.");
  assert.deepEqual([P.tasty, STALE.has("quotes"), notes], [null, false, []]);
  one("#ttsecret").value = "another";
  await one("#ttsecret").fire("input");
  assert.equal(one("#ttmsg").textContent, "", "typing ends what the last save said");
});

test("Save with one tastytrade field empty asks for both and sends nothing", async () => {
  hold();
  one("#ttsecret").value = "a-secret";
  await one("#ttsave").fire("click");
  draw();
  assert.deepEqual([one("#ttmsg").textContent, posted],
    ["paste the client secret and the refresh token first", []]);
});

test("the tastytrade fields are masked and render no value, and the line says what a check found", async () => {
  for (const id of ["#ttsecret", "#ttrefresh"]) {
    const field = one(id);
    assert.deepEqual([field.getAttribute("type"), field.getAttribute("autocomplete"),
      field.getAttribute("value")], ["password", "off", null]);
  }
  const line = () => one("#ttcheck").parentElement.textContent.replace(/\s+/g, " ");
  assert.match(line(), /not checked/);
  for (const [reply, said] of [
    [{ ok: true, present: false, account: "reader", message: "none" }, /missing \(paste both above\)/],
    [{ ok: true, present: true, account: "reader", message: "stored" }, /stored for reader/],
    [{ ok: true, present: true, usable: false, account: "reader",
       message: "the entry is not one this journal wrote" },
      /unusable the entry is not one this journal wrote/],
    [{ ok: false, kind: "unreadable", message: "the keyring did not answer." },
      /unreadable the keyring did not answer\./]]) {
    globalThis.fetch = async () => ({ ok: true, json: async () => reply });
    await one("#ttcheck").fire("click");
    assert.match(line(), said);
  }
});

test("what Save said of the token goes when Settings closes", async () => {
  hold();
  await one("#toksave").fire("click");
  await one("#cog").fire("click");
  draw();
  assert.equal(one("#tokmsg").textContent, "");
});

test("a saved query id says so across the reload, and the word goes once its seconds pass", async () => {
  const release = hold();
  one("#qid").value = "7654321";
  const saving = one("#qidsave").fire("click");
  release({ ok: true });
  await saving;
  assert.equal(one("#qidmsg").textContent, "saved");
  later();
  mock.timers.tick(4050);
  assert.equal(one("#qidmsg").textContent, "");
});

test("a refusal ends the saved that was being held, and holds itself across a redraw", async () => {
  for (const [typed, reply] of [["7654321", { ok: true }],
    ["bad!", { ok: false, kind: "query_id", message: "'bad!' is not a Flex query id." }]]) {
    const release = hold();
    one("#qid").value = typed;
    const saving = one("#qidsave").fire("click");
    release(reply);
    await saving;
  }
  draw();
  assert.equal(one("#qidmsg").textContent, "'bad!' is not a Flex query id.");
});

test("a run's status wears the tone the server ended it with, and one in flight is plain", () => {
  const worn = Object.entries(SENT.run_tones).map(([status, tone]) => {
    S.state.scheduler.jobs[0] = { ...S.state.scheduler.jobs[0], last_status: status,
      last_run: { status, tone, detail: null, started: NOW - 60, ended: tone ? NOW : null } };
    draw();
    return [status, one(".jobstat").className.split(/\s+/).filter((c) => c && c !== "jobstat")];
  });
  assert.deepEqual(Object.fromEntries(worn), Object.fromEntries(Object.entries(SENT.run_tones)
    .map(([status, tone]) => [status, tone === null ? [] : [tone === "bad" ? "neg" : "pos"]])));
});

test("a query id or the tiles pressed again while its save is out send nothing, drawn busy", async () => {
  const draft = () => ["net_pnl", "trades", "win_rate", "profit_factor"].map((key) => ({ key, on: true }));
  S.state.settings.tiles = ["net_pnl", "trades", "win_rate", "profit_factor"];
  for (const [press, busy] of [["#qidsave", ["#qidsave"]], ["#cqidsave", ["#cqidsave"]],
    ["#tilesave", ["#tilesave", "#tilereset"]], ["#tilereset", ["#tilesave", "#tilereset"]]]) {
    posted = [];
    P.tiledraft = draft();
    draw();
    const release = hold();
    const saving = one(press).fire("click");
    draw();
    assert.deepEqual(busy.map((id) => one(id).disabled), busy.map(() => true), press);
    if (press === "#qidsave") assert.equal(one("#qidmsg").textContent, "saving…");
    await one(press).fire("click");
    release({ ok: true });
    await saving;
    assert.equal(posted.length, 1, press);
  }
});

for (const field of ["#qid", "#cqid"]) {
  test(`a refused ${field} keeps the server's sentence across the redraw that hands Save back, until the field is edited`, async () => {
    const release = hold();
    one(field).value = "12ab";
    const saving = one(`${field}save`).fire("click");
    release({ ok: false, kind: "query_id", message: "'12ab' is not a Flex query id." });
    await saving;
    later();
    draw();
    assert.deepEqual([one(`${field}msg`).textContent, one(`${field}save`).disabled],
      ["'12ab' is not a Flex query id.", false]);
    one(field).value = "12";
    await one(field).fire("input");
    assert.equal(one(`${field}msg`).textContent, "");
  });
}

for (const check of ["#tokcheck", "#ttcheck"]) {
  test(`${check} stays held through a redraw while its read is out, and a second press asks nothing`, async () => {
    let release, asks = 0;
    const gate = new Promise((done) => { release = done; });
    globalThis.fetch = async () => { asks++; const reply = await gate; return { ok: true, json: async () => reply }; };
    const checking = one(check).fire("click");
    draw();
    assert.equal(one(check).disabled, true);
    await one(check).fire("click");
    release({ ok: true, present: true, account: "reader" });
    await checking;
    assert.deepEqual([asks, one(check).disabled], [1, false]);
    assert.match(one(check).parentElement.textContent, /stored for reader/);
  });
}

test("a tile moved while the tiles' save is out stays where the reader moved it, to save next", async () => {
  const keys = ["net_pnl", "trades", "win_rate", "profit_factor"];
  for (const press of ["#tilesave", "#tilereset"]) {
    P.tiledraft = keys.map((key) => ({ key, on: true }));
    draw();
    const release = hold();
    const saving = one(press).fire("click");
    await one('[data-tilemove="trades"][data-dir="-1"]').fire("click");
    release({ ok: true });
    await saving;
    assert.deepEqual(doc.querySelectorAll("[data-tilerow]").map((row) => row.dataset.tilerow),
      ["trades", "net_pnl", "win_rate", "profit_factor"], press);
    assert.equal(one("#tilesave").disabled, false, press);
  }
});

test("new-trade prompts toggle the saved journal preference", async () => {
  assert.equal(one("[data-prompt-pref]").getAttribute("aria-pressed"), "false");
  const release = hold();
  const saving = one("[data-prompt-pref]").fire("click");
  assert.equal(one("[data-prompt-pref]").disabled, true);
  ctx.load = async () => { S.state.settings.journal_prompts = true; draw(); };
  release({ ok: true });
  await saving;
  assert.deepEqual(posted, [["/api/settings", { journal_prompts: true }]]);
  assert.equal(one("[data-prompt-pref]").getAttribute("aria-pressed"), "true");
});
