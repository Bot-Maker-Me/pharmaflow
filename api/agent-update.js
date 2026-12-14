/**
 * GET /api/agent-update?sha=<sha256 of the agent's flow.py>&version=<its version>&store_id=<store>
 * Auth: x-api-key = AGENT_API_KEY (same key the agent already uses).
 *
 * The agent calls this every ~10 minutes. The cloud answers with the flow.py that was deployed with
 * this version of the site (helper/flow.py in the repo), but only when it differs from the agent's copy,
 * is not older, and updates are not paused for that store. So: push to main = every pharmacy updates itself.
 *
 * Several files: the agent also sends mods=<name:sha,...> (its other .py files) and gets `modules` for the files in
 * AGENT_MODULES that differ, so flow.py can be split into modules later. Agents that send no `mods` get exactly the old
 * single-file answer (never an endless update loop on an old agent).
 *
 * Workstation helper: GET /api/agent-update?app=helper&shas=<name:sha,name:sha>&version=<v>  (no key: the workstation PCs hold no
 * secret, and the files served contain none). Answers with the files in HELPER_FILES that differ. Pause: HELPER_UPDATE_PAUSED=all.
 *
 * Env (optional): AGENT_UPDATE_PAUSED = "all" or comma-separated store ids that must NOT update
 *                 AGENT_UPDATE_ONLY   = comma-separated store ids; when set, only these update (pilot ring)
 */
import { createHash, timingSafeEqual } from "node:crypto";
import { readFileSync } from "node:fs";
import path from "node:path";

function send(res, status, body) {
  res.statusCode = status;
  res.setHeader("Content-Type", "application/json");
  res.setHeader("Cache-Control", "no-store");
  res.end(JSON.stringify(body));
}

function keyMatches(provided, expected) {
  if (typeof provided !== "string") return false;
  const a = Buffer.from(provided);
  const b = Buffer.from(expected);
  return a.length === b.length && timingSafeEqual(a, b);
}

const list = (v) => String(v || "").split(",").map((x) => x.trim().toLowerCase()).filter(Boolean);
const verOf = (text) => (String(text).match(/AGENT_CODE_VERSION\s*=\s*"([\d.]+)"/) || [])[1] || "0";
export function cmpVersion(a, b) {
  const x = String(a).split(".").map(Number), y = String(b).split(".").map(Number);
  for (let i = 0; i < Math.max(x.length, y.length); i++) {
    const d = (x[i] || 0) - (y[i] || 0);
    if (d) return d < 0 ? -1 : 1;
  }
  return 0;
}

const HELPER_FILES = ["workstation_helper.py", "kroll_driver.py"];   // add a new helper module here when one is split out
const AGENT_MODULES = [];                                              // the same for the agent (flow.py is still one file)
const shasOf = (v) => Object.fromEntries(String(v || "").split(",").map((x) => x.split(":")).filter((x) => x.length === 2));
const fileOf = (name) => {
  const buf = readFileSync(path.join(process.cwd(), "helper", name));
  return { name, buf, sha: createHash("sha256").update(buf).digest("hex") };
};
const helperVer = (text) => (String(text).match(/^VERSION\s*=\s*"([\d.]+)"/m) || [])[1] || "0";

function helperUpdate(req, res) {
  if (list(process.env.HELPER_UPDATE_PAUSED).includes("all")) return send(res, 200, { update: false, paused: true });
  const files = HELPER_FILES.map(fileOf);
  const latest = helperVer(files[0].buf.toString("utf8"));
  const q = req.query || {};
  if (cmpVersion(latest, String(q.version || "0")) < 0) return send(res, 200, { update: false, older: true, latest });
  const have = shasOf(q.shas);
  const changed = files.filter((f) => have[f.name] !== f.sha);
  if (!changed.length) return send(res, 200, { update: false, latest });
  return send(res, 200, {
    update: true, latest,
    files: changed.map((f) => ({ name: f.name, sha: f.sha, content_b64: f.buf.toString("base64") })),
  });
}

export default async function handler(req, res) {
  if (req.method === "GET" && req.query && req.query.app === "helper") {
    try { return helperUpdate(req, res); } catch { return send(res, 500, { error: "helper files not bundled" }); }
  }
  const expectedKey = process.env.AGENT_API_KEY;
  if (!expectedKey || expectedKey.length < 24) return send(res, 500, { error: "AGENT_API_KEY is not configured" });
  if (req.method !== "GET" || !keyMatches(req.headers["x-api-key"], expectedKey)) return send(res, 405, { error: "Method not allowed" });

  let buf;
  try {
    buf = readFileSync(path.join(process.cwd(), "helper", "flow.py"));
  } catch {
    return send(res, 500, { error: "agent file not bundled" });
  }
  const text = buf.toString("utf8");
  const latest = verOf(text);
  const sha = createHash("sha256").update(buf).digest("hex");

  const q = req.query || {};
  const store = String(q.store_id || "default").toLowerCase().slice(0, 64);
  const paused = list(process.env.AGENT_UPDATE_PAUSED);
  const only = list(process.env.AGENT_UPDATE_ONLY);
  if (paused.includes("all") || paused.includes(store)) return send(res, 200, { update: false, paused: true, latest, sha });
  if (only.length && !only.includes(store)) return send(res, 200, { update: false, ring: "later", latest, sha });

  const flowChanged = String(q.sha || "").toLowerCase() !== sha;
  const haveMods = shasOf(q.mods);
  const modules = "mods" in q ? AGENT_MODULES.map(fileOf).filter((m) => haveMods[m.name] !== m.sha) : [];
  if (!flowChanged && !modules.length) return send(res, 200, { update: false, latest, sha });
  if (cmpVersion(latest, String(q.version || "0")) < 0) return send(res, 200, { update: false, older: true, latest, sha });
  return send(res, 200, {
    update: true, latest, sha, size: buf.length,
    ...(flowChanged ? { content_b64: buf.toString("base64") } : {}),
    modules: modules.map((m) => ({ name: m.name, sha: m.sha, content_b64: m.buf.toString("base64") })),
  });
}
