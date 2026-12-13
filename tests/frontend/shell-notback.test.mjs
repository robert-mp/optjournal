/* Restart now, accepted by a server that is still answering when the wait its reply
 * named runs out: the page says it has not come back and hands the button back. */
import assert from "node:assert/strict";
import { test } from "node:test";

import { $, PAYLOAD, advance, boot, count, location, press, serve, text } from "./shell.mjs";

serve((method, path) => (path === "/api/state"
  ? { ...PAYLOAD, version: "0.5.3", install: { ...PAYLOAD.install, restartable: true } }
  : path === "/api/restart" ? { ok: true, boot: "b", wait_s: 3 }
  : path === "/api/ping" ? { ok: true, boot: "b" } : undefined));
await boot();

test("a server not back within the wait is said, and Restart now can be pressed again", async () => {
  const pressed = press("#restartgo");
  await advance(2500);
  assert.equal($("#restartgo").disabled, true, "held until the wait runs out");
  await advance(1000);
  await pressed;
  assert.equal(location.reloads, 0);
  assert.match(text("#msg"), /^optjournal has not come back\./);
  assert.deepEqual([count("POST /api/restart"), $("#restartgo").disabled], [1, false]);
});
