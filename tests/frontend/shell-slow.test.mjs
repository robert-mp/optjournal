/* A server slower than the page's minute: every read of the payload takes 70 seconds,
 * and the first meets no server. The page waits for the read it has out rather than
 * starting another over it, and reads again once that one has answered. A good read
 * takes down the banner a failed one raised, and no other. */
import assert from "node:assert/strict";
import { test } from "node:test";

import { $, PAYLOAD, advance, boot, count, press, serve, showTab, text } from "./shell.mjs";

let failing = false;
serve((method, path) => {
  if (path === "/api/jobs/run") return [503, { ok: false, kind: "locked",
    message: "The journal is locked by another writer." }];
  if (path !== "/api/state") return undefined;
  const reply = count("GET /api/state") === 1 || failing ? "unreachable" : PAYLOAD;
  return new Promise((done) => setTimeout(() => done(reply), 70000));
});
await boot();

test("no second read starts while the first is out, on the minute or on coming back to the tab", async () => {
  await advance(65000);
  showTab();
  await advance(0);
  assert.equal(count("GET /api/state"), 1);
});

test("a read that failed is followed by the next once it has answered, which lands and is drawn", async () => {
  await advance(10000);
  assert.match(text("#msg"), /^Could not read state: could not reach the journal/);
  assert.equal(count("GET /api/state"), 2);
  await advance(75000);
  assert.ok($("#rail").children.length, "the rail is drawn from the payload");
  assert.equal($("#sync").disabled, false);
  assert.equal($("#msg").className, "", "the good read took down the banner the failed one raised");
});

test("a note raised after a failed read outlives the good read that follows", async () => {
  failing = true;
  let ran = press("#sync");
  await advance(75000);
  await ran;
  assert.match(text("#msg"), /^Could not read state: /);
  failing = false;
  ran = press("#sync");
  await advance(75000);
  await ran;
  assert.deepEqual([text("#msg"), $("#msg").className], ["The journal is locked by another writer.", "bad"]);
});
