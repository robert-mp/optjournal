/* A job's button pressed while its run's request is out: Sync, the calendar's Refresh
 * and the history import's Import now. A redraw keeps the pressed button held and busy,
 * a second press sends nothing, and the reply hands it back. */
import assert from "node:assert/strict";
import { test } from "node:test";

import { $, PAYLOAD, advance, boot, count, job, press, serve } from "./shell.mjs";

const STATE = { ...PAYLOAD,
  scheduler: { ...PAYLOAD.scheduler, jobs: [...PAYLOAD.scheduler.jobs,
    job("market", "calendar", "economic calendar", false)] },
  history_plan: { ...PAYLOAD.history_plan, chunks: [{ from: "2024-01-02" }] },
  market: [{ key: "", label: "This week", from_day: "2026-10-19", to_day: "2026-10-23",
    today: "2026-10-21", week: [], events: [], countries: [], impacts: [],
    default_countries: [], default_impacts: [], total_events: 0, default_events: 0,
    attribution: "", zone: "ET" }] };
const replies = {};
serve((method, path, body) => (path === "/api/state" ? STATE
  : path === "/api/jobs/run" ? new Promise((done) => { replies[body.job] = done; }) : undefined));
await boot();
const held = (sel) => [$(sel).disabled, $(sel).classList.contains("busy")];

for (const [button, sel, ran, open] of [["Sync", "#sync", "sync", null],
  ["Refresh", "#mkfetch", "market", '[data-tab="market"]'],
  ["Import now", "[data-job]", "history", "#cog"]]) {
  test(`${button} stays held through a redraw while its run's request is out, and a second press sends nothing`, async () => {
    if (open) await press(open);
    assert.deepEqual(held(sel), [false, false], "offered");
    const posts = count("POST /api/jobs/run");
    const pressed = press(sel);
    await advance(100);
    assert.deepEqual(held(sel), [true, true], "held at the press");
    await press("#edition");
    assert.deepEqual(held(sel), [true, true], "held through a redraw");
    if (ran === "history") assert.deepEqual(held("#sync"), [false, false], "only its own button");
    await press(sel);
    await advance(100);
    assert.equal(count("POST /api/jobs/run"), posts + 1);
    replies[ran]({ ok: true, tone: "ok", message: `${button} done.` });
    await pressed;
    assert.deepEqual(held(sel), [false, false], "handed back once the reply and its reload land");
  });
}

test("Sync's run holds Sync alone: Import now beside it stays offered", async () => {
  assert.ok($('[data-job="history"]'), "the settings panel is open");
  const pressed = press("#sync");
  await advance(100);
  assert.deepEqual([held("#sync"), held('[data-job="history"]')], [[true, true], [false, false]]);
  replies.sync({ ok: true, tone: "ok", message: "Sync done." });
  await pressed;
});
