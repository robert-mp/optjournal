/* A stand-in `document` over markup a view rendered, for the view modules' tests.
 *
 * Enough for a test to press what the view drew, through the view's registered
 * actions and the shell's own dispatcher (`render`'s `actions` and `ctx`):
 * elements, attributes, `dataset`, `value`, `classList`, text and focus. No layout;
 * `fire` runs every action hook from the element up, as the shell's one listener
 * does.
 *
 * With no `actions` it runs what the page registered on the document instead
 * (`addEventListener`), so the whole shell can boot over it (shell.mjs).
 */
import { readFileSync } from "node:fs";

import { dispatch, pressKey } from "../../src/optjournal/static/state.js";

const SHEET = readFileSync(new URL("../../src/optjournal/static/app.css", import.meta.url), "utf8")
  .replace(/\/\*[\s\S]*?\*\//g, "");

/* What app.css declares for one selector, by property, over every rule whose
   selector list names it (inside a query too), a later one winning: what the
   selector is painted with, however the source spells it. */
export function declared(selector) {
  const out = {};
  for (const [, selectors, body] of SHEET.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    if (!selectors.split(",").some((one) => one.trim() === selector)) continue;
    for (const decl of body.split(";")) {
      const at = decl.indexOf(":");
      if (at > 0) out[decl.slice(0, at).trim()] = decl.slice(at + 1).trim();
    }
  }
  return out;
}

const VOID = new Set(["area", "br", "col", "hr", "img", "input", "link", "meta", "source", "wbr"]);
const TAG = /<!--[\s\S]*?-->|<\/([\w-]+)\s*>|<([\w-]+)((?:\s+[^\s=>/]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+))?)*)\s*(\/?)>|([^<]+)/g;
const ATTR = /([^\s=>/]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g;
const ENTITY = { amp: "&", lt: "<", gt: ">", quot: '"', nbsp: " ", mdash: "—", Delta: "Δ" };
const text = (s) => s.replace(/&(#\d+|\w+);/g, (m, e) =>
  e[0] === "#" ? String.fromCodePoint(Number(e.slice(1))) : ENTITY[e] ?? m);

class Element {
  #value;
  constructor(tag, attrs, doc) {
    this.tagName = tag.toUpperCase();
    this.attrs = attrs;
    this.doc = doc;
    this.children = [];
    this.parentElement = null;
    this.text = "";
    this.value = attrs.value ?? "";
    this.checked = "checked" in attrs;
    this.disabled = "disabled" in attrs;
    const self = this;
    this.classList = {
      add: (...c) => self.setClasses([...self.classes(), ...c]),
      remove: (...c) => self.setClasses(self.classes().filter((k) => !c.includes(k))),
      toggle: (c, on = !self.classes().includes(c)) =>
        (on ? self.classList.add(c) : self.classList.remove(c), on),
      contains: (c) => self.classes().includes(c),
    };
  }
  get id() { return this.attrs.id ?? ""; }
  get type() { return this.attrs.type ?? (this.tagName === "INPUT" ? "text" : ""); }
  get max() { return this.attrs.max ?? ""; }
  /* A range holds a value inside its bounds and on its step, as a browser's does:
     one set past `max` reads as `max`, and one that is no number as the middle.
     Integer steps on a grid that starts at `min` only, as the page's one range is (replay-view.js). */
  get value() { return this.#value; }
  set value(v) {
    if (this.type !== "range") { this.#value = v; return; }
    const lo = Number(this.attrs.min ?? 0), hi = Number(this.max || 100);
    const n = String(v).trim() === "" ? NaN : Number(v);
    const step = Number(this.attrs.step || 1);
    const snap = (x) => lo + Math.round((x - lo) / step) * step;
    this.#value = String(Math.min(Math.max(snap(Number.isNaN(n) ? (lo + hi) / 2 : n), lo), hi));
  }
  get open() { return "open" in this.attrs; }
  set open(on) { if (on) this.attrs.open = ""; else delete this.attrs.open; }
  get attributes() { return Object.entries(this.attrs).map(([name, value]) => ({ name, value })); }
  get className() { return this.attrs.class ?? ""; }
  set className(v) { this.attrs.class = v; }
  classes() { return (this.attrs.class ?? "").split(/\s+/).filter(Boolean); }
  setClasses(c) { this.attrs.class = [...new Set(c)].join(" "); }
  get dataset() {
    const out = {};
    for (const [k, v] of Object.entries(this.attrs)) {
      if (k.startsWith("data-")) out[k.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase())] = v;
    }
    return out;
  }
  getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  get textContent() { return this.text; }
  set textContent(v) { this.writeOver(); this.text = String(v); this.children = []; }
  set innerHTML(html) { this.writeOver(); this.children = []; this.text = ""; parseInto(this, html, this.doc); }
  /* A browser hands focus to <body> when the focused element is written over. */
  writeOver() {
    if (this !== this.doc.activeElement && this.contains(this.doc.activeElement)) {
      this.doc.activeElement = this.doc.body;
    }
  }
  get isConnected() { return this.doc.root.contains(this); }
  contains(el) { return el === this || this.children.some((c) => c.contains(el)); }
  focus() { this.doc.activeElement = this; }
  getBoundingClientRect() { return { top: 0, left: 0, bottom: 0, right: 0, width: 0, height: 0 }; }
  /* No pseudo-class holds here: nothing is hovered, open as a popover or checked by CSS. */
  matches(selector) { return !selector.includes(":") && this.doc.root.querySelectorAll(selector).includes(this); }
  closest(selector) {
    let el = this;
    while (el && el.getAttribute && !el.matches(selector)) el = el.parentElement;
    return el && el.getAttribute ? el : null;
  }
  setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end; }
  fire(type, ev = {}) {
    const e = { target: this, defaultPrevented: false, ...ev,
      preventDefault() { e.defaultPrevented = true; ev.preventDefault?.(); } };
    const { actions, ctx } = this.doc;
    if (!actions) return Promise.all((this.doc.listeners[type] ?? []).map((listen) => listen(e)));
    if (type === "keydown") return pressKey(actions, e, ctx);
    return dispatch(actions, type === "click" ? ["click", "press"] : [type], e, ctx);
  }
  *descendants() { for (const c of this.children) { yield c; yield* c.descendants(); } }
  querySelectorAll(selector) {
    /* A space inside `[...]` is part of the attribute's value, not a combinator. */
    const groups = selector.split(",").map((s) => s.match(/(?:\[[^\]]*\]|[^\s[])+/g).map(compound));
    return [...this.descendants()].filter((el) => groups.some((g) => matches(el, g, this)));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
}

/* One compound selector: `tag#id.class[attr=value]`, any part optional. A value
   reads its backslash escapes as a browser does, so one `CSS.escape` wrote matches. */
function compound(s) {
  const tag = s.match(/^[\w-]+/)?.[0]?.toUpperCase() ?? null;
  const id = s.match(/#([\w-]+)/)?.[1] ?? null;
  const classes = [...s.matchAll(/\.([\w-]+)/g)].map((m) => m[1]);
  const attrs = [...s.matchAll(/\[([\w-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]/g)]
    .map((m) => [m[1], (m[2] ?? m[3] ?? m[4])?.replace(/\\(.)/g, "$1") ?? null]);
  return (el) => (!tag || el.tagName === tag) && (!id || el.id === id)
    && classes.every((c) => el.classes().includes(c))
    && attrs.every(([k, v]) => k in el.attrs && (v == null || el.attrs[k] === v));
}
function matches(el, chain, scope) {
  if (!chain.at(-1)(el)) return false;
  let rest = chain.slice(0, -1), node = el.parentElement;
  while (rest.length && node && node !== scope) {
    if (rest.at(-1)(node)) rest = rest.slice(0, -1);
    node = node.parentElement;
  }
  return rest.length === 0;
}

function parseInto(root, html, doc) {
  const open = [root];
  for (const m of html.matchAll(TAG)) {
    const [, close, tag, rawAttrs, selfClose, chars] = m;
    if (chars != null) {
      for (const el of open) el.text += text(chars);
    } else if (close) {
      const at = open.map((el) => el.tagName).lastIndexOf(close.toUpperCase());
      if (at > 0) open.length = at;
    } else if (tag) {
      const attrs = {};
      for (const a of (rawAttrs ?? "").matchAll(ATTR)) {
        attrs[a[1]] = text(a[2] ?? a[3] ?? a[4] ?? "");
      }
      const el = new Element(tag, attrs, doc);
      el.parentElement = open.at(-1);
      open.at(-1).children.push(el);
      if (!VOID.has(tag.toLowerCase()) && !selfClose) open.push(el);
    }
  }
  /* A <select> holds its selected option's value, else its first's, as a browser's does. */
  for (const sel of root.querySelectorAll("select")) {
    const opts = sel.querySelectorAll("option");
    const pick = opts.find((o) => "selected" in o.attrs) ?? opts[0];
    if (!("value" in sel.attrs) && pick) sel.value = pick.attrs.value ?? pick.text.trim();
  }
  /* A <textarea> holds its text, as a browser's does. */
  for (const box of root.querySelectorAll("textarea")) box.value = box.text;
}

/* The ids of every field drawn: what the shell's preserver can carry across a
   redraw, and only if the view registers it. */
export const fieldIds = (doc) => doc.querySelectorAll("input,textarea,select")
  .map((el) => el.id).filter(Boolean);

/* A document whose body is `html`, installed as the global the modules reach, its
   gestures running `actions` (a list of action tables) with the services `ctx`. */
export function render(html, { actions = null, ctx = null } = {}) {
  const doc = { activeElement: null, visibilityState: "visible", documentElement: { dataset: {} },
    actions, ctx, listeners: {} };
  doc.root = doc.body = new Element("html", {}, doc);
  parseInto(doc.root, html, doc);
  doc.querySelectorAll = (s) => doc.root.querySelectorAll(s);
  doc.querySelector = (s) => doc.root.querySelector(s);
  doc.getElementById = (id) => doc.root.querySelector(`#${id}`);
  doc.addEventListener = (type, listen) => { (doc.listeners[type] ??= []).push(listen); };
  globalThis.document = doc;
  return doc;
}
