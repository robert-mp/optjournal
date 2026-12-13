import assert from "node:assert/strict";
import test from "node:test";

import { chooseMarketDay, facetsAtDefault } from "../../src/optjournal/static/market.js";

const DEFAULTS = ["USD", "All"];

test("default comparison is by membership", () => {
  assert.equal(facetsAtDefault(new Set(["All", "USD"]), DEFAULTS), true);
  assert.equal(facetsAtDefault(new Set(["USD"]), DEFAULTS), false);
  assert.equal(facetsAtDefault(new Set(["All", "EUR"]), DEFAULTS), false, "a default swapped out");
});

test("a hidden selection heals forward, then to the latest past day", () => {
  const days = ["2026-09-07", "2026-09-10"];
  assert.equal(chooseMarketDay(days, "2026-09-09", "2026-09-08"), "2026-09-10");
  assert.equal(chooseMarketDay(["2026-09-07"], "2026-09-09", null), "2026-09-07");
  assert.equal(chooseMarketDay([], "2026-09-09", null), null);
});
