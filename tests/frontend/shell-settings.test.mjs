/* In Settings the reader saves a query id, the token or the tastytrade pair and goes
 * on typing into its field: what they typed while the save was out is what the
 * field holds once the save and its reload land. A save that lands shows the value
 * stored and says so across its reload, one the server refuses keeps the text to
 * correct, and one that started collecting says so in the server's words. */
import assert from "node:assert/strict";
import { test } from "node:test";

import { $, PAYLOAD, advance, boot, count, press, serve, text, type } from "./shell.mjs";

/* Held until `saved(reply)`, or answered at once with `answer`, which stores the
   setting when it is a success. */
let saved, answer = null;
const stored = {};
serve((method, path, body) => {
  if (path === "/api/state") return { ...PAYLOAD, settings: { ...PAYLOAD.settings, ...stored } };
  if (!["/api/settings", "/api/settings/token", "/api/settings/tastytrade"].includes(path)) {
    return undefined;
  }
  if (!answer) return new Promise((done) => { saved = done; });
  if (answer.ok) Object.assign(stored, body);
  return answer;
});
await boot();

for (const [field, save, posts, reply] of [["#qid", "#qidsave", 1, { ok: true }],
  ["#cqid", "#cqidsave", 2, { ok: true }],
  ["#tok", "#toksave", 3, { ok: true, present: true, account: "reader", message: "Token stored." }]]) {
  test(`${field} keeps what was typed while its save was out`, async () => {
    if (!$(field)) await press("#cog");
    await type(field, " 7000001 ");
    const saving = press(save);
    await advance(100);
    await type(field, "70000010");
    saved(reply);
    await saving;
    assert.equal(count("POST /api/settings") + count("POST /api/settings/token"), posts);
    assert.equal($(field).value, "70000010");
  });
}

test("a tastytrade field corrected while the pair's save was out keeps the correction, and the other is cleared", async () => {
  await type("#ttsecret", "a-secret");
  await type("#ttrefresh", "a-refresh");
  const saving = press("#ttsave");
  await advance(100);
  await type("#ttrefresh", "a-refresh, corrected");
  saved({ ok: true, present: true, account: "reader", message: "tastytrade accepted them." });
  await saving;
  assert.equal(count("POST /api/settings/tastytrade"), 1);
  assert.deepEqual([$("#ttsecret").value, $("#ttrefresh").value], ["", "a-refresh, corrected"]);
});

test("a saved query id shows the value stored, trimmed, and says saved across its reload", async () => {
  answer = { ok: true };
  for (const [field, typed] of [["#qid", "  7654321  "], ["#cqid", " 7654322 "]]) {
    await type(field, typed);
    const reads = count("GET /api/state");
    await press(`${field}save`);
    await advance(0);
    assert.deepEqual([count("GET /api/state") - reads, $(field).value, text(`${field}msg`)],
      [1, typed.trim(), "saved"], field);
  }
});

test("a refused query id keeps the text to correct, and the server's reason, across a redraw", async () => {
  answer = { ok: false, kind: "query_id", message: "'abc' is not a Flex query id." };
  await type("#qid", "abc");
  await press("#qidsave");
  await advance(0);
  await press("#edition");
  assert.deepEqual([$("#qid").value, text("#qidmsg")], ["abc", "'abc' is not a Flex query id."]);
});

for (const collecting of [true, false]) {
  test(`a saved query id ${collecting ? "that started collecting says so in the server's words" : "that started nothing says only saved"}, and reads once`, async () => {
    const said = "Saved. Fetching the first statement now.";
    answer = { ok: true, collecting, ...(collecting ? { message: said } : {}) };
    await type("#qid", collecting ? "1111111" : "2222222");
    const reads = count("GET /api/state"), before = text("#msg");
    await press("#qidsave");
    await advance(0);
    assert.deepEqual([count("GET /api/state") - reads, text("#qidmsg"), text("#msg")],
      [1, "saved", collecting ? said : before]);
  });
}

test("going to a tab from the rail closes Settings", async () => {
  if (!$("#qid")) await press("#cog");
  await press('#rail [data-tab="calendar"]');
  assert.equal($("#qid"), null);
});
