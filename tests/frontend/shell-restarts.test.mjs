/* Two buttons that restart the server on one page, Update and the stale server's
 * Restart now: one restart at a time, so while Update's is out a press of Restart now
 * sends nothing, and once Update's fails Restart now restarts. */
import assert from "node:assert/strict";
import { test } from "node:test";

import { $, PAYLOAD, advance, boot, count, location, press, serve } from "./shell.mjs";

const STALE = { ...PAYLOAD, version: "0.5.3", install: { ...PAYLOAD.install, restartable: true } };
let update;
serve((method, path) => (path === "/api/state" ? STALE
  : path === "/api/update" && method === "GET" ? { current: "0.5.3", latest: "0.5.5",
    available: true, cannot_apply: null, notes: "" }
  : path === "/api/update" ? new Promise((done) => { update = done; })
  : path === "/api/restart" ? { ok: true, boot: "b", wait_s: 3 }
  : path === "/api/ping" ? { ok: true, boot: "b2" } : undefined));
await boot();
const held = () => [$("#updgo").disabled, $("#restartgo").disabled];

test("both buttons are offered", () => {
  assert.deepEqual(held(), [false, false]);
});

test("while Update's restart is out, a press of Restart now sends nothing", async () => {
  const pressed = press("#updgo");
  await advance(100);
  assert.deepEqual(held(), [true, true]);
  press("#restartgo");
  await advance(3000);
  update({ ok: false, kind: "relocate", message: "move it out of Downloads first." });
  await pressed;
  await advance(100);
  assert.deepEqual([count("POST /api/update"), count("POST /api/restart"), location.reloads],
    [1, 0, 0]);
  assert.deepEqual(held(), [false, false]);
});

test("once Update's restart has failed, Restart now restarts", async () => {
  press("#restartgo");
  await advance(3000);
  assert.deepEqual([count("POST /api/restart"), location.reloads], [1, 1]);
});
