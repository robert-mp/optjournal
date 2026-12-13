/* A page in front of a server left running across an update: its banner holds
 * until the payload says the cause is gone, whatever the page says meanwhile. */
import assert from "node:assert/strict";
import { test } from "node:test";

import { $, PAYLOAD, advance, boot, count, press, serve, text } from "./shell.mjs";

const STALE = { ...PAYLOAD, version: "0.5.3", install: { ...PAYLOAD.install, restartable: true } };
let payload = STALE, restart;
serve((method, path) => (path === "/api/state" ? payload
  : path === "/api/pulse" ? { stamp: payload === "unreachable" ? "2" : payload.stamp,
    clock: PAYLOAD.clock, collection: {} }
  : path === "/api/restart" ? new Promise((done) => { restart = done; }) : undefined));
await boot();
/* Where the server can restart, the button is the whole instruction: the banner
   does not also ask for by hand what the button does. */
const RESTART = /^Bitácora was updated while it was running, so the figures on this page may be from the old version\. Restart it to load the new one\. Restart now$/;

test("a stale server's payload raises the restart banner, with its button", () => {
  assert.match(text("#hold"), RESTART);
  assert.ok($("#restartgo"));
});

test("a note raised over it, a failed read's, leaves the banner standing", async () => {
  const button = $("#restartgo");
  payload = "unreachable";
  await advance(60000);
  assert.match(text("#msg"), /^Could not read state: could not reach the journal/);
  assert.match(text("#hold"), RESTART);
  await advance(60000);
  assert.equal($("#restartgo"), button, "not written again, so it is announced once");
});

test("Restart now is drawn busy while its request is out, across a reload, and a second press sends nothing", async () => {
  payload = { ...STALE, stamp: "4" };
  const pressed = press("#restartgo");
  await advance(100);
  assert.equal($("#restartgo").disabled, true);
  await advance(60000);
  assert.deepEqual([count("GET /api/state"), $("#restartgo").disabled], [4, true],
    "the payload read again, its banner drawn again, the button still busy");
  await press("#restartgo");
  restart([409, { ok: false, kind: "stopping", message: "it is stopping already." }]);
  await pressed;
  await advance(100);
  assert.equal(count("POST /api/restart"), 1);
  assert.deepEqual([$("#restartgo").disabled, text("#msg")],
    [false, "Could not restart: it is stopping already."]);
});

test("the banner goes once a payload of the page's own release lands", async () => {
  payload = { ...PAYLOAD, stamp: "3" };
  await advance(60000);
  assert.deepEqual([text("#hold"), $("#hold").className, $("#restartgo")], ["", "", null]);
});

const SAYS = "Bitácora was updated while it was running, so the figures on this page may be "
  + "from the old version.";
const { version, ...unnamed } = PAYLOAD;
for (const [stamp, said, sent] of [["5", "says its code changed", { ...PAYLOAD, code_changed: true }],
  ["6", "names no version, and predates Restart now", { ...unnamed, install: { supervised: true } }]]) {
  test(`a server that ${said} raises the banner, with no Restart now where it does not say it can restart`, async () => {
    payload = { ...sent, stamp };
    await advance(60000);
    assert.deepEqual([text("#hold"), $("#hold").className, $("#restartgo")],
      [`${SAYS} Close its window and open Start optjournal again.`, "bad", null]);
  });
}

test("a restart that does not come back says the server's own remedy, which the banner left to its button", async () => {
  const remedy = "Stop optjournal serve and start it again.";
  payload = { ...STALE, stamp: "7", install: { ...STALE.install, remedy } };
  await advance(60000);
  assert.equal(text("#hold"), `${SAYS} Restart it to load the new one. Restart now`);
  const pressed = press("#restartgo");
  await advance(100);
  restart({ ok: true, boot: "b", wait_s: 3 });
  await advance(5000);
  await pressed;
  assert.deepEqual([count("GET /api/ping"), text("#msg")], [3, `optjournal has not come back. ${remedy}`]);
});
