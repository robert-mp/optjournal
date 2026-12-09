/* While collection runs the page follows it, reading the payload on each tick, from a
 * server whose payload takes longer than a tick: the page waits for the read it has
 * out rather than starting another over it, so each read lands and is drawn. */
import assert from "node:assert/strict";
import { test } from "node:test";

import { PAYLOAD, advance, boot, serve, text } from "./shell.mjs";

const BUSY = { busy: true, banner: false, tone: null, message: "Collecting.", requested: false };
let served = 0, out = 0, most = 0, landed = null;
serve((method, path) => {
  if (path === "/api/pulse") return { stamp: "1", clock: PAYLOAD.clock, collection: BUSY };
  if (path !== "/api/state") return undefined;
  served += 1;
  if (served === 1) return { ...PAYLOAD, collection: BUSY };
  const reply = { ...PAYLOAD, stamp: String(served), db: `read-${served}.db`, collection: BUSY };
  out += 1; most = Math.max(most, out);
  return new Promise((done) => setTimeout(() => { out -= 1; landed = reply.db; done(reply); }, 6000));
});
await boot();

test("a read slower than the tick is not started over, and each one lands", async () => {
  await advance(60000);
  assert.equal(most, 1, "a read started while another was out");
  assert.ok(text("#foot").includes(landed), "the newest read to land is drawn");
});
