/**
 * POST /api/agent-fax   (x-api-key = AGENT_API_KEY)
 * The Kroll agent sends a fax that just arrived in Kroll's "Inbound Docs" (before staff made a pending Rx).
 * body: { store_id, mail_id, received, from, page_images:[dataUrl, ...every page in order], agent:{version,hostname} }
 * One Anthropic call decides "is this a prescription?" and extracts the fields; the result is stored in
 * inbound_faxes (one row per store + mail_id). Non-prescriptions (ads, reports) are stored as "other".
 */
import { brandGeneric, compareToDpd, dinInfo, findDinCandidates, genericWord, renameToGeneric } from "../server/dpd.js";
import { extractJson, keyMatches, parseDataUrl, sbHeaders, supabaseConfig, uploadPrivateImage } from "../server/agent-common.js";
import { applySigLearning, bumpMapping, inferMappings, insertFeedback } from "../server/learning.js";
import { sigFixIsSafe } from "../server/sig-safe.js";

const MODEL = process.env.EXTRACT_MODEL || process.env.ANTHROPIC_MODEL || "claude-sonnet-5-5";

function send(res, status, body) {
  res.statusCode = status;
  res.setHeader("Content-Type", "application/json");
  res.setHeader("Cache-Control", "no-store");
  res.end(JSON.stringify(body));
}

const FAX_PROMPT = `You read one fax received by a Canadian pharmacy. Return JSON only (no markdown):
{"doc_type":"prescription|refill_request|transfer|other","is_prescription":false,"summary":"max 12 words on what kind of fax this is, never any person names","scripts":[{"patient":{"full_name":"","dob":"YYYY-MM-DD","address":"street, city, postal code as printed","health_card_num":"","confidence":0.0},"prescriber":{"name":"","license_number":"","address":"clinic street, city, postal code from the letterhead","phone":"","fax":"","confidence":0.0},"medications":[{"drug_name":"","din":"","strength":"","quantity":0,"days_supply":0,"refills":0,"sig":"","is_compound":false,"confidence":0.0}],"overall_confidence":0.0}]}
is_prescription is true only for a new prescription or a refill/renewal authorization for a patient. Advertisements, flyers, reports, cover sheets, lab results and anything without a prescription are doc_type "other" with scripts []. DIN is 8 digits. strength is the strength of ONE tablet/capsule/unit only (for example "60 mg", "125 mcg", "5/325 mg"); if the fax gives only a total dose or a dosing schedule (for example "375 mg at bedtime plus 100 mg in the afternoon") leave strength empty and put the schedule in sig. quantity is the number of units to dispense; when the fax gives the amount only as a length of time ("for 100 days", "1 year", "dispense for 100 days") leave quantity 0 and put the number of days in days_supply (1 year = 365, 1 month = 30, 1 week = 7), else days_supply 0. Empty strings when unreadable. Phone and fax are the prescriber clinic's own numbers from the letterhead or stamp, never the fax machine header line at the very top of the page. If the patient has no date of birth on the fax leave dob empty. The fax can have several pages (the images, in order): read EVERY page. One script per patient: a patient's medications listed over several pages all go in that patient's one script; a different patient is a separate script. Cover sheets and blank pages add nothing.`;

async function readFax(dataUrls) {
  const apiKey = process.env.ANTHROPIC_API_KEY;
  if (!apiKey) return { error: "ANTHROPIC_API_KEY not set" };
  const list = (Array.isArray(dataUrls) ? dataUrls : [dataUrls]).map(parseDataUrl).filter(Boolean).slice(0, 8);
  if (!list.length) return { error: "invalid image data URL" };
  const pages = list.flatMap((p, i) => [
    ...(list.length > 1 ? [{ type: "text", text: `Page ${i + 1} of ${list.length}` }] : []),
    { type: "image", source: { type: "base64", media_type: p.media_type, data: p.data } },
  ]);
  const resp = await fetch("https://api.anthropic.com/v1/messages", {
    method: "POST",
    headers: { "content-type": "application/json", "x-api-key": apiKey, "anthropic-version": "2023-06-01" },
    body: JSON.stringify({
      model: MODEL,
      max_tokens: list.length > 1 ? 4096 : 2048,
      messages: [{
        role: "user",
        content: [...pages, { type: "text", text: FAX_PROMPT }],
      }],
    }),
  });
  if (!resp.ok) return { error: `Anthropic ${resp.status}: ${(await resp.text()).slice(0, 200)}` };
  const data = await resp.json();
  const text = (data.content || []).filter((c) => c.type === "text").map((c) => c.text).join("\n");
  try {
    return { result: extractJson(text) };
  } catch (e) {
    return { error: String(e.message || e) };
  }
}

/** Sig fixes staff made before (same sig text -> same correction, 2+ times). */
/** Health Canada check of every DIN read from the fax: does the official product match the drug, strength and form on the fax? */
async function attachDpdChecks(script) {
  const meds = Array.isArray(script?.medications) ? script.medications.slice(0, 4) : [];
  await Promise.all(meds.map(async (med) => {
    if (med?.is_compound) return;
    const digits = String(med?.din || "").replace(/\D/g, "");
    const race = (p) => Promise.race([p, new Promise((r) => setTimeout(() => r(null), 9000))]).catch(() => null);
    if (digits.length >= 7 && digits.length <= 8) {
      const info = await race(dinInfo(digits));
      if (!info) return;                                 // DPD unreachable: say nothing rather than guess
      const { status, notes } = compareToDpd(med, info);
      const generic = genericWord((info.ingredients || []).map((i) => i.name));
      if (info.found && generic) med.generic_name = generic;
      // A brand Health Canada lists as no longer marketed (Lasix): the pharmacy dispenses the generic (furosemide), so show
      // and search the generic and drop the old DIN; Kroll then picks the patient's own furosemide, else the usual one.
      if (info.found && info.marketed === false && generic && (info.ingredients || []).length === 1) renameToGeneric(med, generic, info.brand);
      med.dpd_check = {
        din: info.din, status, notes,
        official: info.found ? { brand: info.brand, ingredient: (info.ingredients || []).map((i) => i.name).join(" + "), strength: (info.ingredients || []).map((i) => `${i.strength} ${i.unit}`.trim()).join(" + "), form: info.form, marketed: info.marketed } : null,
      };
      return;
    }
    // No DIN on the fax (often a brand such as "Lasix"): DPD says which generic it is, so Kroll's history and drug search
    // look for "furosemide" instead of the brand the pharmacy may never have dispensed.
    if (!med?.drug_name) return;
    const found = await race(findDinCandidates({ drug_name: med.drug_name, strength: med.strength }));
    const generics = new Set((found?.candidates || []).map((c) => genericWord(String(c.ingredient || "").split(" + "))).filter(Boolean));
    if (generics.size === 1) med.generic_name = [...generics][0];
    // The brand itself has no marketed product any more (Lasix): DPD's old product says which generic it was.
    const brandTerm = String(med.drug_name).toLowerCase();
    if (med.generic_name && brandTerm.includes(med.generic_name)) return;     // the fax already names the generic
    const brandLive = (found?.candidates || []).some((c) => brandTerm.includes(String(c.brand || "").toLowerCase().split(/[^a-z]+/)[0] || "\u0000"));
    if (!brandLive) {
      const old = await race(brandGeneric(med.drug_name));
      if (old?.generic && !old.marketed && !brandTerm.includes(old.generic)) renameToGeneric(med, old.generic, old.brand);
    }
  }));
}

async function loadSigMappings(cfg, storeId) {
  try {
    const q = new URLSearchParams({
      store_id: `eq.${storeId}`,
      kind: "eq.text_replace",
      source_key: "like.*sig::*",
      hit_count: "gte.2",
      select: "kind,source_key,target_value,hit_count",
      limit: "300",
    });
    const resp = await fetch(`${cfg.url}/rest/v1/learned_mappings?${q}`, { headers: sbHeaders(cfg.key) });
    return resp.ok ? await resp.json() : [];
  } catch {
    return [];
  }
}

/** Apply a learned sig fix only if it is a wording / note change; otherwise leave the sig and add a hint. */
function applyLearnedSig(script, mappings) {
  const med = script?.medications?.[0];
  if (!med || !med.sig) return script;
  const fix = applySigLearning(med.sig, mappings);
  if (!fix.applied) return script;
  if (sigFixIsSafe(fix.applied.from, fix.applied.to)) {
    med.sig_raw = med.sig;
    med.sig = fix.sig;
    med.sig_learned = fix.applied;
  } else {
    med.sig_hint = fix.applied;
  }
  return script;
}

/** GET ?pending_learn=1&store_id=  -> faxes pushed to Kroll that the agent has not yet compared with Kroll's final Rx. */
async function listPendingLearn(req, res, cfg) {
  const q = new URL(req.url, "http://x").searchParams;
  const storeId = String(q.get("store_id") || "default").slice(0, 64);
  if (!cfg) return send(res, 200, { ok: true, items: [] });
  const params = new URLSearchParams({
    store_id: `eq.${storeId}`,
    status: "eq.pushed",
    learned_at: "is.null",
    select: "mail_id,pushed,pushed_at,ocr",
    order: "pushed_at.asc",
    limit: "30",
  });
  const resp = await fetch(`${cfg.url}/rest/v1/inbound_faxes?${params}`, { headers: sbHeaders(cfg.key) });
  return send(res, resp.ok ? 200 : 502, { ok: resp.ok, items: resp.ok ? await resp.json() : [] });
}

/** GET ?recent=N&store_id=  -> OCR of the newest N prescription faxes (agent-only: used by `flow.py --match-test`). */
async function listRecentScripts(req, res, cfg) {
  const q = new URL(req.url, "http://x").searchParams;
  const storeId = String(q.get("store_id") || "default").slice(0, 64);
  const n = Math.min(30, Math.max(1, Number(q.get("recent")) || 10));
  if (!cfg) return send(res, 200, { ok: true, items: [] });
  const params = new URLSearchParams({
    store_id: `eq.${storeId}`,
    is_prescription: "eq.true",
    select: "mail_id,ocr",
    order: "mail_id.desc",
    limit: String(n),
  });
  const resp = await fetch(`${cfg.url}/rest/v1/inbound_faxes?${params}`, { headers: sbHeaders(cfg.key) });
  return send(res, resp.ok ? 200 : 502, { ok: resp.ok, items: resp.ok ? await resp.json() : [] });
}

/**
 * POST { type:"fax_result", store_id, mail_id, found, final:{sig,qty,refills}, give_up }
 * The agent looked in Kroll for the Rx staff finished from a pushed fax. When the final sig differs from the
 * fax's own sig, store the correction so the next fax with that sig is fixed (wording only) or hinted.
 */
async function handleFaxResult(body, res, cfg) {
  const mailId = Number(body.mail_id);
  if (!Number.isSafeInteger(mailId) || !cfg) return send(res, 400, { error: "mail_id required" });
  const storeId = String(body.store_id || "default").slice(0, 64);
  const filter = `store_id=eq.${encodeURIComponent(storeId)}&mail_id=eq.${mailId}`;
  const cur = await fetch(`${cfg.url}/rest/v1/inbound_faxes?${filter}&select=pushed,ocr`, { headers: sbHeaders(cfg.key) });
  const row = cur.ok ? (await cur.json())[0] : null;
  if (!row) return send(res, 404, { error: "fax not found" });
  const med = row.ocr?.scripts?.[0]?.medications?.[0] || {};
  const original = String(med.sig_raw || med.sig || "").trim();
  const final = String(body.final?.sig || "").trim();
  const result = { found: Boolean(body.found), final_sig: final || null, learned: false, safe: null };
  if (body.found && original && final && original.replace(/\s+/g, " ").toUpperCase() !== final.replace(/\s+/g, " ").toUpperCase()) {
    const headers = sbHeaders(cfg.key);
    const rows = [{
      store_id: storeId, field_path: "medications[0].sig", original_value: original.slice(0, 400), corrected_value: final.slice(0, 400),
      source: "fax_staff", pending_rx_id: null,
      context: { source: "fax_staff", mail_id: mailId, drug_name: med.drug_name || null },
    }];
    if (await insertFeedback(cfg, headers, rows)) {
      for (const m of inferMappings(storeId, rows)) await bumpMapping(cfg, headers, m);
      result.learned = true;
      result.safe = sigFixIsSafe(original, final);
    }
  }
  const upd = await fetch(`${cfg.url}/rest/v1/inbound_faxes?${filter}`, {
    method: "PATCH",
    headers: sbHeaders(cfg.key, { Prefer: "return=minimal" }),
    body: JSON.stringify({ learned_at: new Date().toISOString(), learn_result: result }),
  });
  return send(res, upd.ok ? 200 : 502, { ok: upd.ok, ...result });
}

/**
 * Faxes read before the address / phone fields existed: read ONE of them again from the stored page image, add the
 * missing fields (nothing already read is overwritten) and clear the Kroll lookups so the agent redoes them with the address.
 */
async function rereadOne(cfg, storeId) {
  try {
    const q = new URLSearchParams({
      store_id: `eq.${storeId}`, is_prescription: "eq.true", status: "eq.new", "ocr->scripts->0->patient->>address": "is.null",
      page_image_url: "like.private:*", select: "mail_id,ocr,page_image_url", order: "mail_id.desc", limit: "1",
    });
    const r = await fetch(`${cfg.url}/rest/v1/inbound_faxes?${q}`, { headers: sbHeaders(cfg.key) });
    if (!r.ok) return;
    const row = (await r.json())[0];
    if (!row?.ocr?.scripts?.[0]) return;
    const path = String(row.page_image_url).replace(/^private:/, "");
    const img = await fetch(`${cfg.url}/storage/v1/object/rx-images/${path}`, { headers: { apikey: cfg.key, Authorization: `Bearer ${cfg.key}` } });
    let again = null;
    if (img.ok) {
      const dataUrl = `data:${img.headers.get("content-type") || "image/jpeg"};base64,${Buffer.from(await img.arrayBuffer()).toString("base64")}`;
      const { result, error } = await readFax(dataUrl);
      if (error) return;                       // try again on the next poll
      again = result?.scripts?.[0] || null;
    }
    const sc = row.ocr.scripts[0];
    sc.patient = { ...(sc.patient || {}), address: String(again?.patient?.address || ""), dob: sc.patient?.dob || String(again?.patient?.dob || "") };
    sc.prescriber = { ...(sc.prescriber || {}), address: String(again?.prescriber?.address || ""), phone: String(again?.prescriber?.phone || ""),
      fax: String(again?.prescriber?.fax || ""), license_number: sc.prescriber?.license_number || String(again?.prescriber?.license_number || "") };
    await fetch(`${cfg.url}/rest/v1/inbound_faxes?store_id=eq.${encodeURIComponent(storeId)}&mail_id=eq.${row.mail_id}`, {
      method: "PATCH", headers: sbHeaders(cfg.key, { Prefer: "return=minimal" }),
      body: JSON.stringify({ ocr: row.ocr, kroll_patient: null, kroll_enrich: null }),
    });
  } catch (e) {
    console.warn("[agent-fax] reread failed", String(e?.message || e).slice(0, 120));
  }
}

/**
 * Open faxes read before discontinued brands were switched to their generic: rename from the stored Health Canada check
 * (no AI, no DPD call) and clear the Kroll lookups so the agent searches the patient's history for the generic.
 */
async function upgradeDiscontinued(cfg, storeId) {
  try {
    const q = new URLSearchParams({ store_id: `eq.${storeId}`, is_prescription: "eq.true", status: "eq.new", select: "mail_id,ocr", order: "mail_id.desc", limit: "100" });
    const r = await fetch(`${cfg.url}/rest/v1/inbound_faxes?${q}`, { headers: sbHeaders(cfg.key) });
    if (!r.ok) return;
    for (const row of await r.json()) {
      let changed = false;
      for (const sc of row?.ocr?.scripts || []) {
        for (const med of sc?.medications || []) {
          const off = med?.dpd_check?.official;
          if (med?.brand_on_fax || !off || off.marketed !== false || !med.generic_name || String(off.ingredient || "").includes("+")) continue;
          renameToGeneric(med, med.generic_name, off.brand);
          changed = true;
        }
      }
      if (!changed) continue;
      await fetch(`${cfg.url}/rest/v1/inbound_faxes?store_id=eq.${encodeURIComponent(storeId)}&mail_id=eq.${row.mail_id}`, {
        method: "PATCH", headers: sbHeaders(cfg.key, { Prefer: "return=minimal" }), body: JSON.stringify({ ocr: row.ocr, kroll_enrich: null }),
      });
    }
  } catch (e) {
    console.warn("[agent-fax] discontinued upgrade failed", String(e?.message || e).slice(0, 120));
  }
}

/** POST {type:"fax_pages", mail_id, page_count, page_images:[page 2, 3, ...]} -> keep every page of a fax already read (no OCR). */
async function handleFaxPages(body, res, cfg) {
  const mailId = Number(body.mail_id);
  if (!Number.isSafeInteger(mailId) || mailId <= 0 || !cfg) return send(res, 400, { error: "mail_id required" });
  const storeId = String(body.store_id || "default").slice(0, 64);
  const where = `store_id=eq.${encodeURIComponent(storeId)}&mail_id=eq.${mailId}`;
  const r = await fetch(`${cfg.url}/rest/v1/inbound_faxes?${where}&select=ocr,page_image_url&limit=1`, { headers: sbHeaders(cfg.key) });
  const row = r.ok ? (await r.json())[0] : null;
  if (!row?.ocr) return send(res, 404, { error: "fax not stored" });
  const images = Array.isArray(body.page_images) ? body.page_images.filter(Boolean).slice(0, 7) : [];
  const more = await Promise.all(images.map((img, i) => uploadPrivateImage(cfg, `${storeId}/fax-${mailId}-p${i + 2}.jpg`, img)));
  const count = Math.max(1, Math.min(8, Number(body.page_count) || 1));
  row.ocr.page_count = count;
  row.ocr.pages_read = row.ocr.pages_read || 1;          // the stored reading saw page 1 only
  row.ocr.page_image_urls = [row.page_image_url, ...more].filter(Boolean);
  const upd = await fetch(`${cfg.url}/rest/v1/inbound_faxes?${where}`, {
    method: "PATCH", headers: sbHeaders(cfg.key, { Prefer: "return=minimal" }), body: JSON.stringify({ ocr: row.ocr }),
  });
  return send(res, upd.ok ? 200 : 502, { ok: upd.ok, pages: row.ocr.page_image_urls.length });
}

/** GET ?unresolved=N&store_id= -> new prescription faxes whose Kroll patient was not looked up yet (agent-only). */
async function listUnresolved(req, res, cfg) {
  const q = new URL(req.url, "http://x").searchParams;
  const storeId = String(q.get("store_id") || "default").slice(0, 64);
  const n = Math.min(20, Math.max(1, Number(q.get("unresolved")) || 10));
  if (!cfg) return send(res, 200, { ok: true, items: [] });
  // rereadOne(cfg, storeId) is switched off: re-reading old faxes cost credit; new faxes already carry address/phone/fax.
  await upgradeDiscontinued(cfg, storeId);
  const params = new URLSearchParams({
    store_id: `eq.${storeId}`, is_prescription: "eq.true", status: "eq.new", kroll_enrich: "is.null",
    select: "mail_id,ocr", order: "mail_id.desc", limit: String(n),
  });
  const resp = await fetch(`${cfg.url}/rest/v1/inbound_faxes?${params}`, { headers: sbHeaders(cfg.key) });
  return send(res, resp.ok ? 200 : 502, { ok: resp.ok, items: resp.ok ? await resp.json() : [] });
}

/** GET ?have=1,2,3&store_id= -> which of these mail ids the cloud already stores (agent-only). */
async function listHave(req, res, cfg) {
  const q = new URL(req.url, "http://x").searchParams;
  const storeId = String(q.get("store_id") || "default").slice(0, 64);
  const ids = String(q.get("have") || "").split(",").map(Number).filter((n) => Number.isSafeInteger(n) && n > 0).slice(0, 200);
  if (!cfg || !ids.length) return send(res, 200, { ok: true, have: [] });
  const resp = await fetch(`${cfg.url}/rest/v1/inbound_faxes?store_id=eq.${encodeURIComponent(storeId)}&mail_id=in.(${ids.join(",")})&select=mail_id,is_prescription,status,page_count:ocr->page_count`, { headers: sbHeaders(cfg.key) });
  const rows = resp.ok ? await resp.json() : [];
  // Open prescriptions stored before every page was kept: the agent uploads their pages (pictures only, no AI cost).
  const needPages = rows.filter((r) => r.is_prescription && r.status === "new" && r.page_count == null).map((r) => r.mail_id);
  return send(res, resp.ok ? 200 : 502, { ok: resp.ok, have: rows.map((r) => r.mail_id), need_pages: needPages });
}

/** GET ?open_faxes=1&store_id= -> pending prescription faxes with Kroll patient id and, per medication, every DIN that would count as "filled" (agent-only). */
async function listOpenForFilledCheck(req, res, cfg) {
  const q = new URL(req.url, "http://x").searchParams;
  const storeId = String(q.get("store_id") || "default").slice(0, 64);
  if (!cfg) return send(res, 200, { ok: true, items: [] });
  const params = new URLSearchParams({
    store_id: `eq.${storeId}`, is_prescription: "eq.true", status: "eq.new", select: "mail_id,received_label,ocr,kroll_patient,kroll_enrich",
    order: "mail_id.desc", limit: "300",
  });
  const resp = await fetch(`${cfg.url}/rest/v1/inbound_faxes?${params}&or=(kroll_state.is.null,kroll_state.eq.pending)`, { headers: sbHeaders(cfg.key) });
  if (!resp.ok) return send(res, 502, { ok: false, items: [] });
  const din = (v) => String(v ?? "").replace(/\D/g, "");
  const items = [];
  for (const row of await resp.json()) {
    const kp = row.kroll_patient;
    const pat = Number(kp?.pat_id);
    const meds = row.ocr?.scripts?.[0]?.medications;
    if (!(kp && ["exact", "corrected"].includes(kp.status) && Number.isSafeInteger(pat) && pat > 0 && Array.isArray(meds) && meds.length && row.received_label)) continue;
    const en = row.kroll_enrich || {};
    const sets = meds.map((m, i) => {
      const dr = en.meds?.[i]?.drug ?? (i === 0 ? en.drug : null);
      const out = new Set([din(m?.din), din(en.meds?.[i]?.din_fill), i === 0 ? din(en.fills?.din) : ""]);
      for (const c of dr?.candidates || []) if (!c.other_strength) out.add(din(c.din));   // same drug and strength under another brand counts as filled too
      for (const sp of dr?.splits || []) for (const pr of sp.pairs || []) for (const pt of pr.parts || []) out.add(din(pt.din));
      out.delete("");
      return [...out].slice(0, 12);
    });
    if (sets.some((a) => !a.length)) continue;
    items.push({ mail_id: row.mail_id, received: row.received_label, pat_id: pat, meds: sets });
  }
  return send(res, 200, { ok: true, items });
}

/** POST { type:"kroll_filled", store_id, ids:[mail_id] } - the agent found the Rx in Kroll for these pending faxes; hide them from To do. */
async function handleKrollFilled(body, res, cfg) {
  if (!cfg) return send(res, 503, { error: "Database not configured" });
  const storeId = String(body.store_id || "default").slice(0, 64);
  const ids = (Array.isArray(body.ids) ? body.ids : []).map(Number).filter((n) => Number.isSafeInteger(n) && n > 0).slice(0, 300);
  if (!ids.length) return send(res, 200, { ok: true, n: 0 });
  const r = await fetch(`${cfg.url}/rest/v1/inbound_faxes?store_id=eq.${encodeURIComponent(storeId)}&mail_id=in.(${ids.join(",")})&status=eq.new`, {
    method: "PATCH", headers: sbHeaders(cfg.key, { Prefer: "return=minimal" }), body: JSON.stringify({ kroll_state: "filled" }),
  });
  return send(res, r.ok ? 200 : 502, { ok: r.ok, n: ids.length });
}

/** POST { type:"kroll_patient", store_id, mail_id, kroll_patient:{status,pat_id,first,last,score,n_dob,dob_swapped} } */
async function handleKrollPatient(body, res, cfg) {
  const mailId = Number(body.mail_id);
  if (!Number.isSafeInteger(mailId) || !cfg) return send(res, 400, { error: "mail_id required" });
  const kp = body.kroll_patient || {};
  const clean = {
    status: ["exact", "corrected", "ambiguous", "none"].includes(kp.status) ? kp.status : "none",
    pat_id: Number.isSafeInteger(Number(kp.pat_id)) ? Number(kp.pat_id) : null,
    first: String(kp.first || "").slice(0, 60), last: String(kp.last || "").slice(0, 60),
    dob: /^\d{4}-\d{2}-\d{2}$/.test(String(kp.dob || "")) ? String(kp.dob) : "", matched_by: ["dob", "name", "address", "name+address"].includes(kp.matched_by) ? kp.matched_by : "", score: Number(kp.score) || 0, n_dob: Number(kp.n_dob) || 0, dob_swapped: Boolean(kp.dob_swapped), tie_broken: Boolean(kp.tie_broken),
    candidates: (Array.isArray(kp.candidates) ? kp.candidates : []).slice(0, 3).map((c) => ({ first: String(c.first || "").slice(0, 60), last: String(c.last || "").slice(0, 60), score: Number(c.score) || 0 })),
  };
  const storeId = String(body.store_id || "default").slice(0, 64);
  const upd = await fetch(`${cfg.url}/rest/v1/inbound_faxes?store_id=eq.${encodeURIComponent(storeId)}&mail_id=eq.${mailId}`, {
    method: "PATCH", headers: sbHeaders(cfg.key, { Prefer: "return=minimal" }), body: JSON.stringify({ kroll_patient: clean }),
  });
  return send(res, upd.ok ? 200 : 502, { ok: upd.ok });
}

/** POST { type:"sig_style", store_id, style:{forms,take,upper,samples} } - how this pharmacy writes sigs (learned from Kroll). */
async function handleSigStyle(body, res, cfg) {
  if (!cfg) return send(res, 400, { error: "not configured" });
  const st = body.style && typeof body.style === "object" ? body.style : {};
  const forms = {};
  for (const [k, v] of Object.entries(st.forms && typeof st.forms === "object" ? st.forms : {})) {
    if (/^[A-Z ]{2,20}$/.test(k)) forms[k] = String(v).toUpperCase().replace(/[^A-Z0-9 /]/g, "").slice(0, 24);
  }
  const top = (Array.isArray(st.top) ? st.top : []).slice(0, 60).map((x) => ({ p: String(x?.p ?? "").slice(0, 80), n: Number(x?.n) || 0 }));
  const common = (Array.isArray(st.common) ? st.common : []).slice(0, 600).map((x) => ({ s: String(x?.s ?? "").slice(0, 120), n: Number(x?.n) || 0 })).filter((x) => x.s && x.n >= 5);
  const recent = (Array.isArray(st.recent) ? st.recent : []).slice(0, 40).map((x) => ({ p: String(x?.p ?? "").slice(0, 80), n: Number(x?.n) || 0 }));
  const style = { forms, common, recent, take: st.take === true, upper: st.upper !== false, samples: Number(st.samples) || 0, code: st.code === true, code_po: st.code_po === true,
    time: ["dot_sp", "plain", "sp"].includes(st.time) ? st.time : "plain", dur: ["fd", "f_days", "x"].includes(st.dur) ? st.dur : "x", top };
  const storeId = String(body.store_id || "default").slice(0, 64);
  const r = await fetch(`${cfg.url}/rest/v1/sig_style?on_conflict=store_id`, {
    method: "POST", headers: sbHeaders(cfg.key, { Prefer: "resolution=merge-duplicates,return=minimal" }),
    body: JSON.stringify({ store_id: storeId, style, updated_at: new Date().toISOString() }),
  });
  return send(res, r.ok ? 200 : 502, { ok: r.ok });
}

/** POST { type:"kroll_enrich", store_id, mail_id, kroll_enrich:{doctor,drug,last_rx,fills} } - what Kroll knows about the fax. */
async function handleKrollEnrich(body, res, cfg) {
  const mailId = Number(body.mail_id);
  if (!Number.isSafeInteger(mailId) || !cfg) return send(res, 400, { error: "mail_id required" });
  const e = body.kroll_enrich && typeof body.kroll_enrich === "object" ? body.kroll_enrich : {};
  const str = (v, n = 80) => String(v ?? "").slice(0, n);
  const d = e.doctor || {};
  const cands = (Array.isArray(e.drug?.candidates) ? e.drug.candidates : []).slice(0, 5).map((c) => ({
    din: str(c.din, 12), name: str(c.name, 80), uses: Number(c.uses) || 0, in_history: Boolean(c.in_history),
  }));
  const cleanDrug = (dr) => ({
    candidates: (Array.isArray(dr?.candidates) ? dr.candidates : []).slice(0, 8).map((c) => ({ din: str(c.din, 12), name: str(c.name, 80), uses: Number(c.uses) || 0, in_history: Boolean(c.in_history), exact: c.exact !== false, other_strength: c.other_strength === true })),
    splits: (Array.isArray(dr?.splits) ? dr.splits : []).slice(0, 3).map((sp) => ({
      dose: str(sp?.dose, 20),
      pairs: (Array.isArray(sp?.pairs) ? sp.pairs : []).slice(0, 2).map((pr) => ({
        n: Number(pr?.n) || 0,
        parts: (Array.isArray(pr?.parts) ? pr.parts : []).slice(0, 2).map((pt) => ({ strength: str(pt?.strength, 20), din: str(pt?.din, 12), name: str(pt?.name, 80) })),
      })),
    })),
    pick: dr?.pick ? str(dr.pick, 12) : null, reason: str(dr?.reason, 120), replaces: str(dr?.replaces, 12),
    sigs: (Array.isArray(dr?.sigs) ? dr.sigs : []).slice(0, 4).map((x) => ({ sig: str(x?.sig, 300), n: Number(x?.n) || 0 })),
  });
  const cleanLast = (l) => (l ? { din: str(l.din, 12), sig: str(l.sig, 300), qty: l.qty ?? null, refills: l.refills ?? null, filled: str(l.filled, 10) } : null);
  const clean = {
    meds: (Array.isArray(e.meds) ? e.meds : []).slice(0, 12).map((m) => ({ drug: cleanDrug(m?.drug), last_rx: cleanLast(m?.last_rx), din_fill: m?.din_fill ? str(m.din_fill, 12) : "" })),
    doctor: { status: ["found", "by_name", "by_address", "several", "none"].includes(d.status) ? d.status : "none", first: str(d.first, 40), last: str(d.last, 40),
              licence: str(d.licence, 20), name_ok: d.name_ok === true ? true : d.name_ok === false ? false : null,
              choices: (Array.isArray(d.choices) ? d.choices : []).slice(0, 5).map((c) => ({ first: str(c.first, 40), last: str(c.last, 40), licence: str(c.licence, 20), score: Number(c.score) || 0 })) },
    drug: cleanDrug(e.drug),
    last_rx: e.last_rx ? { din: str(e.last_rx.din, 12), sig: str(e.last_rx.sig, 300), qty: e.last_rx.qty ?? null, refills: e.last_rx.refills ?? null, filled: str(e.last_rx.filled, 10) } : null,
    fills: { ...(e.fills?.licence ? { licence: str(e.fills.licence, 20) } : {}), ...(e.fills?.din ? { din: str(e.fills.din, 12) } : {}), ...(e.fills?.doctor_name ? { doctor_name: str(e.fills.doctor_name, 80) } : {}) },
  };
  const storeId = String(body.store_id || "default").slice(0, 64);
  const upd = await fetch(`${cfg.url}/rest/v1/inbound_faxes?store_id=eq.${encodeURIComponent(storeId)}&mail_id=eq.${mailId}`, {
    method: "PATCH", headers: sbHeaders(cfg.key, { Prefer: "return=minimal" }), body: JSON.stringify({ kroll_enrich: clean }),
  });
  return send(res, upd.ok ? 200 : 502, { ok: upd.ok });
}

/**
 * The agent reports which inbound faxes are still PENDING in Kroll (unread and not deleted for the recipient).
 * Faxes in the list become 'pending'; faxes received since `since_label` (Kroll server time) that are not in it
 * became 'processed'. Display only: the fax status (new / pushed / dismissed) is never touched here.
 */
async function handleKrollPending(body, res, cfg) {
  if (!cfg) return send(res, 503, { error: "Database not configured" });
  const storeId = String(body.store_id || "default").slice(0, 64);
  const ids = (Array.isArray(body.ids) ? body.ids : []).map(Number).filter((n) => Number.isSafeInteger(n) && n > 0).slice(0, 2000);
  const since = String(body.since_label || "");
  if (!/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(since)) return send(res, 400, { error: "since_label required (YYYY-MM-DD HH:MM:SS)" });
  const base = `${cfg.url}/rest/v1/inbound_faxes?store_id=eq.${encodeURIComponent(storeId)}`;
  const hdr = sbHeaders(cfg.key, { Prefer: "return=minimal" });
  const patch = (q, state) => fetch(`${base}&${q}`, { method: "PATCH", headers: hdr, body: JSON.stringify({ kroll_state: state }) });
  const list = ids.join(",");
  const calls = [];
  if (ids.length) calls.push(patch(`mail_id=in.(${list})&or=(kroll_state.is.null,kroll_state.eq.pending,kroll_state.eq.processed)`, "pending"));
  calls.push(patch(`received_label=lt.${encodeURIComponent(since)}${ids.length ? `&mail_id=not.in.(${list})` : ""}&or=(kroll_state.is.null,kroll_state.eq.pending)`, "processed"));
  calls.push(patch(`received_label=gte.${encodeURIComponent(since)}${ids.length ? `&mail_id=not.in.(${list})` : ""}&or=(kroll_state.is.null,kroll_state.eq.pending)`, "processed"));
  const results = await Promise.all(calls);
  return send(res, results.every((r) => r.ok) ? 200 : 502, { ok: results.every((r) => r.ok), pending: ids.length });
}

export const config = { maxDuration: 60 };

export default async function handler(req, res) {
  const expected = process.env.AGENT_API_KEY;
  if (!expected || expected.length < 16) return send(res, 503, { error: "AGENT_API_KEY not configured" });
  if (!keyMatches(req.headers["x-api-key"], expected)) return send(res, 401, { error: "Unauthorized" });
  if (req.method === "GET") {
    const q = new URL(req.url, "http://x").searchParams;
    if (q.get("have")) return listHave(req, res, supabaseConfig());
    if (q.get("open_faxes")) return listOpenForFilledCheck(req, res, supabaseConfig());
    if (q.get("unresolved")) return listUnresolved(req, res, supabaseConfig());
    return q.get("recent") ? listRecentScripts(req, res, supabaseConfig()) : listPendingLearn(req, res, supabaseConfig());
  }
  if (req.method !== "POST") return send(res, 405, { error: "GET or POST only" });
  let body = req.body;
  if (typeof body === "string") {
    try { body = JSON.parse(body); } catch { return send(res, 400, { error: "Invalid JSON" }); }
  }
  if (body?.type === "sig_style") return handleSigStyle(body, res, supabaseConfig());
  if (body?.type === "kroll_enrich") return handleKrollEnrich(body, res, supabaseConfig());
  if (body?.type === "kroll_patient") return handleKrollPatient(body, res, supabaseConfig());
  if (body?.type === "kroll_filled") return handleKrollFilled(body, res, supabaseConfig());
  if (body?.type === "kroll_pending") return handleKrollPending(body, res, supabaseConfig());
  if (body?.type === "fax_result") return handleFaxResult(body, res, supabaseConfig());
  if (body?.type === "fax_pages") return handleFaxPages(body, res, supabaseConfig());
  const mailId = Number(body?.mail_id);
  if (!Number.isSafeInteger(mailId) || mailId <= 0) return send(res, 400, { error: "mail_id required" });
  const images = Array.isArray(body.page_images) ? body.page_images.filter(Boolean).slice(0, 8) : [];
  const image = images[0];
  if (!image) return send(res, 400, { error: "page_images[0] required" });
  const storeId = String(body.store_id || "default").slice(0, 64);

  // Never pay twice for the same fax: a fax the cloud already holds is not read again.
  {
    const cfg0 = supabaseConfig();
    if (cfg0) {
      const ex = await fetch(`${cfg0.url}/rest/v1/inbound_faxes?store_id=eq.${encodeURIComponent(storeId)}&mail_id=eq.${mailId}&select=mail_id,is_prescription,doc_type&limit=1`, { headers: sbHeaders(cfg0.key) }).catch(() => null);
      const row0 = ex?.ok ? (await ex.json())[0] : null;
      if (row0) return send(res, 200, { ok: true, stored: true, already: true, mail_id: mailId, doc_type: row0.doc_type, is_prescription: row0.is_prescription });
    }
  }
  const { result, error } = await readFax(images);
  if (error) {
    console.error(`[agent-fax] OCR failed for mail ${mailId}: ${String(error).slice(0, 300)}`);
    return send(res, 200, { ok: false, ocr_error: error });
  }   // 200 so the agent retries a few times, no spool

  const scripts = Array.isArray(result.scripts) ? result.scripts : [];
  const isRx = result.is_prescription === true && scripts.length > 0;
  const cfg = supabaseConfig();
  if (isRx && cfg) applyLearnedSig(scripts[0], await loadSigMappings(cfg, storeId));
  if (isRx) await Promise.all(scripts.slice(0, 4).map((sc) => attachDpdChecks(sc).catch((e) => console.error("[agent-fax] DPD check failed:", String(e).slice(0, 200)))));
  if (!cfg) return send(res, 202, { ok: true, stored: false, doc_type: result.doc_type || "other", is_prescription: isRx });
  const imageUrl = isRx ? await uploadPrivateImage(cfg, `${storeId}/fax-${mailId}.jpg`, image) : null;   // keep images only for prescriptions
  const more = isRx ? await Promise.all(images.slice(1).map((img, i) => uploadPrivateImage(cfg, `${storeId}/fax-${mailId}-p${i + 2}.jpg`, img))) : [];
  const row = {
    store_id: storeId,
    mail_id: mailId,
    received_label: body.received ? String(body.received).slice(0, 40) : null,
    from_label: body.from ? String(body.from).slice(0, 80) : null,
    doc_type: ["prescription", "refill_request", "transfer", "other"].includes(result.doc_type) ? result.doc_type : "other",
    is_prescription: isRx,
    // The Live page shows no patient names: drop summaries that mention a patient/person title.
    summary: result.summary && !/\b(patient|mr|mrs|ms|miss|dr)\b\.?/i.test(String(result.summary)) ? String(result.summary).slice(0, 160) : null,
    ocr: isRx ? { scripts, page_count: images.length, pages_read: images.length, page_image_urls: [imageUrl, ...more].filter(Boolean) } : null,
    page_image_url: imageUrl,
  };
  const resp = await fetch(`${cfg.url}/rest/v1/inbound_faxes?on_conflict=store_id,mail_id`, {
    method: "POST",
    headers: sbHeaders(cfg.key, { Prefer: "resolution=merge-duplicates,return=minimal" }),
    body: JSON.stringify(row),
  });
  if (!resp.ok) {
    console.error("[agent-fax] supabase", resp.status, (await resp.text()).slice(0, 300));
    return send(res, 502, { error: "Supabase write failed" });
  }
  return send(res, 200, { ok: true, stored: true, mail_id: mailId, doc_type: row.doc_type, is_prescription: isRx, summary: row.summary });
}
