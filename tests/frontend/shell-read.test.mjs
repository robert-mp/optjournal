/* The payload read, refused, and read late. A link naming only a day loads that
 * day's month and keeps it once the day goes. A read the server refuses, or one the
 * page cannot read, says why over the figures in hand, with the controls and the URL
 * still naming those figures and every button handed back. An older reply landing
 * after a newer one is dropped, and a reload keeps what the settings panel was told.
 * Booted from a link to a January day with no fills, over a server that scopes its
 * payload to each read (`scoped`).
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { $, PAYLOAD, advance, asks, boot, count, location, press, scoped, serve, text } from "./shell.mjs";

let stamp = 1, refusal = null, held = false, release = null;
serve((method, path, body, query) => {
  if (path === "/api/pulse") return { stamp: String(stamp), clock: PAYLOAD.clock, collection: {} };
  if (path === "/api/settings/token") return { ok: true, present: true, account: "me" };
  if (path === "/api/jobs/run") return { ok: true, tone: "ok", message: "Sync started." };
  if (path !== "/api/state") return undefined;
  if (refusal) return refusal;
  const reply = { ...scoped(query), stamp: String(stamp) };
  if (!held) return reply;
  held = false;
  return new Promise((done) => { release = () => done(reply); });
});
location.hash = "#tab=calendar&calday=2026-01-16";
await boot();

const go = async (hash) => { location.hash = hash; window.onhashchange(); await advance(0); };
const step = async (sel) => { await press(sel); await advance(0); };
const lastAsk = () => asks("/api/state").at(-1);
const lit = (sel) => $(sel).getAttribute("aria-pressed");
/* As the server refuses a journal it cannot read (test_web.py). */
const REFUSED = [500, { ok: false, kind: "internal", message: "DatabaseError: file is not a database." }];

test("a link naming only a day loads that day's month, which stays once the day heals away", () => {
  assert.deepEqual([asks("/api/state")[0], text("#period .plabel"), location.hash],
    ["month=2026-01", "Jan 2026", "#tab=calendar&month=2026-01"]);
});

test("a refused read says the server's reason, and the month and the type stay on the figures in hand", async () => {
  refusal = REFUSED;
  await step('[aria-label="Previous period"]');
  assert.deepEqual([lastAsk(), $("#msg").className, text("#msg")],
    ["month=all", "bad", "Could not read state: DatabaseError: file is not a database."]);
  assert.deepEqual([text("#period .plabel"), location.hash], ["Jan 2026", "#tab=calendar&month=2026-01"]);
  await step('[data-type="odte"]');
  assert.deepEqual([lastAsk(), lit('[data-type=""]'), location.hash],
    ["month=2026-01&type=odte", "true", "#tab=calendar&month=2026-01"]);
  refusal = null;
  await step('[data-type="odte"]');
  assert.deepEqual([lastAsk(), location.hash, $("#msg").className],
    ["month=2026-01&type=odte", "#tab=calendar&type=odte&month=2026-01", ""]);
});

test("a day the payload does not hold names no month, after a refused read as after a good one", async () => {
  await go("#tab=calendar");
  refusal = REFUSED;
  await go("#tab=calendar&calday=2026-08-05");
  assert.deepEqual([lastAsk(), location.hash, text("#period .plabel")],
    ["month=2026-08", "#tab=calendar", "Oct 2026"]);
  refusal = null;
  await go("#tab=calendar&calday=2026-10-05");
  assert.deepEqual([lastAsk(), location.hash], ["month=2026-10", "#tab=calendar"],
    "a day in the current month leaves the month at its default");
});

test("a cost chip pressed into a refused read leaves the URL on the costs in hand", async () => {
  await go("#tab=costs&cost=OPT");
  refusal = REFUSED;
  await step('[data-cost="STK"]');
  assert.deepEqual([lastAsk(), lit('[data-cost="STK"]'), location.hash],
    ["month=current&cost=OPT&cost=STK", "false", "#tab=costs&cost=OPT"]);
  refusal = null;
});

test("an older reply landing after a newer one is dropped", async () => {
  await go("#tab=calendar");
  held = true;
  press('[data-type="odte"]');
  await advance(0);
  await step('[data-type=""]');
  release();
  await advance(0);
  assert.deepEqual([asks("/api/state").slice(-2), lit('[data-type=""]'), location.hash],
    [["month=current&type=odte", "month=current"], "true", "#tab=calendar"]);
});

for (const [said, failure, why] of [
  ["meets no server", "unreachable", "could not reach the journal: TypeError: fetch failed."],
  ["is refused with no payload", [403, { ok: false, kind: "host",
    message: "This journal answers only to its own address." }],
  "This journal answers only to its own address."],
  ["is not JSON", [200, "<html>"], "HTTP 200."]]) {
  test(`a Sync whose read ${said} says so over the figures in hand and hands Sync back`, async () => {
    refusal = failure;
    const ran = press("#sync");
    await advance(100);
    await ran;
    assert.deepEqual([$("#sync").disabled, $("#msg").className, text("#msg"), text("#period .plabel")],
      [false, "bad", `Could not read state: ${why}`, "Oct 2026"]);
    refusal = null;
  });
}

test("a reload keeps the token status the settings panel was told, and asks the keyring nothing", async () => {
  await press("#cog");
  await press("#tokcheck");
  await advance(0);
  const told = () => $("#tokcheck").parentElement.textContent.replace(/\s+/g, " ");
  assert.match(told(), /stored for me/);
  const reads = count("GET /api/state");
  stamp++;
  await advance(65000);
  assert.deepEqual([count("GET /api/state") - reads, count("GET /api/settings/token")], [1, 1]);
  assert.match(told(), /stored for me/);
});
