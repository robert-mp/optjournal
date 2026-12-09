/* The update banner's button, pressed while collection runs: the page follows the
 * run with a reload every few seconds, and the button stays busy through each one. */
import assert from "node:assert/strict";
import { test } from "node:test";

import { $, PAYLOAD, advance, boot, count, press, serve, text } from "./shell.mjs";

let update;
serve((method, path) => (path === "/api/state" ? { ...PAYLOAD, collection: { busy: true } }
  : path === "/api/pulse" ? { stamp: PAYLOAD.stamp, clock: PAYLOAD.clock, collection: { busy: true } }
  : path === "/api/update" && method === "GET" ? { current: "0.5.4", latest: "0.5.5",
    available: true, cannot_apply: null, notes: "" }
  : path === "/api/update" ? new Promise((done) => { update = done; }) : undefined));
await boot();

test("the update banner offers its button", () => {
  assert.deepEqual([text("#updgo"), $("#updgo").disabled], ["Update to 0.5.5", false]);
});

test("a press is drawn busy through every reload while it is out, and a second sends nothing", async () => {
  const pressed = press("#updgo");
  await advance(100);
  assert.deepEqual([text("#updgo"), $("#updgo").disabled], ["Updating…", true]);
  const reads = count("GET /api/state");
  await advance(12000);
  assert.ok(count("GET /api/state") > reads, "the page followed the run, redrawing");
  assert.deepEqual([text("#updgo"), $("#updgo").disabled], ["Updating…", true]);
  await press("#updgo");
  update({ ok: false, kind: "relocate", message: "move it out of Downloads first." });
  await pressed;
  await advance(100);
  assert.equal(count("POST /api/update"), 1);
  assert.deepEqual([text("#updgo"), $("#updgo").disabled, text("#msg")],
    ["Update to 0.5.5", false, "Could not update: move it out of Downloads first."]);
});
