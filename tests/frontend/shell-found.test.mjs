/* A journal another download left, offered to a supervised install with no statements
 * of its own. The banner is a flex row, so its sentence is one span that ends with its
 * own stop: a stop left outside it is a flex item of its own, which wraps alone. */
import assert from "node:assert/strict";
import { test } from "node:test";

import { $, PAYLOAD, boot, serve } from "./shell.mjs";

const FOUND = "/Users/reader/Downloads/optjournal-0.5.3";
serve((method, path) => (path === "/api/state" ? { ...PAYLOAD, account_count: 0,
  install: { ...PAYLOAD.install, supervised: true, home: "/Users/reader/optjournal" } }
  : path === "/api/install/import" && method === "GET" ? { ok: true, previous: [FOUND] }
    : undefined));
await boot();

test("the found journal's sentence is one span that holds its stop", () => {
  const said = [...$("#body").querySelectorAll(".banner span")].map((s) => s.textContent.replace(/\s+/g, " "))
    .filter((s) => s.startsWith("Found your journal"));
  assert.deepEqual(said, [`Found your journal in ${FOUND}.`]);
});
