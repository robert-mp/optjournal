/* The Broker Companion's own document, booted over stand-ins for the window it
 * opens in, run by `node --test`. */

import assert from "node:assert/strict";
import test from "node:test";

test("the companion draws its pads, then fits its window to what it drew", async () => {
  const resized = [];
  const comp = { innerHTML: "", scrollWidth: 330, offsetHeight: 441 };
  Object.assign(globalThis, {
    location: { hash: "#spx=7706.03&call=7800", pathname: "/companion", origin: "http://x" },
    history: { replaceState() {} },
    document: { documentElement: { dataset: {} }, fonts: { ready: Promise.resolve() },
      getElementById: (id) => (id === "comp" ? comp : null) },
    window: { innerWidth: 330, innerHeight: 392, addEventListener() {},
      resizeBy: (dx, dy) => resized.push([dx, dy]) },
  });
  await import("../../src/optjournal/static/companion.js");
  await new Promise((done) => setImmediate(done));
  assert.match(comp.innerHTML, /call sold[\s\S]*put sold/);
  assert.deepEqual(resized, [[0, 49]], "the window keeps the opener's first size");
});

test("the companion keeps the levels it was last sent across a reload", async () => {
  /* A level moved on the tab posts into the window, and a hash holding only the
     window's opening state would bring the old level back on reload, so the
     companion writes what it shows into its own hash. */
  const comp = { innerHTML: "", scrollWidth: 0, offsetHeight: 0 };
  const heard = {};
  const location = { hash: "#spx=7706.03&call=7780&theme=ledger", pathname: "/companion",
    origin: "http://x" };
  Object.assign(globalThis, {
    location,
    history: { replaceState(s, t, url) { location.hash = url.slice(url.indexOf("#")); } },
    document: { documentElement: { dataset: {} }, fonts: { ready: new Promise(() => {}) },
      getElementById: (id) => (id === "comp" ? comp : null) },
    window: { addEventListener: (type, listen) => { heard[type] = listen; } },
  });
  await import("../../src/optjournal/static/companion.js?moved");
  heard.message({ origin: "http://x", data: { spx: "7710.50", call: "7800", put: "7600",
    theme: "ledger" } });
  assert.equal(location.hash, "#spx=7710.50&call=7800&put=7600&theme=ledger");
  comp.innerHTML = "";
  await import("../../src/optjournal/static/companion.js?reloaded");
  assert.match(comp.innerHTML, /SPX 7710\.50[\s\S]*call sold[\s\S]*7800[\s\S]*put sold[\s\S]*7600/);
});

test("the companion moves no level for a message from another origin", async () => {
  const comp = { innerHTML: "", scrollWidth: 0, offsetHeight: 0 };
  const heard = {};
  const location = { hash: "#spx=7706.03&call=7780&theme=ledger", pathname: "/companion",
    origin: "http://x" };
  Object.assign(globalThis, {
    location,
    history: { replaceState(s, t, url) { location.hash = url.slice(url.indexOf("#")); } },
    document: { documentElement: { dataset: {} }, fonts: { ready: new Promise(() => {}) },
      getElementById: (id) => (id === "comp" ? comp : null) },
    window: { addEventListener: (type, listen) => { heard[type] = listen; } },
  });
  await import("../../src/optjournal/static/companion.js?elsewhere");
  const drawn = comp.innerHTML;
  heard.message({ origin: "http://elsewhere", data: { spx: "1", call: "2", put: "3" } });
  assert.deepEqual([location.hash, comp.innerHTML === drawn],
    ["#spx=7706.03&call=7780&theme=ledger", true]);
});
