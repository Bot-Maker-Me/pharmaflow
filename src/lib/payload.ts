import type { PmsId, Script } from "@/lib/types";
import { getPmsProfile } from "./pms";
import { toPmsSig } from "./sig";
import { effectiveDinStatus } from "@/services/dpd";

/**
 * Keystroke payload contract sent to the local helper on
 * `POST http://localhost:48120/autofill`.
 *
 * One payload is produced per medication, because a legacy PMS treats each drug
 * on a prescription as its own entry.
 */
export type KrollStep = "patient" | "doctor" | "history" | "drug" | "sig" | "qty";

export interface HelperPayload {
  target_system: string;
  step?: KrollStep;
  data: {
    patient_lookup: string;
    prescriber_license: string;
    din_code: string;
    drug_name: string;
    quantity: string;
    sig_text: string;
    /** History step only: Kroll's names for this product (the chosen DIN first) and one unit's strength, to find its row. */
    history_names?: string[];
    strength?: string;
    drug_search?: string;
    /** Sent by "Do it": the helper never types into an unknown box (it stops instead). */
    auto?: boolean;
  };
}

/**
 * What staff would type into the PMS patient search. Health card when the fax has one,
 * otherwise "Last, First" from the printed name (faxes often have no health card).
 */
export function patientLookup(patient: Script["patient"]): string {
  // Name first: Kroll reads a 10-digit number typed in Patient Search as a PHONE number ("Searching By Phone Number"),
  // so a health card number finds nobody. The card is only a last resort when the fax has no name.
  const name = (patient.full_name ?? "").replace(/\s+/g, " ").trim();
  if (!name) return (patient.health_card_num ?? "").trim();
  // Kroll's search is a prefix search on the first name: "Cindy Marlene" finds nobody when Kroll has "Cindy". Use the first given name only.
  const firstOnly = (given: string) => given.trim().split(" ")[0] ?? "";
  if (name.includes(",")) {
    const [last, ...rest] = name.split(",");
    return `${last.trim()}, ${firstOnly(rest.join(" "))}`.replace(/,\s*$/, "");
  }
  const parts = name.split(" ");
  if (parts.length === 1) return parts[0];
  const last = parts[parts.length - 1];
  return `${last}, ${parts[0]}`;
}

export function buildHelperPayload(script: Script, medIndex: number, pmsId: PmsId): HelperPayload {
  const medication = script.medications[medIndex];
  return {
    target_system: getPmsProfile(pmsId).targetSystem,
    data: {
      patient_lookup: patientLookup(script.patient),
      prescriber_license: script.prescriber.license_number,
      din_code: medication?.is_compound ? "" : medication?.din ?? "",
      drug_name: [medication?.drug_name, medication?.strength].filter(Boolean).join(" ").trim(),
      quantity: String(medication?.quantity ?? ""),
      sig_text: toPmsSig(medication?.sig ?? ""),
    },
  };
}

export function buildHelperPayloads(script: Script, pmsId: PmsId): HelperPayload[] {
  return script.medications.map((_, index) => buildHelperPayload(script, index, pmsId));
}

export function payloadForMedication(
  script: Script,
  medIndex: number,
  pmsId: PmsId,
): HelperPayload["data"] {
  return buildHelperPayload(script, medIndex, pmsId).data;
}

/**
 * What to type into Kroll's drug search (F5). Kroll searches Brand(Generic) names, so "irbesartan 300 mg" finds nothing:
 * a DIN that is a Kroll product is exact, otherwise the bare drug name (no strength, form or brackets) lists every product to pick from.
 */
export function drugSearchTerm(med: Script["medications"][number] | undefined): string {
  if (!med) return "";
  const din = (med.din ?? "").replace(/\D/g, "");
  if (din.length === 8 && effectiveDinStatus(med).inKroll) return din;
  return drugNameTerm(med);
}

/** The bare drug name (no strength, form or brackets): what to type when searching the patient's history (Shift+F3). */
export function drugNameTerm(med: Script["medications"][number] | undefined): string {
  if (!med) return "";
  const strip = (t: string) =>
    t
      .replace(/\d+(\.\d+)?\s*(mg|mcg|ug|g|ml|iu|units?|%)(\s*\/\s*\d+(\.\d+)?\s*(mg|mcg|g|ml))?/gi, " ")
      .replace(/\b(tablets?|tabs?|capsules?|caps?|caplets?|solution|suspension|syrup|cream|ointment|gel|patch|inhaler|spray|drops|injection|er|xr|sr|cr|ir|hfa)\b/gi, " ")
      .replace(/[^A-Za-z0-9 \-']/g, " ")
      .replace(/\s+/g, " ")
      .trim();
  const generic = (med.generic_name ?? "").trim();
  if (generic) return generic;                                  // DPD's generic ("furosemide") beats the brand on the fax ("Lasix")
  const raw = (med.drug_name ?? "").trim();
  const head = strip(raw.split("(")[0]);                       // brand (or the only name) before any bracket
  if (head) return head;
  const inner = raw.match(/\(([^)]*)\)/);                      // "(salbutamol sulfate)" when nothing is left before it
  return inner ? strip(inner[1]) : strip(raw);
}

/** One small Kroll step (guided entry): the helper types just this field. */
export function buildStepPayload(
  script: Script,
  medIndex: number,
  pmsId: PmsId,
  step: KrollStep,
  opts?: { auto?: boolean },
): HelperPayload {
  const base = buildHelperPayload(script, medIndex, pmsId);
  if (step === "history" || step === "drug") {
    const med = script.medications[medIndex];
    const cands = med?.din_candidates ?? [];
    const names = [
      ...cands.filter((c) => c.din && c.din === med?.din).map((c) => c.brand),
      ...cands.filter((c) => !(c.din && c.din === med?.din)).map((c) => c.brand),
      med?.drug_name ?? "",
    ].filter(Boolean);
    base.data = {
      ...base.data,
      drug_name: (step === "history" ? drugNameTerm(med) : drugSearchTerm(med)) || base.data.drug_name,
      history_names: [...new Set(names)].slice(0, 8),
      strength: med?.strength ?? "",
      // History step: when Kroll's history list cannot be read, the helper takes the same product through the drug search.
      drug_search: drugSearchTerm(med),
    };
  }
  if (opts?.auto) base.data = { ...base.data, auto: true };
  return { ...base, step };
}
