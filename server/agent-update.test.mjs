import test from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import handler, { cmpVersion } from "../api/agent-update.js";

const KEY = "k".repeat(32);
const run = async (query, env = {}, key = KEY) => {
  const old = { ...process.env };
  process.env.AGENT_API_KEY = KEY;
  Object.assign(process.env, env);
  let status = 0, body = "";
  const res = { setHeader() {}, end(b) { body = b; }, set statusCode(v) { status = v; } };
  await handler({ method: "GET", headers: { "x-api-key": key }, query }, res);
  for (const k of Object.keys(env)) delete process.env[k];
  Object.assign(process.env, old);
  return { status, body: JSON.parse(body) };
};
const sha = createHash("sha256").update(readFileSync("helper/flow.py")).digest("hex");

test("version compare", () => { assert.equal(cmpVersion("1.4.0", "1.10.0"), -1); assert.equal(cmpVersion("1.4.0", "1.4.0"), 0); });
test("wrong key is refused", async () => { assert.equal((await run({}, {}, "x".repeat(32))).status, 405); });
test("same file: nothing to update", async () => { const r = await run({ sha, version: "1.4.0" }); assert.equal(r.body.update, false); });
test("different file: sends it", async () => {
  const r = await run({ sha: "0", version: "1.3.0", store_id: "a" });
  assert.equal(r.body.update, true); assert.equal(createHash("sha256").update(Buffer.from(r.body.content_b64, "base64")).digest("hex"), r.body.sha);
});
test("paused store and pilot ring", async () => {
  assert.equal((await run({ sha: "0", version: "1.3.0", store_id: "a" }, { AGENT_UPDATE_PAUSED: "a" })).body.update, false);
  assert.equal((await run({ sha: "0", version: "1.3.0", store_id: "b" }, { AGENT_UPDATE_ONLY: "a" })).body.update, false);
  assert.equal((await run({ sha: "0", version: "1.3.0", store_id: "a" }, { AGENT_UPDATE_ONLY: "a" })).body.update, true);
});
test("never sends an older agent", async () => { assert.equal((await run({ sha: "0", version: "9.0.0" })).body.update, false); });
