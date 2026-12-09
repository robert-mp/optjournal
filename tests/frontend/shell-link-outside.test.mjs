/* A link to a month the account never had, opened fresh. The server answers it with
 * all-time figures, so the page and its URL say All time, and so does the next read.
 * Booted from that link, over a server that scopes its payload to each read
 * (`scoped`).
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { $, advance, asks, boot, location, press, scoped, serve, text } from "./shell.mjs";

serve((method, path, body, query) => (path === "/api/state" ? scoped(query) : undefined));
location.hash = "#month=1999-01";
await boot();

const go = async (hash) => { location.hash = hash; window.onhashchange(); await advance(0); };
const lastAsk = () => asks("/api/state").at(-1);

test("a link to a month outside the account opens on the All time it was answered with", async () => {
  assert.deepEqual([asks("/api/state"), text("#period .plabel"), location.hash,
    $('[aria-label="Previous period"]').disabled], [["month=1999-01"], "All time", "#month=all", true]);
  await press('[data-type="odte"]');
  await advance(0);
  assert.equal(lastAsk(), "month=all&type=odte", "the next read asks for the figures on screen");
});

test("All time typed is All time, and the current month typed in the wire's spelling is the default", async () => {
  await go("#month=2026-08");
  await go("#month=all");
  assert.deepEqual([text("#period .plabel"), location.hash, lastAsk()], ["All time", "#month=all", "month=all"]);
  await go("#month=current");
  assert.deepEqual([text("#period .plabel"), location.hash, lastAsk()], ["Oct 2026", "", "month=current"]);
});
