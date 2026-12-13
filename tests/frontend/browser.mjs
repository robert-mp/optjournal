/* The browser around the whole page in node, for the harness that boots it (shell.mjs):
 * page.html's body as the document, the window's stand-ins, and a clock that moves
 * only when the harness moves it (`clock`).
 */
import { readFileSync } from "node:fs";
import { render } from "./dom.mjs";

const STATIC = new URL("../../src/optjournal/static/", import.meta.url);

/* ---- the clock: Date.now, timers and frames. `now` is how far the harness has run
   it, in ms; `timers` what is set, by id; `intervals` what runs on a ticker, each
   at its own period from when it was set. */
export const clock = { now: 0, timers: new Map(), intervals: [] };
let seq = 0;
const EPOCH = Date.UTC(2026, 9, 21, 18);
Date.now = () => EPOCH + clock.now;
Object.defineProperty(globalThis, "performance", { value: { now: () => clock.now }, configurable: true });
Object.assign(globalThis, {
  setTimeout: (fn, ms = 0, ...args) => {
    clock.timers.set(++seq, { at: clock.now + Math.max(0, Number(ms) || 0), fn, args });
    return seq;
  },
  clearTimeout: (id) => clock.timers.delete(id),
  setInterval: (fn, ms = 0, ...args) => {
    const every = Math.max(1, Number(ms) || 0);
    clock.intervals.push({ next: clock.now + every, every, fn, args });
    return 0;
  },
  requestAnimationFrame: (fn) => globalThis.setTimeout(() => fn(clock.now), 50),
  cancelAnimationFrame: (id) => clock.timers.delete(id),
});
/** One turn of node's event loop: what the page's settled promises queued runs. */
export const turn = () => new Promise((done) => setImmediate(done));

/* ---- the window */
const html = readFileSync(new URL("../page.html", STATIC), "utf8");
export const doc = render(html.slice(html.indexOf("<body>") + 6, html.indexOf("</body>"))
  .replace(/<script[\s\S]*?<\/script>/g, ""));
export const location = { hash: "", pathname: "/" };
/* What the page listens for on the window, each listener once, as the browser keeps them. */
export const onWindow = {};
const goTo = (url) => { const at = String(url).indexOf("#"); location.hash = at < 0 ? "" : String(url).slice(at); };
Object.assign(globalThis, {
  window: globalThis, location,
  addEventListener: (type, listen) => { (onWindow[type] ??= new Set()).add(listen); },
  removeEventListener: (type, listen) => { onWindow[type]?.delete(listen); },
  history: { pushState: (s, t, url) => goTo(url), replaceState: (s, t, url) => goTo(url) },
  confirm: () => true, scrollBy: () => {},
  CSS: { escape: (s) => String(s).replace(/[^\w-]/g, (c) => `\\${c}`) },
});
