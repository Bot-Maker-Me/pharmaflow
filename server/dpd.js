/**
 * Health Canada Drug Product Database (DPD) live lookup — finds candidate DINs for a drug name + strength.
 *
 * API: https://health-products.canada.ca/api/documentation/dpd-documentation-en.html
 *   drugproduct   ?brandname= | ?din= | ?id=<drug_code>   -> DIN, brand, company
 *   activeingredient ?ingredientname=                      -> drug_code, strength, strength_unit
 *   status        ?id=<drug_code>                          -> MARKETED / CANCELLED ... history
 *   form          ?id=<drug_code>                          -> dosage form
 *
 * Safety model: a DIN is NEVER guessed. `findDinCandidates` returns ranked, MARKETED products;
 * `pickUnique` only returns a DIN when exactly one marketed product matches name + strength (+ form).
 * Anything ambiguous is left for staff to choose.
 */

const DPD_BASE = "https://health-products.canada.ca/api/drug";
const TIMEOUT_MS = 7000;
const MAX_CODES = 24;
const BATCH = 12;

const NOISE = new Set([
  "mg", "mcg", "ug", "g", "ml", "iu", "unit", "units", "oral", "po", "capsule", "capsules", "cap", "caps",
  "tablet", "tablets", "tab", "tabs", "hcl", "hydrochloride", "sodium", "potassium", "calcium", "sulfate",
  "sulphate", "maleate", "tartrate", "besylate", "succinate", "er", "xr", "sr", "cr", "dr", "la", "and",
  "solution", "suspension", "cream", "ointment", "injection", "inh", "inhaler", "patch", "drops", "the", "of",
]);

const FORM_WORDS = [
  ["capsule", /\bcap(sule)?s?\b/i],
  ["tablet", /\btab(let)?s?\b/i],
  ["solution", /\bsolution\b|\bsyrup\b|\bliquid\b/i],
  ["suspension", /\bsuspension\b/i],
  ["cream", /\bcream\b/i],
  ["ointment", /\bointment\b/i],
  ["patch", /\bpatch\b/i],
  ["inhal", /\binhal|\bpuffer\b|\bmdi\b/i],
];

export function parseStrength(text) {
  const m = /(\d+(?:[.,]\d+)?)\s*(mg|mcg|µg|ug|g|iu|unit|units|ml|%)(?:\s*\/\s*(\d+(?:[.,]\d+)?)?\s*(ml|g|actuation|dose)?)?/i.exec(
    String(text || ""),
  );
  if (!m) return null;
  const unit = m[2].toLowerCase().replace("µg", "mcg").replace("ug", "mcg");
  return { value: Number(m[1].replace(",", ".")), unit };
}

function sameStrength(want, aiStrength, aiUnit) {
  if (!want) return true;
  const value = Number(String(aiStrength || "").replace(",", "."));
  const unit = String(aiUnit || "").toLowerCase().replace("µg", "mcg").replace("ug", "mcg");
  if (!Number.isFinite(value)) return false;
  return Math.abs(value - want.value) < 1e-9 && unit.startsWith(want.unit);
}

export function searchTerm(drugName) {
  const tokens = String(drugName || "")
    .toLowerCase()
    .replace(/\(.*?\)/g, " ")
    .replace(/\d+(?:[.,]\d+)?\s*(mg|mcg|ug|g|ml|iu|%)?/g, " ")
    .split(/[^a-z\-]+/)
    .filter((t) => t.length > 2 && !NOISE.has(t));
  return tokens[0] || "";
}

export function wantedForm(drugName) {
  for (const [name, re] of FORM_WORDS) if (re.test(String(drugName || ""))) return name;
  return "";
}

async function dpd(fetchImpl, endpoint, params) {
  const url = `${DPD_BASE}/${endpoint}/?${new URLSearchParams({ lang: "en", type: "json", ...params })}`;
  try {
    const resp = await fetchImpl(url, { signal: AbortSignal.timeout(TIMEOUT_MS) });
    if (!resp.ok) return [];
    const data = await resp.json();
    return Array.isArray(data) ? data : data && typeof data === "object" ? [data] : [];
  } catch {
    return [];
  }
}

async function inBatches(items, fn) {
  const out = [];
  for (let i = 0; i < items.length; i += BATCH) {
    out.push(...(await Promise.all(items.slice(i, i + BATCH).map(fn))));
  }
  return out;
}

function latestIsMarketed(statusRows) {
  if (!statusRows.length) return false;
  const sorted = [...statusRows].sort((a, b) =>
    String(b.history_date || b.original_market_date || "").localeCompare(String(a.history_date || a.original_market_date || "")),
  );
  return /MARKETED/i.test(String(sorted[0].status || "")) && !/CANCEL|DORMANT/i.test(String(sorted[0].status || ""));
}

/**
 * @param {{drug_name: string, strength?: string}} query
 * @param {typeof fetch} [fetchImpl]
 * @returns {Promise<{term: string, candidates: Array<{din: string, brand: string, company: string, strength: string, form: string}>}>}
 */
export async function findDinCandidates(query, fetchImpl = fetch) {
  const drugName = String(query?.drug_name || "").trim();
  const term = searchTerm(drugName);
  if (!term) return { term, candidates: [] };
  const want = parseStrength(query?.strength) || parseStrength(drugName);
  const form = wantedForm(drugName);

  // Brand-style names (Apo-Amoxi, Lipitor) match drugproduct directly; generic names match active ingredients.
  const [brandRows, ingredientRows] = await Promise.all([
    dpd(fetchImpl, "drugproduct", { brandname: term, status: "2" }),
    dpd(fetchImpl, "activeingredient", { ingredientname: term }),
  ]);

  const codes = new Map(); // drug_code -> strength text
  const ingNames = new Map(); // drug_code -> active ingredient name
  for (const ai of ingredientRows) {
    if (!sameStrength(want, ai.strength, ai.strength_unit)) continue;
    if (!codes.has(ai.drug_code)) codes.set(ai.drug_code, `${ai.strength} ${ai.strength_unit}`.trim());
    if (ai.ingredient_name && !ingNames.has(ai.drug_code)) ingNames.set(ai.drug_code, String(ai.ingredient_name).toLowerCase());
  }
  const fromIngredient = [...codes.keys()].slice(0, MAX_CODES);

  const products = new Map(); // drug_code -> {din, brand, company, strength}
  for (const p of brandRows) {
    if (p.drug_code && p.drug_identification_number) {
      products.set(p.drug_code, {
        din: String(p.drug_identification_number).padStart(8, "0"),
        brand: p.brand_name || "",
        company: p.company_name || "",
        strength: codes.get(p.drug_code) || "",
        marketed: true,
        ingredient: ingNames.get(p.drug_code) || "",
      });
    }
  }

  await inBatches(fromIngredient, async (code) => {
    if (products.has(code)) return;
    const [prod, status] = await Promise.all([
      dpd(fetchImpl, "drugproduct", { id: String(code) }),
      dpd(fetchImpl, "status", { id: String(code) }),
    ]);
    const p = prod[0];
    if (!p?.drug_identification_number || !latestIsMarketed(status)) return;
    products.set(code, {
      din: String(p.drug_identification_number).padStart(8, "0"),
      brand: p.brand_name || "",
      company: p.company_name || "",
      strength: codes.get(code) || "",
      marketed: true,
      ingredient: ingNames.get(code) || "",
    });
  });

  // Brand hits skip the strength filter above: resolve their strength and drop mismatches.
  const need = [...products.entries()].filter(([, v]) => !v.strength);
  await inBatches(need, async ([code, v]) => {
    const ai = await dpd(fetchImpl, "activeingredient", { id: String(code) });
    if (ai.length === 1) v.strength = `${ai[0].strength} ${ai[0].strength_unit}`.trim();
    if (!v.ingredient && ai.length === 1 && ai[0].ingredient_name) v.ingredient = String(ai[0].ingredient_name).toLowerCase();
    v.ok = ai.length ? ai.length > 1 || sameStrength(want, ai[0].strength, ai[0].strength_unit) : true;
  });

  let list = [...products.entries()].filter(([, v]) => v.ok !== false);

  // Dosage form (capsule vs tablet ...) when the fax says one.
  await inBatches(list, async ([code, v]) => {
    const f = await dpd(fetchImpl, "form", { id: String(code) });
    v.form = f.map((x) => x.pharmaceutical_form_name).filter(Boolean).join(", ");
  });
  if (form) {
    const filtered = list.filter(([, v]) => !v.form || v.form.toLowerCase().includes(form));
    if (filtered.length) list = filtered;
  }

  const seen = new Set();
  const candidates = list
    .map(([, v]) => ({ din: v.din, brand: v.brand, company: v.company, strength: v.strength, form: v.form || "", ingredient: v.ingredient || "" }))
    .filter((c) => (seen.has(c.din) ? false : seen.add(c.din)))
    .sort((a, b) => a.brand.localeCompare(b.brand))
    .slice(0, 12);
  return { term, candidates };
}

/** The only case where a DIN may be filled automatically: exactly one marketed match. */
export function pickUnique(candidates) {
  return Array.isArray(candidates) && candidates.length === 1 ? candidates[0] : null;
}

/**
 * Look one DIN up in Health Canada's DPD: the official product (brand, ingredients with strengths, dosage form, market status).
 * @returns {Promise<{found: boolean, din: string, brand?: string, company?: string, ingredients?: Array<{name: string, strength: string, unit: string}>, form?: string, marketed?: boolean}>}
 */
export async function dinInfo(rawDin, fetchImpl = fetch) {
  const din = String(rawDin || "").replace(/\D/g, "").padStart(8, "0").slice(-8);
  const prod = await dpd(fetchImpl, "drugproduct", { din });
  const p = prod.find((x) => String(x.drug_identification_number || "").padStart(8, "0") === din) || prod[0];
  if (!p?.drug_code) return { found: false, din };
  const code = String(p.drug_code);
  const [ai, form, status] = await Promise.all([
    dpd(fetchImpl, "activeingredient", { id: code }),
    dpd(fetchImpl, "form", { id: code }),
    dpd(fetchImpl, "status", { id: code }),
  ]);
  return {
    found: true,
    din,
    brand: p.brand_name || "",
    company: p.company_name || "",
    ingredients: ai.map((x) => ({ name: String(x.ingredient_name || "").toLowerCase(), strength: String(x.strength || ""), unit: String(x.strength_unit || "") })),
    form: form.map((x) => x.pharmaceutical_form_name).filter(Boolean).join(", "),
    marketed: status.length ? latestIsMarketed(status) : true,
  };
}

function wordsOf(text) {
  return String(text || "")
    .toLowerCase()
    .replace(/\(.*?\)/g, " ")
    .replace(/\d+(?:[.,]\d+)?\s*(mg|mcg|ug|g|ml|iu|%)?/g, " ")
    .split(/[^a-z]+/)
    .filter((w) => w.length >= 4 && !NOISE.has(w));
}

/**
 * Does the drug on the fax agree with the official DPD product for its DIN? Pure function (no network).
 * @param {{drug_name?: string, strength?: string}} med
 * @param {Awaited<ReturnType<typeof dinInfo>>} info
 * @returns {{status: "match" | "mismatch" | "not_found", notes: string[]}}
 */
export function compareToDpd(med, info) {
  if (!info?.found) {
    return { status: "not_found", notes: [`DIN ${info?.din || ""} is not in Health Canada's drug database - check the digits on the fax`] };
  }
  const notes = [];
  const official = `${info.brand} ${(info.ingredients || []).map((i) => i.name).join(" ")}`.toLowerCase();
  const words = wordsOf(med?.drug_name);
  if (words.length && !words.some((w) => official.includes(w))) {
    notes.push(`the fax says "${med?.drug_name}" but this DIN is ${info.brand}${info.ingredients?.length ? ` (${info.ingredients.map((i) => i.name).join(" + ")})` : ""}`);
  }
  const want = parseStrength(med?.strength) || parseStrength(med?.drug_name);
  if (want && info.ingredients?.length && !info.ingredients.some((i) => sameStrength(want, i.strength, i.unit))) {
    notes.push(`the fax says ${want.value} ${want.unit} but this DIN is ${info.ingredients.map((i) => `${i.strength} ${i.unit}`.trim()).join(" + ")}`);
  }
  const form = wantedForm(`${med?.drug_name || ""} ${med?.strength || ""}`);
  if (form && info.form && !info.form.toLowerCase().includes(form)) {
    notes.push(`the fax says ${form} but this DIN is ${info.form}`);
  }
  if (info.marketed === false) notes.push("Health Canada lists this product as no longer marketed");
  return { status: notes.length ? "mismatch" : "match", notes };
}

/** The search word for a drug's generic name: first ingredient, first real word ("rosuvastatin calcium" -> "rosuvastatin"). */
export function genericWord(ingredientNames) {
  const first = (Array.isArray(ingredientNames) ? ingredientNames : [ingredientNames]).map((x) => String(x || "").toLowerCase()).find(Boolean) || "";
  return first.split(/[^a-z]+/).find((w) => w.length >= 4 && !NOISE.has(w)) || "";
}

/**
 * A brand name with no DIN on the fax (often an old brand such as "Lasix"): Health Canada's products under that brand name,
 * whether any is still marketed, and the generic ingredient. null when DPD has no product with that brand name.
 * @returns {Promise<{generic: string, marketed: boolean, brand: string} | null>}
 */
export async function brandGeneric(drugName, fetchImpl = fetch) {
  const term = searchTerm(drugName);
  if (!term) return null;
  const rows = await dpd(fetchImpl, "drugproduct", { brandname: term });
  const hits = rows.filter((p) => p.drug_code && String(p.brand_name || "").toLowerCase().split(/[^a-z]+/).includes(term)).slice(0, 6);
  if (!hits.length) return null;
  const statuses = await Promise.all(hits.map((p) => dpd(fetchImpl, "status", { id: String(p.drug_code) })));
  const marketed = statuses.some((st) => latestIsMarketed(st));
  const ai = await dpd(fetchImpl, "activeingredient", { id: String(hits[0].drug_code) });
  const brand = String(hits[0].brand_name || term);
  if (ai.length !== 1) return { generic: "", marketed, brand };          // combination products keep their name
  return { generic: genericWord([ai[0].ingredient_name]), marketed, brand };
}

/**
 * Show and search a discontinued brand by its generic: "LASIX 20 MG TABLET" -> "Furosemide 20 MG TABLET". The fax's own
 * name and DIN are kept (brand_on_fax / din_on_fax) for the review flags; the DIN is cleared so Kroll picks a current
 * product (the patient's own first). Pure function, changes `med` in place.
 */
export function renameToGeneric(med, generic, brand) {
  if (!med || !generic || med.brand_on_fax) return med;
  const g = generic.charAt(0).toUpperCase() + generic.slice(1).toLowerCase();
  const name = String(med.drug_name || "");
  const words = String(brand || "").toLowerCase().split(/[^a-z]+/).filter((w) => w.length >= 3 && !NOISE.has(w));
  const gen = generic.toLowerCase();
  let renamed = name;
  if (new RegExp(`\\b${gen}\\b`, "i").test(name)) {
    // The generic is already in the name ("Ratio-Tamsulosin SR"): only drop the maker / brand words around it.
    for (const w of words.filter((x) => x !== gen)) renamed = renamed.replace(new RegExp(`\\b${w}\\b[-\\s]*`, "i"), "");
    renamed = renamed.replace(/^[-\s]+/, "");
    renamed = renamed.charAt(0).toUpperCase() + renamed.slice(1);
  } else {
    let hit = false;
    for (const w of words) {
      const re = new RegExp(`\\b${w}\\b`, "i");
      if (re.test(renamed)) {
        renamed = renamed.replace(re, hit ? "" : g);
        hit = true;
      }
    }
    if (!hit) renamed = g;
  }
  med.brand_on_fax = name;
  med.drug_name = renamed.replace(/\s{2,}/g, " ").trim();
  med.generic_name = generic.toLowerCase();
  const din = String(med.din || "").replace(/\D/g, "");
  if (din) {
    med.din_on_fax = din;
    med.din = "";
  }
  return med;
}
