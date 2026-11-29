/**
 * Sig translation.
 *
 * Vision AI returns plain-English directions ("Take 1 capsule by mouth three
 * times daily for 10 days"); legacy Pharmacy Management Systems expect the
 * compact Latin form ("1 CAP PO TID X 10D"). The helpers below are applied in
 * order and produce the `sig_text` value in the helper payload contract.
 */

export interface NormalizedSig {
  /** The sig as it should be typed into the PMS, e.g. "1 TAB PO BID X 10D". */
  sig: string;
  /** Text the prescriber wrote for the pharmacist ("Instructions for Pharmacy: ...") - not part of the sig. */
  note: string;
  /** Parts left out on purpose (prescription duration such as "for 1 year"), shown to staff. */
  dropped: string[];
  /** Things worth a second look (daily assumed from a clock time, words that could not be converted). */
  warnings: string[];
  /** False when some words could not be understood: staff must read the sig. */
  confident: boolean;
  /** Meaning of the sig (dose, unit, route, frequency ...) independent of wording: equal keys = same instruction. */
  key: string;
  /** Where the wording comes from: the pharmacy's own earlier sig, the pharmacy's learned style, or the standard short form. */
  source: "history" | "style" | "standard";
}

/** How this pharmacy writes sigs, learned by the agent from the prescriptions it already finished in Kroll. */
export interface SigStyle {
  forms: Record<string, string>;
  take: boolean;
  upper: boolean;
  samples: number;
  /** Kroll shorthand: "T3T" = take 3 tablets, "T1C" = take 1 capsule. */
  code?: boolean;
  /** The pharmacy writes the route in code sigs: "T3T PO QD". */
  code_po?: boolean;
  /** The exact sigs the pharmacy has used most across its whole history (most used first). */
  common?: Array<{ s: string; n: number }>;
  /** How a short duration is written: "fd" = F7D, "f_days" = F 7 DAYS, "x" = X 7D. */
  dur?: "fd" | "f_days" | "x";
  /** How clock times are written: "dot_sp" = "AT 8 P.M.", "sp" = "AT 8 PM", "plain" = "AT 8PM". */
  time?: "dot_sp" | "sp" | "plain";
}

const STYLE_KEY = "pharmflow.sig-style.v1";
const FINAL_KEY = "pharmflow.sig-final.v1";
let style: SigStyle | null = null;
const finals = new Set<string>();
try {
  const raw = localStorage.getItem(STYLE_KEY);
  if (raw) style = JSON.parse(raw) as SigStyle;
  const f = localStorage.getItem(FINAL_KEY);
  if (f) (JSON.parse(f) as string[]).forEach((x) => finals.add(x));
} catch { /* storage unavailable */ }

export function setSigStyle(next: SigStyle | null | undefined): void {
  if (!next || typeof next !== "object" || !next.forms) return;
  style = next;
  try { localStorage.setItem(STYLE_KEY, JSON.stringify(next)); } catch { /* ignore */ }
}
export function getSigStyle(): SigStyle | null { return style; }

/** Remember a sig that is already in its final wording, so previews do not reword it again. */
export function registerFinalSig(sig: string): void {
  const k = String(sig ?? "").trim().toUpperCase().replace(/\s+/g, " ");
  if (!k || finals.has(k)) return;
  finals.add(k);
  try { localStorage.setItem(FINAL_KEY, JSON.stringify([...finals].slice(-2000))); } catch { /* ignore */ }
}

const WORD_NUM: Record<string, string> = { one: "1", two: "2", three: "3", four: "4", five: "5", six: "6", seven: "7", eight: "8", nine: "9", ten: "10", half: "1/2" };
const FILLER = new Set(["take", "tk", "takes", "use", "give", "administer", "swallow", "please", "the", "a", "an", "of", "each", "time", "every", "and", "then", "to", "in", "into", "on", "at", "by", "with", "for", "is", "per", "as", "directed", "orally", "oral", "mouth", "daily", "day", "times", "x"]);

/**
 * Turn what the prescriber wrote ("Take 3 TABLETS at 8 P.M. for 1 year", "1 tab po qd", "one cap 2 times a day") into the
 * short pharmacy form the PMS expects ("3 TAB PO OD AT 8PM", "1 TAB PO OD", "1 CAP PO BID"). Only wording is changed:
 * numbers and frequencies are carried over as written. Anything that can't be understood is kept at the end and marks
 * the result as not confident.
 */
const keyCache = new Map<string, { key: string; confident: boolean }>();
function keyOf(k: string, drug?: string): { key: string; confident: boolean } {
  const ck = `${drug ?? ""}|${k}`;
  let v = keyCache.get(ck);
  if (!v) {
    const kn = normalizeSig(k, { drug, style: null, known: [] });
    v = { key: kn.key, confident: kn.confident };
    if (keyCache.size > 5000) keyCache.clear();
    keyCache.set(ck, v);
  }
  return v;
}

export function normalizeSig(raw: string, opts: { drug?: string; strength?: string; style?: SigStyle | null; known?: string[] } = {}): NormalizedSig {
  const hint = opts;
  const out: NormalizedSig = { sig: "", note: "", dropped: [], warnings: [], confident: true, key: "", source: "standard" };
  let t = ` ${String(raw ?? "")} `;
  if (!t.trim()) return { ...out, confident: false };

  // 1. the prescriber's note to the pharmacist is not part of the sig
  const noteM = t.match(/\b(?:instructions?\s+for\s+(?:the\s+)?pharmac(?:y|ist)|note\s+to\s+pharmac(?:y|ist))\s*[:\-]?\s*(.*)$/i);
  if (noteM) {
    out.note = noteM[1].replace(/^[\s(]+|[\s)]+$/g, "").toUpperCase();
    t = t.slice(0, noteM.index) + " ";
  }
  // 2. LU / ODB codes are kept exactly as they are
  let lu = "";
  t = t.replace(/[(\[]?\s*\bLU\s*[:=]?\s*(?:CODE\s*[:=]?\s*)?\d+\s*[)\]]?/i, (m) => { lu = m.replace(/[()\[\]]/g, "").trim().toUpperCase(); return " "; });

  const verbatim = [t.replace(/\s+/g, " ").trim().toUpperCase(), lu].filter(Boolean).join(" ");   // the wording as written (for sigs we cannot convert)
  t = t.toLowerCase()
    .replace(/\b((?:[a-z]\.){2,4})/g, (m) => m.replace(/\./g, ""))        // p.o. b.i.d. p.m.
    .replace(/[,;]+/g, " ")
    .replace(/\bss\s+of\s+a\s+(tab|tablet|cap|capsule)s?\b/g, "1/2 $1")                      // "SS OF A TAB" = 1/2 tablet
    .replace(/^\s*t\s+(?=\d)/, " ")                                           // "T 1 TAB" (old Kroll shorthand)
    .replace(/\b(one|two|three|four|five|six|seven|eight|nine|ten)\b/g, (m) => WORD_NUM[m])
    .replace(/\b(\d+)\s*(?:and|&)\s*(?:a\s+)?half\b/g, "$1.5").replace(/\bhalf\b/g, "1/2");

  const take = (re: RegExp): RegExpMatchArray | null => {
    const m = t.match(re);
    if (m) t = t.replace(re, " ");
    return m;
  };

  // 3. duration: days / weeks stay (X 10D), months / years are the length of the prescription, not the sig
  let dur = "";
  let durN = "", durU = "";
  const dm = take(/\b(?:for|x|f)\s*(\d+)\s*(day|days|d|week|weeks|wk|wks|w|month|months|mo|year|years|yr|yrs)\b/);
  if (dm) {
    const u = dm[2][0];
    if (u === "d" || u === "w") { durN = dm[1]; durU = u.toUpperCase(); dur = `${durN}${durU}`; }
    else out.dropped.push(`for ${dm[1]} ${dm[2]}`);
  }

  // 4. frequency
  let freq = "";
  let timesPhrase = false;                                                   // "1 time daily" / "2 times a day": the number is the frequency, not the dose
  let m: RegExpMatchArray | null;
  if ((m = take(/\bevery\s*(\d+)\s*(?:-|to)\s*(\d+)\s*(?:hours?|hrs?|h)\b|\bq\s*(\d+)\s*-\s*(\d+)\s*h\b/))) freq = `Q${m[1] ?? m[3]}-${m[2] ?? m[4]}H`;
  else if ((m = take(/\bevery\s*(\d+)\s*(?:hours?|hrs?|h)\b|\bq\s*(\d+)\s*h\b/))) freq = `Q${m[1] ?? m[2]}H`;
  else if ((m = take(/\bevery\s*(\d+)\s*days?\b/))) freq = `Q${m[1]}D`;
  else if (take(/\bevery other day\b|\bqod\b/)) freq = "EVERY OTHER DAY";
  else if (take(/\b(?:once\s+(?:a|per)?\s*week(?:ly)?|weekly|every week|once weekly)\b/)) freq = "ONCE WEEKLY";
  else if ((m = take(/\b(\d)\s*(?:times?|x)\s*(?:a|per|each)?\s*day\b|\b(\d)\s*(?:times?|x)\s*daily\b/))) {
    const n = Number(m[1] ?? m[2]);
    timesPhrase = true;
    freq = n === 1 ? "OD" : n === 2 ? "BID" : n === 3 ? "TID" : n === 4 ? "QID" : `${n} TIMES DAILY`;
  } else if (take(/\b(?:four times (?:a day|daily)|qid|q\.?i\.?d)\b/)) freq = "QID";
  else if (take(/\b(?:three times (?:a day|daily)|thrice daily|tid)\b/)) freq = "TID";
  else if (take(/\b(?:twice (?:a|per)?\s*day|twice daily|bid)\b/)) freq = "BID";
  else if (take(/\b(?:once (?:a|per)?\s*day|once daily|once dy|every day|everyday|daily|dly|dy|qd|od)\b/)) freq = "OD";
  else if (take(/\b(?:[tu]\s+)?ud\b/)) freq = "UD";                       // UD = as directed

  if (!freq && take(/\bas directed\b/)) freq = "UD";

  // 5. time of day
  let when = "";
  if (take(/\b(?:at\s+bed\s*time|bed\s*time|qhs|hs|at night|nightly|every night)\b/)) when = "QHS";
  else if (take(/\b(?:every morning|in the morning|each morning|qam|in am)\b/)) when = "QAM";
  else if (take(/\b(?:every evening|in the evening|each evening|qpm|in pm)\b/)) when = "QPM";
  else if ((m = take(/\bat\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b/))) {
    when = `AT ${m[1]}${m[2] ? ":" + m[2] : ""}${m[3].toUpperCase()}`;
    if (!freq) { freq = "OD"; out.warnings.push(`Once daily assumed from "${m[0].trim()}" - the fax gives no frequency`); }
  }
  if (when === "QHS" || when === "QAM" || when === "QPM") { if (freq === "OD") freq = ""; }

  // 6. as needed, meals
  let prn = false;
  if (take(/\b(?:as needed|when needed|if needed|if required|as required|prn)\b/)) prn = true;
  let meal = "";
  if (take(/\b(?:with (?:food|meals?)|c\s*meals)\b/)) meal = "WITH FOOD";
  else if (take(/\b(?:after meals?|pc)\b/)) meal = "PC";
  else if (take(/\b(?:before meals?|ac)\b/)) meal = "AC";
  else if (take(/\bon an empty stomach\b/)) meal = "ON EMPTY STOMACH";

  // 7. route / site
  let route = "";
  if (take(/\b(?:sublingually|sublingual|under the tongue|sl)\b/)) route = "SL";
  else if (take(/\b(?:subcutaneously|subcutaneous|under the skin|sc|subcut)\b/)) route = "SC";
  else if (take(/\b(?:by mouth|orally|oral|po|per os)\b/)) route = "PO";
  let site = "";
  if (take(/\b(?:into |in |to )?(?:each|both|ea) nostrils?\b/)) site = "EACH NOSTRIL";
  else if (take(/\b(?:into |in |to )?(?:each|both|ea|ou) eyes?\b|\bou\b/)) site = "BOTH EYES";
  else if (take(/\b(?:into |in |to )?(?:the )?(?:affected|painful) (?:area|eye|ear)s?\b|\baa\b/)) site = "TO AFFECTED AREA";
  else if (take(/\btopically\b/)) site = "TOPICALLY";
  let verb = "";
  if (take(/\binject\b/)) verb = "INJECT";
  else if (take(/\b(?:apply|app)\b/)) verb = "APPLY";
  else if (take(/\b(?:inhale|inh)\b/)) verb = "INHALE";
  else if (take(/\b(?:instill|ins)\b/)) verb = "INSTILL";

  // 8. dose + unit
  let dose = "";
  let unit = "";
  const unitRe = /\b(tablets?|tabs?|capsules?|caps?|puffs?|pfs|sprays?|drops?|gtt|patch(?:es)?|units?|ml|mls|mg|mcg|g|suppositor(?:y|ies)|supp|sachets?|applications?|lozenges?|inhalations?)\b/;
  const dRe = new RegExp(`(\\d+(?:\\.\\d+)?(?:\\s*-\\s*\\d+(?:\\.\\d+)?)?|\\d+\\s*/\\s*\\d+)\\s*${unitRe.source}`);
  if (/\btake\b/.test(t)) t = t.replace(/(?<![\w.\/])(\d+(?:\.\d+)?)([tc])\b/, (_m, n, u) => ` ${n} ${u === "t" ? "tab" : "cap"} `);   // "TAKE 1T" = take 1 tablet
  const kc = take(/\bt\s?(\d+(?:\.\d+)?(?:\s*\/\s*\d+)?|ss)\s?([tc])\b/);   // Kroll shorthand: T3T = 3 tablets, T1C = 1 capsule
  const dd = kc ? null : take(dRe);
  if (kc) {
    dose = kc[1] === "ss" ? "1/2" : kc[1].replace(/\s+/g, "");
    unit = kc[2] === "t" ? "TAB" : "CAP";
  } else if (dd) {
    dose = dd[1].replace(/\s+/g, "");
    const u = dd[2];
    unit = /^tab/.test(u) ? "TAB" : /^cap/.test(u) ? "CAP" : /^puff|^pfs|^inhal/.test(u) ? "PUFF" : /^spray/.test(u) ? "SPRAY" : /^drop|^gtt/.test(u) ? "GTT"
      : /^patch/.test(u) ? "PATCH" : /^unit/.test(u) ? "UNITS" : /^supp/.test(u) ? "SUPP" : /^sach/.test(u) ? "SACH" : /^appl/.test(u) ? "APPLICATION"
      : /^loz/.test(u) ? "LOZENGE" : u === "mls" ? "ML" : u.toUpperCase();
    if ((unit === "PUFF" || unit === "SPRAY" || unit === "GTT" || unit === "SUPP" || unit === "PATCH" || unit === "LOZENGE") && Number(dose) > 1 && !/[-/]/.test(dose)) unit = unit === "SUPP" ? "SUPP" : unit === "GTT" ? "GTT" : unit === "PUFF" ? "PUFFS" : unit === "SPRAY" ? "SPRAYS" : unit;
  } else if ((m = take(/(?<![\w.])(\d+(?:\.\d+)?(?:\s*-\s*\d+(?:\.\d+)?)?|\d+\s*\/\s*\d+)\b(?!\s*(?:mg|mcg|ml|%))/))) {
    dose = m[1].replace(/\s+/g, "");
    const d = (hint.drug ?? "").toLowerCase();
    unit = /capsule|\bcap\b/.test(d) ? "CAP" : /tablet|\btab\b/.test(d) ? "TAB" : "";
    if (!unit) out.warnings.push("No unit (tablet / capsule ...) in the sig");
  }
  // The fax often gives the product strength instead of the tablet count ("60 mg 1 time daily", "125 mcg 1 time daily").
  // For a tablet / capsule that is 1 unit (strength / tablet strength units), never "60 MG".
  {
    const d = (hint.drug ?? "").toLowerCase();
    const solid = /capsule|\bcap\b/.test(d) ? "CAP" : /tablet|\btab\b/.test(d) ? "TAB" : "";
    if (solid) {
      const sm = String(hint.strength ?? "").toLowerCase().match(/(\d+(?:\.\d+)?)\s*(mg|mcg|µg|ug|g)\b/);
      const sameUnit = (a: string, b: string): boolean => a.replace(/^(µg|ug)$/, "mcg") === b.replace(/^(µg|ug)$/, "mcg");
      if (dose && /^(MG|MCG|G)$/.test(unit) && sm && sameUnit(unit.toLowerCase(), sm[2]) && /^\d+(\.\d+)?$/.test(dose)) {
        const ratio = Number(dose) / Number(sm[1]);
        if (ratio === 1) { dose = "1"; unit = solid; }
        else if (ratio === 0.5) { dose = "1/2"; unit = solid; out.warnings.push(`${hint.strength ? "Dose written as " + dd?.[0]?.trim() : "Dose"} = half a ${solid === "TAB" ? "tablet" : "capsule"} of ${hint.strength} - check`); }
        else if (Number.isInteger(ratio) && ratio >= 2 && ratio <= 6) { dose = String(ratio); unit = solid; out.warnings.push(`Dose written as ${dd?.[0]?.trim()} = ${ratio} x ${hint.strength} - check the number of ${solid === "TAB" ? "tablets" : "capsules"}`); }
      } else if (!dose && timesPhrase) {
        dose = "1"; unit = solid;
        out.warnings.push(`1 ${solid === "TAB" ? "tablet" : "capsule"} assumed - the fax only says how often, not how many - check`);
      }
    }
  }
  if (freq === "UD" && !dose) route = "";                                   // "TAKE PO UD" means the same as "T UD"
  // oral solids are taken by mouth: the PMS sig always says so
  if (!route && (unit === "TAB" || unit === "CAP")) route = "PO";

  // 9. whatever is left must be filler; anything else is kept and flagged
  const rest = t.replace(/[().:]/g, " ").split(/\s+/).filter(Boolean).filter((w) => !FILLER.has(w) && !/^\d+$/.test(w));
  if (rest.length) { out.confident = false; out.warnings.push(`Could not convert: ${rest.join(" ").toUpperCase()}`); }
  if (!dose && !verb && !rest.length && !freq) out.confident = false;
  if (!dose) out.warnings.push("No dose found in the sig");
  if (!freq && !when && !prn) { out.warnings.push("No frequency found in the sig"); out.confident = false; }
  out.key = [dose, unit, route, site, freq, when, prn ? "PRN" : "", meal, dur, rest.join(" ").toUpperCase()].join("|");

  // 10. wording: the pharmacy's own earlier sig with the same meaning, else the pharmacy's usual spelling
  const st = opts.style === undefined ? style : opts.style;
  const own = [...(opts.known ?? []), ...(st?.common ?? []).map((c) => c.s)];     // this drug's own sigs first, then the pharmacy's most used sigs overall
  for (const k of own) {
    if (!k) continue;
    const kn = keyOf(k, opts.drug);
    if (kn.confident && kn.key === out.key && rest.length === 0) {
      const text = k.replace(/[(\[]?\s*\bLU\s*[:=]?\s*(?:CODE\s*[:=]?\s*)?\d+\s*[)\]]?/i, "").replace(/\s+/g, " ").trim().toUpperCase();
      out.sig = [text, lu].filter(Boolean).join(" ");
      out.source = "history";
      registerFinalSig(out.sig);
      return out;
    }
  }
  const F = st?.forms ?? {};
  const plural = Number(dose.split("-").pop()) > 1 || /[-/]/.test(dose);
  const spell = (code: string, fallback: string): string => F[code] ?? fallback;
  const unitText = (code: string): string => {
    const v = F[code];
    if (!v) return code;
    return v.endsWith("S") ? (plural ? v : v.slice(0, -1)) : v;
  };
  const freqText = /^(OD|BID|TID|QID)$/.test(freq) ? spell(freq, freq) : freq;
  const whenText = /^(QHS|QAM|QPM)$/.test(when) ? spell(when, when) : when;
  const oral = (unit === "TAB" || unit === "CAP") && route === "PO";
  const durText = !dur ? "" : st?.dur === "fd" ? `F${durN}${durU}` : st?.dur === "f_days" ? `F ${durN} ${durU === "D" ? (durN === "1" ? "DAY" : "DAYS") : (durN === "1" ? "WEEK" : "WEEKS")}` : `X ${durN}${durU}`;
  let whenOut = whenText;
  const tm = whenText.match(/^AT (\d{1,2}(?::\d{2})?)(AM|PM)$/);
  if (tm && st?.time === "dot_sp") whenOut = `AT ${tm[1]} ${tm[2][0]}.M.`;
  else if (tm && st?.time === "sp") whenOut = `AT ${tm[1]} ${tm[2]}`;
  if (st?.code && oral && !verb && /^(\d+(\.\d+)?|1\/2)$/.test(dose)) {          // the pharmacy writes "T3T" for "take 3 tablets"
    const codeParts = [dose === "1/2" ? `TSS${unit === "TAB" ? "T" : "C"}` : `T${dose}${unit === "TAB" ? "T" : "C"}`, st.code_po && !/^AT /.test(when) ? spell("PO", "PO") : "", site, freq === "OD" && /^AT /.test(when) ? "" : freqText, whenOut, prn ? spell("PRN", "PRN") : "",
      meal === "WITH FOOD" ? spell("WITH FOOD", meal) : meal, durText, ...rest.map((w) => w.toUpperCase()), lu].filter(Boolean);
    out.sig = codeParts.join(" ").replace(/\s{2,}/g, " ").trim();
    if (!out.confident && rest.length >= 3) out.sig = verbatim;
    out.source = "style";
    registerFinalSig(out.sig);
    return out;
  }
  const parts = [
    verb ? spell(verb, verb) : (st?.take && oral ? "TAKE" : ""), dose, unit === "TAB" || unit === "CAP" ? unitText(unit) : /^PUFFS?$/.test(unit) ? spell("PUFF", unit) : unit,
    route === "PO" ? spell("PO", "PO") : route, site ? spell(site, site) : "", freqText, whenOut, prn ? spell("PRN", "PRN") : "",
    meal === "WITH FOOD" ? spell("WITH FOOD", meal) : meal, durText, ...rest.map((w) => w.toUpperCase()), lu,
  ].filter(Boolean);
  out.sig = parts.join(" ").replace(/\s{2,}/g, " ").trim();
  if (!out.confident && (!dose || rest.length >= 3 || (!unit && rest.length >= 1))) out.sig = verbatim;      // too little understood: keep the wording as written, staff check it
  out.source = st && Object.keys(F).length ? "style" : "standard";
  registerFinalSig(out.sig);
  return out;
}

/** Plain-English or shorthand directions as the compact PMS sig string. */
export function toPmsSig(sig: string, hint: { drug?: string } = {}): string {
  const k = String(sig ?? "").trim().toUpperCase().replace(/\s+/g, " ");
  if (finals.has(k)) return k;                       // already in its final wording (made at Intake): do not reword it again
  return normalizeSig(sig, hint).sig;
}

/** Latin sig abbreviations this module understands (documented in the UI). */
export const SIG_GLOSSARY: Array<{ code: string; meaning: string }> = [
  { code: "PO", meaning: "by mouth" },
  { code: "OD", meaning: "once daily" },
  { code: "BID", meaning: "twice daily" },
  { code: "TID", meaning: "three times daily" },
  { code: "QID", meaning: "four times daily" },
  { code: "QHS", meaning: "at bedtime" },
  { code: "QAM / QPM", meaning: "every morning / every evening" },
  { code: "SL / SC", meaning: "under the tongue / under the skin" },
  { code: "PC / AC", meaning: "after / before meals" },
  { code: "Q8H", meaning: "every 8 hours" },
  { code: "PRN", meaning: "as needed" },
  { code: "X 10D", meaning: "for 10 days" },
  { code: "TOP", meaning: "topically" },
  { code: "INH", meaning: "inhaled" },
];


/** The strength field must be the strength of one tablet / capsule ("60 mg"); dosing text in it ("375 mg at bedtime plus ...") is not a strength. */
export function cleanStrength(raw: string | undefined | null): string {
  const t = String(raw ?? "").trim();
  if (/\b(at|plus|every|daily|bedtime|morning|afternoon|evening|night|twice|once|per|day|days|add)\b/i.test(t) || t.length > 30) return "";
  return t;
}

/** Days written as "for 100 days" / "dispense for 100 days" / "1 year" in text (old faxes read before days_supply existed). */
export function daysIn(text: string | undefined | null): number {
  const m = String(text ?? "").toLowerCase().match(/(?:dispense|supply|for|x)\s*(\d+)\s*(day|week|month|year)s?\b/);
  if (!m) return 0;
  return Number(m[1]) * ({ day: 1, week: 7, month: 30, year: 365 } as Record<string, number>)[m[2]];
}

/** Quantity a simple sig adds up to over `days` days (1 TAB PO BID x 100 days = 200). null when the sig is not a plain dose x frequency. */
export function suggestQuantity(sig: string, days: number, opts: { drug?: string; strength?: string } = {}): { qty: number; perDay: number } | null {
  if (!sig || !(days > 0)) return null;
  const n = normalizeSig(sig, { drug: opts.drug, strength: opts.strength, style: null, known: [] });
  const [dose, unit, , , freq, when, prn, , , rest] = n.key.split("|");
  if (!n.confident || prn || rest || when || !/^(TAB|CAP)$/.test(unit || "")) return null;
  const doseN = dose === "1/2" ? 0.5 : /^\d+(\.\d+)?$/.test(dose) ? Number(dose) : NaN;
  const times = ({ OD: 1, BID: 2, TID: 3, QID: 4 } as Record<string, number>)[freq];
  if (!Number.isFinite(doseN) || !times) return null;
  return { qty: Math.ceil(doseN * times * days), perDay: doseN * times };
}
