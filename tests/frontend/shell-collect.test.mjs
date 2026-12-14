/* The collection status in the header, in every state the server sends (`sent.json`,
 * which test_frontend holds to Python). Sync wears the state's dot, which the
 * stylesheet paints, and only the current one; it is held where the state holds it;
 * its tooltip is the state's sentence and then what a press would do, said once
 * where the sentence is the reason. The banner is for the states that need the
 * reader, its sentence as text, with Open Settings where the fix is there and the
 * panel is not open already.
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { declared } from "./dom.mjs";
import { $, PAYLOAD, advance, boot, press, serve, text } from "./shell.mjs";

const SENT = JSON.parse(readFileSync(new URL("./sent.json", import.meta.url), "utf8"));
const FETCH = "Fetch from IBKR now (spends one request).";
let stamp = 1, collection = SENT.collection.ok, sync = PAYLOAD.sync;
serve((method, path) => (path === "/api/pulse"
  ? { stamp: String(stamp), clock: PAYLOAD.clock, collection }
  : path === "/api/state" ? { ...PAYLOAD, stamp: String(stamp), collection, sync } : undefined));
await boot();

/* The server's next payload, read at the next minute's pulse. */
const serveNext = async (state, held = PAYLOAD.sync) => {
  collection = SENT.collection[state]; sync = held; stamp++;
  await advance(65000);
};
const worn = () => $("#sync").className.split(/\s+/).filter((c) => c.startsWith("collect-") || c === "busy");
const dotOf = {};

for (const [state, cn] of Object.entries(SENT.collection)) {
  test(`Sync and the banner in the ${state} state`, async () => {
    await serveNext(state);
    const dot = worn().filter((c) => c !== "busy");
    assert.equal(dot.length, cn.tone ? 1 : 0, `one dot for a tone, none without: ${worn()}`);
    if (cn.tone) {
      dotOf[cn.tone] ??= dot[0];
      assert.equal(dot[0], dotOf[cn.tone], "a tone wears one dot whatever the state");
      const paint = declared(`.syncbtn.${dot[0]}::after`);
      assert.ok(paint.background ?? paint["background-color"], `${dot[0]} is not painted`);
    }
    assert.equal(worn().includes("busy"), cn.busy);
    assert.equal($("#sync").disabled, cn.sync_held !== null);
    const does = cn.sync_held ?? FETCH;
    assert.equal($("#sync").title, cn.message === does ? does : `${cn.message}\n${does}`);
    const banner = [...$("#body").querySelectorAll(".banner span")].map((s) => s.textContent.replace(/\s+/g, " "))
      .filter((s) => s.startsWith("Collection:"));
    assert.deepEqual(banner, cn.banner ? [`Collection: ${cn.message}`] : []);
    const fix = () => $(".banner [data-settings]");
    assert.equal(!!fix(), cn.banner && cn.fix != null);
    if (fix()) {
      await press(".banner [data-settings]");
      assert.ok(text("#body").includes("IBKR connection"), "Open Settings opened them");
      assert.equal(fix(), null, "no Open Settings over the open panel");
      await press("#cog");
    }
  });
}

test("a cooldown holds Sync and counts down in its tooltip, after the state's sentence", async () => {
  await serveNext("waiting", { ...PAYLOAD.sync, cooldown_ends: PAYLOAD.clock.now + 600 });
  assert.equal($("#sync").disabled, true);
  assert.match($("#sync").title, new RegExp(`^${SENT.collection.waiting.message}\nCooldown: 10m left\\. `));
});
