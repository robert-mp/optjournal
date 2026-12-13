/* The Market tab's week strip as the reader meets it, run by `node --test`. */

import assert from "node:assert/strict";
import test from "node:test";

import { render } from "./dom.mjs";
import { S } from "../../src/optjournal/static/state.js";
import { M, market, marketView } from "../../src/optjournal/static/market-view.js";

const TITLE = "Core Personal Consumption Expenditures Price Index m/m";

/* A week as `events.market_data` sends it, its chips each value stored and each
   default the week lacks, with their counts, and how many rows the default shows. */
function week(events, { countries, impacts, default_events, ...over }) {
  const chips = (counts) => Object.entries(counts).map(([value, n]) => ({ value, events: n }));
  return { key: "", label: "This week", zone: "America/New_York", today: "2026-10-19",
    from_day: "2026-10-19", to_day: "2026-10-25", attribution: "ForexFactory",
    impact_source: "ForexFactory", ahead_source: "Nasdaq",
    countries: chips(countries), impacts: chips(impacts),
    default_countries: ["USD", "All"], default_impacts: ["High", "Medium"],
    total_events: events.length, default_events, events,
    week: [{ day: "2026-10-19", label: "Mon", dom: 19, today: true, ahead: false }], ...over };
}
/* The jobs block as the server sends it, the calendar's row the tab runs. */
const SCHEDULER = { scheduled: true, jobs: [{ job: "market", role: "calendar",
  label: "economic calendar", schedule: "Monday to Friday at 11:00 Dublin time", why_not: null }] };
const ev = (country, impact, title) => ({ day: "2026-10-19", title, country, impact,
  grade: 3, at: "08:30", forecast: null, previous: null });

let doc;
const ctx = { draw: () => { doc = render(market(), { actions: [marketView.actions], ctx }); } };
/* Each row's title, through the selector app.css lets break inside a long word. */
const shown = () => doc.querySelectorAll(".mkrow-h b").map((b) => b.textContent);

test("a day's line carries the event's whole title, which its own box ends with an ellipsis", () => {
  S.state = { scheduler: SCHEDULER, market: [week([{ day: "2026-10-19", title: TITLE, country: "USD", impact: "High",
    grade: 1, at: "08:30", forecast: null, previous: null }], { countries: { All: 0, USD: 1 },
    impacts: { High: 1, Medium: 0 }, default_events: 1 })] };
  M.marketday = null;
  doc = render(market());
  const lines = doc.querySelectorAll(".mkdot .mkt").map((line) => line.textContent);
  assert.deepEqual(lines, [TITLE]);
  assert.deepEqual(shown(), [TITLE], "the day's list prints the title whole");
});

test("every line of a day, the count past three and a quiet day's dash included, is its own truncating box", () => {
  S.state = { scheduler: SCHEDULER, market: [week(["A", "B", "C", "D"].map((t) => ev("USD", "High", t)), {
    countries: { All: 0, USD: 4 }, impacts: { High: 4, Medium: 0 }, default_events: 4,
    week: [{ day: "2026-10-19", label: "Mon", dom: 19, today: true, ahead: false },
      { day: "2026-10-20", label: "Tue", dom: 20, today: false, ahead: false }] })] };
  M.marketday = null;
  doc = render(market());
  const lines = doc.querySelectorAll(".mkdot")
    .map((line) => [line.textContent, line.querySelector(".mkt")?.textContent]);
  assert.deepEqual(lines, [["A", "A"], ["B", "B"], ["C", "C"], ["+1 more", "+1 more"], ["—", "—"]]);
});

test("the view opens on the server's defaults and every chip narrows from them by the one filter", () => {
  /* A quiet week: no default impact among what is stored. */
  S.state = { scheduler: SCHEDULER, market: [week([ev("USD", "Low", "A"), ev("USD", "Low", "B"),
    ev("EUR", "Low", "C"), ev("EUR", "Low", "D")], {
    countries: { All: 0, EUR: 2, USD: 2 }, impacts: { High: 0, Medium: 0, Low: 4 },
    default_events: 0 })] };
  Object.assign(M, { marketday: null, mkcountries: null, mkimpacts: null });
  ctx.draw();
  assert.deepEqual(shown(), [], "the default view shows what the Default button counts");
  doc.querySelector('[data-mkvalue="EUR"]').fire("click");
  assert.deepEqual(shown(), [], "a currency chip dropped the impact axis's default");
  assert.equal(doc.querySelector("[data-mkreset]").disabled, false);
  doc.querySelector('[data-mkvalue="Low"]').fire("click");
  assert.deepEqual(shown(), ["A", "B", "C", "D"]);
  doc.querySelector("[data-mkreset]").fire("click");
  assert.deepEqual(shown(), []);
  assert.equal(doc.querySelector("[data-mkreset]").disabled, true);
});

test("an empty week says whether it needs a fetch or a wider filter", () => {
  const said = (events, over) => {
    S.state = { scheduler: SCHEDULER, market: [week(events, over)] };
    Object.assign(M, { marketday: null, mkcountries: null, mkimpacts: null });
    ctx.draw();
    return doc.querySelector(".empty").textContent.replace(/\s+/g, " ").trim();
  };
  assert.match(said([], { countries: { All: 0, USD: 0 }, impacts: { High: 0, Medium: 0 },
    default_events: 0 }), /^No events stored for this week yet\./);
  assert.equal(said([ev("EUR", "Low", "A"), ev("EUR", "Low", "B")], {
    countries: { All: 0, EUR: 2, USD: 0 }, impacts: { High: 0, Medium: 0, Low: 2 },
    default_events: 0 }),
    "No events match this filter. 2 of 2 stored events hidden by the filter. Widen a row "
    + "above, or press All 2.");
  assert.equal(said([ev("EUR", "Low", "A")], {
    countries: { All: 0, EUR: 1, USD: 0 }, impacts: { High: 0, Medium: 0, Low: 1 },
    default_events: 0 }),
    "No events match this filter. 1 of 1 stored event hidden by the filter. Widen a row "
    + "above, or press All 1.");
});

test("every value the filter holds is a chip the reader can press off, so nothing chosen shows every row", () => {
  /* USD and EUR in the week, no `All` row: the server still draws the defaults
     it holds as chips, a 0-count one for `All` and for each missing impact. */
  S.state = { scheduler: SCHEDULER, market: [week([ev("USD", "High", "A"), ev("EUR", "High", "B")], {
    countries: { All: 0, EUR: 1, USD: 1 }, impacts: { High: 2, Medium: 0 }, default_events: 1 })] };
  Object.assign(M, { marketday: null, mkcountries: null, mkimpacts: null });
  ctx.draw();
  const pressed = () => doc.querySelectorAll("[data-mkaxis]")
    .filter((b) => b.getAttribute("aria-pressed") === "true").map((b) => b.dataset.mkvalue).sort();
  assert.deepEqual(pressed(), ["All", "High", "Medium", "USD"]);
  for (const value of pressed()) doc.querySelector(`[data-mkvalue="${value}"]`).fire("click");
  assert.deepEqual(pressed(), [], "the pressed chips are the Set");
  assert.deepEqual([...M.mkcountries, ...M.mkimpacts], []);
  assert.deepEqual(shown(), ["A", "B"]);
});

test("a day of the strip opens from the keyboard, Enter or Space pressed on it, as a button does", () => {
  S.state = { scheduler: SCHEDULER, market: [week([ev("USD", "High", "A"),
    { ...ev("USD", "High", "B"), day: "2026-10-20" }], {
    countries: { All: 0, USD: 2 }, impacts: { High: 2, Medium: 0 }, default_events: 2,
    week: [{ day: "2026-10-19", label: "Mon", dom: 19, today: true, ahead: false },
      { day: "2026-10-20", label: "Tue", dom: 20, today: false, ahead: false }] })] };
  Object.assign(M, { marketday: null, mkcountries: null, mkimpacts: null });
  ctx.draw();
  let prevented = 0;
  const key = (k, day) => doc.querySelector(`[data-marketday="${day}"]`)
    .fire("keydown", { key: k, preventDefault: () => prevented++ });
  key("Enter", "2026-10-20");
  assert.deepEqual(shown(), ["B"], "Enter on Tuesday did not list its events");
  key(" ", "2026-10-19");
  assert.deepEqual(shown(), ["A"], "Space on Monday did not list its events");
  assert.equal(prevented, 2);
});
