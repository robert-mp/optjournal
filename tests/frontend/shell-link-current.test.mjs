/* A link spelling the current month as the page asks the server for it,
 * `#month=current`, opened fresh: the current month, under a URL left at its
 * default. Booted from that link, over a server that scopes its payload to each
 * read (`scoped`).
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { asks, boot, location, scoped, serve, text } from "./shell.mjs";

serve((method, path, body, query) => (path === "/api/state" ? scoped(query) : undefined));
location.hash = "#month=current";
await boot();

test("a link naming the current month by its wire spelling opens on it, with the default URL", () => {
  assert.deepEqual([asks("/api/state"), text("#period .plabel"), location.hash],
    [["month=current"], "Oct 2026", ""]);
});
