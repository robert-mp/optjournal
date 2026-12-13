/* Sync pressed, and what the page says of each reply the run route can send (`sent.json`
 * for the tones, which test_frontend holds to Python). A run already in flight is a
 * working system: its note is the server's, in its warn, and the page follows that
 * run to its end however long it takes, then says how it ended in the tone the server
 * ended it with. A server that stops answering the follow, or refuses it, ends it,
 * said. Any other refusal is the server's sentence, shown as text, as a failure. A
 * note of a kind no reply carries is refused and the note on screen stays.
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { $, advance, asks, boot, press, serve, text } from "./shell.mjs";

const SENT = JSON.parse(readFileSync(new URL("./sent.json", import.meta.url), "utf8"));
const IN_FLIGHT = "The statement sync is already running; this follows that run.";
const busy = (id) => [409, { ok: false, kind: "busy", tone: "warn", run_id: id, message: IN_FLIGHT }];
const RUNNING = { ok: true, tone: null, message: null };
/* What the next press of Sync is answered, and what a poll of the run it follows is. */
let run = null, poll = () => RUNNING;
serve((method, path, body, query) => (path !== "/api/jobs/run" ? undefined
  : method === "POST" ? run : poll(query.get("id"))));
await boot();
const shown = () => [$("#msg").className, text("#msg")];
const polled = () => asks("/api/jobs/run").filter((q) => q);

test("a run found in flight is followed to its end however long it takes, then said in the server's words", async () => {
  run = busy(7);
  await press("#sync");
  assert.deepEqual(shown(), ["warn", IN_FLIGHT]);
  await advance(30 * 60000);
  assert.ok(polled().length >= 300, `followed for ${polled().length} polls of half an hour's`);
  assert.deepEqual([...new Set(polled())], ["id=7"], "only the run in flight is followed");
  assert.deepEqual(shown(), ["warn", IN_FLIGHT], "a run still in flight is said ended");
  poll = () => ({ ok: true, tone: "ok", message: "The statement sync brought 3 trades." });
  await advance(5000);
  assert.deepEqual(shown(), ["ok", "The statement sync brought 3 trades."]);
  const ended = polled().length;
  await advance(60000);
  assert.equal(polled().length, ended, "a run that ended is still followed");
});

test("a locked journal and a job the server does not know are its sentence, as text, in a failure's tone, and nothing is followed", async () => {
  const before = polled().length;
  for (const [status, kind, message] of [[503, "locked", "The journal is locked by another writer."],
    [400, "unknown", "No job named <b>sync</b>."]]) {
    run = [status, { ok: false, kind, message }];
    await press("#sync");
    assert.deepEqual(shown(), ["bad", message], kind);
  }
  assert.equal($("#msg").children.length, 0, "the refusal's markup was drawn as markup");
  await advance(15000);
  assert.equal(polled().length, before, "a refusal is followed as a run");
});

test("a followed run the server stops answering, or refuses, is said lost and followed no more", async () => {
  for (const [ending, said] of [["unreachable",
    "Lost track of the run: could not reach the journal: TypeError: fetch failed."],
  [[404, { ok: false, kind: "missing", message: "no run 8." }], "Lost track of the run: no run 8."]]) {
    run = busy(8); poll = () => RUNNING;
    await press("#sync");
    await advance(5000);
    poll = () => ending;
    await advance(5000);
    assert.deepEqual(shown(), ["warn", said]);
    const lost = polled().length;
    await advance(15000);
    assert.equal(polled().length, lost, "a lost run is still followed");
  }
});

test("a run's reply is shown in the tone it carries, each tone the server sends", async () => {
  for (const tone of SENT.tones) {
    run = { ok: true, tone, message: `A run that reads ${tone}.` };
    await press("#sync");
    assert.deepEqual(shown(), [tone, `A run that reads ${tone}.`]);
  }
});

test("a followed run's ending is shown in the tone the server ended it with, and one still running is followed on", async () => {
  for (const [status, tone] of Object.entries(SENT.run_tones)) {
    run = busy(9); poll = () => ({ ok: true, tone, message: tone && `The run ${status}.` });
    await press("#sync");
    await advance(5000);
    if (tone !== null) {
      assert.deepEqual(shown(), [tone, `The run ${status}.`], status);
      continue;
    }
    const polls = polled().length;
    await advance(5000);
    assert.deepEqual([shown(), polled().length], [["warn", IN_FLIGHT], polls + 1], "followed on");
    poll = () => ({ ok: true, tone: "ok", message: "The run ok." });
    await advance(5000);
  }
});

test("a note of a kind no reply carries is refused, and the note on screen stays", async () => {
  run = [503, { ok: false, kind: "locked", message: "The journal is locked by another writer." }];
  await press("#sync");
  const standing = shown();
  run = { ok: true, tone: "info", message: "Odd." };
  await assert.rejects(press("#sync"), TypeError);
  assert.deepEqual(shown(), standing);
  assert.equal($("#sync").disabled, false, "Sync is handed back");
});
