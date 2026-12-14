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

test("helper: serves only the files that differ, no key needed", async () => {
  const one = async (query, env = {}) => {
    const old = { ...process.env }; Object.assign(process.env, env);
    let body = ""; const res = { setHeader() {}, end(b) { body = b; }, set statusCode(v) {} };
    await handler({ method: "GET", headers: {}, query }, res); process.env = old; return JSON.parse(body);
  };
  const h = (f) => createHash("sha256").update(readFileSync("helper/" + f)).digest("hex");
  const SPLIT = ["kroll_driver.py", "kroll_fax.py", "kroll_rx.py", "kroll_screen.py", "kroll_text.py", "workstation_helper.py"];
  // Older than the bridge (1.5.38): the frozen single-file helper first, never the split.
  const old = await one({ app: "helper", version: "1.5.37", shas: "" });
  assert.equal(old.update, true); assert.equal(old.latest, "1.5.38");
  assert.deepEqual(old.files.map((f) => f.name).sort(), ["kroll_driver.py", "workstation_helper.py"]);
  // The bridge itself: gets every part of the split.
  const bridged = await one({ app: "helper", version: "1.5.38", shas: `workstation_helper.py:${h("bridge/workstation_helper.py")},kroll_driver.py:${h("bridge/kroll_driver.py")}` });
  assert.deepEqual(bridged.files.map((f) => f.name).sort(), SPLIT);
  const current = SPLIT.map((f) => `${f}:${h(f)}`).join(",");
  const same = await one({ app: "helper", version: "1.5.39", shas: current });
  assert.equal(same.update, false);
  const part = await one({ app: "helper", version: "1.5.39", shas: current.replace(/kroll_rx\.py:[0-9a-f]+/, "kroll_rx.py:0") });
  assert.deepEqual(part.files.map((f) => f.name), ["kroll_rx.py"]);
  assert.equal((await one({ app: "helper", version: "1.4.0", shas: "" }, { HELPER_UPDATE_PAUSED: "all" })).update, false);
  assert.equal((await one({ app: "helper", version: "9.0.0", shas: "" })).update, false);
});

// Multi-file updates: an agent that reports its modules gets the same answer while flow.py is still one file,
// and an old agent that sends no `mods` keeps the exact single-file answer.
test("agent with mods: nothing changed means no update, changed flow.py still comes", async () => {
  assert.equal((await run({ sha, version: "1.4.0", mods: "other.py:abc" })).body.update, false);
  const r = await run({ sha: "0", version: "1.3.0", mods: "" });
  assert.equal(r.body.update, true);
  assert.ok(r.body.content_b64);
  assert.deepEqual(r.body.modules, []);
});
