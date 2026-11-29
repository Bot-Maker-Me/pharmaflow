import { normalizeSig } from "./sig.ts";

/** What the agent found in Kroll's history: a dose with no single product, filled as two strengths (375 mg = 300 + 75). */
export type SplitInfo = { dose: string; pairs: Array<{ n: number; parts: Array<{ strength: string; din: string; name: string }> }> };

export type SplitRow = {
  drug_name: string;
  din: string;
  strength: string;
  sig: string;
  refills: number;
  dose: string;
};

const DOSE_RE = /(\d+(?:\.\d+)?)\s*(mcg|mg)\b/gi;
const mgOf = (n: string, u: string): number => Number(n) / (u.toLowerCase() === "mcg" ? 1000 : 1);

/** The part of the fax sig that belongs to one mg dose, with that dose replaced by "1 CAP" / "1 TAB" (each part is one unit per dose). */
export function splitSigFor(raw: string, dose: string, drugName: string, strength: string, style?: Parameters<typeof normalizeSig>[1]): string {
  const unit = /capsule|\bcap\b/i.test(drugName) ? "CAP" : "TAB";
  const ms = [...raw.matchAll(DOSE_RE)];
  const k = ms.findIndex((m) => Math.abs(mgOf(m[1], m[2]) - parseFloat(dose)) < 0.001);
  if (k < 0) return "";
  const start = k === 0 ? 0 : ms[k].index ?? 0;
  const end = k + 1 < ms.length ? ms[k + 1].index ?? raw.length : raw.length;
  let seg = raw.slice(start, end).replace(/^\s*(?:and|plus|add|then|\+|,|;)\s+/i, "");
  seg = seg.replace(ms[k][0], `1 ${unit}`).replace(/\s+(?:and|plus|add|then)\s*$/i, "");
  const n = normalizeSig(seg, { drug: drugName, strength, ...(style ?? {}) });
  return n.sig || seg.trim();
}

/** One medication row per part of every split dose. `replace` is false when the sig has other mg doses that are not split (keep the original row). */
export function buildSplitRows(
  med: { drug_name: string; sig: string; refills: number },
  splits: SplitInfo[],
  opts: { style?: Parameters<typeof normalizeSig>[1] } = {},
): { rows: SplitRow[]; replace: boolean; flags: string[] } {
  const rows: SplitRow[] = [];
  const flags: string[] = [];
  for (const sp of splits) {
    const pr = sp.pairs[0];
    if (!pr || pr.parts.length !== 2 || pr.parts[0].din === pr.parts[1].din) continue;
    const label = pr.parts.map((p) => p.strength).join(" + ");
    for (const part of pr.parts) {
      rows.push({
        drug_name: med.drug_name, din: part.din, strength: part.strength, refills: med.refills, dose: sp.dose,
        sig: splitSigFor(med.sig, sp.dose, med.drug_name, part.strength, opts.style),
      });
    }
    flags.push(`${sp.dose} has no single ${med.drug_name} product. This pharmacy filled ${sp.dose} as ${label} ${pr.n} times in 24 months, so it was entered as two lines (DIN ${pr.parts.map((p) => p.din).join(" + ")}) - the pharmacist checks the dose, sig and quantity`);
  }
  const written = [...med.sig.matchAll(DOSE_RE)].map((m) => mgOf(m[1], m[2]));
  const splitDoses = splits.map((s) => parseFloat(s.dose));
  const replace = rows.length > 0 && written.every((w) => splitDoses.some((d) => Math.abs(d - w) < 0.001));
  if (rows.length && !replace) flags.push("The fax has other doses too: the original line was kept, check all lines");
  return { rows, replace, flags };
}
