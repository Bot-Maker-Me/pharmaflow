import test from "node:test";
import assert from "node:assert/strict";
import { normalizeSig } from "./sig.ts";

const cases = [
  ["TAKE 1 TABLET DAILY LU=458", "1 TAB PO OD LU=458"],
  ["3 TABLETS AT 8 P.M. for 1 year", "3 TAB PO OD AT 8PM"],
  ["1 tab po bid prn pain", "1 TAB PO BID PRN PAIN"],
  ["Take 1 capsule by mouth three times daily for 10 days", "1 CAP PO TID X 10D"],
  ["TAKE 1 TABLET 1 time daily for 1 year", "1 TAB PO OD"],
  ["one cap 2 times a day", "1 CAP PO BID"],
  ["2 sprays each nostril od", "2 SPRAYS EACH NOSTRIL OD"],
  ["1 tab po qhs", "1 TAB PO QHS"],
  ["1 tab q4-6h prn", "1 TAB PO Q4-6H PRN"],
  ["Inject 10 units subcutaneously at bedtime", "INJECT 10 UNITS SC QHS"],
  ["Apply to affected area twice daily", "APPLY TO AFFECTED AREA BID"],
  ["1 tab p.o. q.d.", "1 TAB PO OD"],
  ["2 tabs every 8 hours with food", "2 TAB PO Q8H WITH FOOD"],
  ["take 1 tablet every morning", "1 TAB PO QAM"],
  ["1 tablet once weekly", "1 TAB PO ONCE WEEKLY"],
];
for (const [raw, want] of cases) test(raw, () => assert.equal(normalizeSig(raw).sig, want));

test("pharmacist note is split off", () => {
  const r = normalizeSig("TAKE 1 TABLET 1 time daily for 1 year Instructions for Pharmacy: (stop ozempic)");
  assert.equal(r.sig, "1 TAB PO OD");
  assert.equal(r.note, "STOP OZEMPIC");
  assert.deepEqual(r.dropped, ["for 1 year"]);
});
test("daily is only assumed from a clock time, with a warning", () => {
  assert.ok(normalizeSig("3 tablets at 8 pm").warnings.some((w) => /assumed/.test(w)));
});
test("unknown words are kept and flagged", () => {
  const r = normalizeSig("take 1 tablet daily until the swelling goes down");
  assert.equal(r.confident, false);
  assert.match(r.sig, /SWELLING/);
});
test("empty / no frequency is not confident", () => {
  assert.equal(normalizeSig("").confident, false);
  assert.equal(normalizeSig("1 tab").confident, false);
});
test("dose unit from the drug name when the sig has none", () => {
  assert.equal(normalizeSig("1 daily", { drug: "Metformin 500 mg tablet" }).sig, "1 TAB PO OD");
});

test("pharmacy style: spelling learned from its own finished sigs", () => {
  const style = { forms: { OD: "DAILY", PO: "BY MOUTH", TAB: "TABLETS", BID: "TWICE DAILY" }, take: true, upper: true, samples: 5000 };
  assert.equal(normalizeSig("1 tab po qd", { style }).sig, "TAKE 1 TABLET BY MOUTH DAILY");
  assert.equal(normalizeSig("2 tabs bid", { style }).sig, "TAKE 2 TABLETS BY MOUTH TWICE DAILY");
  assert.equal(normalizeSig("1 tab po qd", { style }).source, "style");
});
test("pharmacy history: same meaning reuses the pharmacy's own earlier sig word for word", () => {
  const known = ["TAKE ONE TABLET BY MOUTH ONCE A DAY IN THE MORNING"];
  const r = normalizeSig("1 tab qam for 1 year", { known, style: null });
  assert.equal(r.sig, "TAKE 1 TABLET BY MOUTH ONCE A DAY IN THE MORNING".replace("1 TABLET", "ONE TABLET"));
  assert.equal(r.source, "history");
});
test("history is never used when the meaning differs (dose / frequency)", () => {
  const r = normalizeSig("2 tab po bid", { known: ["TAKE 1 TABLET BY MOUTH DAILY"], style: null });
  assert.equal(r.sig, "2 TAB PO BID");
  assert.equal(r.source, "standard");
});
test("LU code of the fax is kept, the old one dropped", () => {
  const r = normalizeSig("1 tab daily LU=458", { known: ["1 TAB PO OD LU=111"], style: null });
  assert.equal(r.sig, "1 TAB PO OD LU=458");
});

test("Kroll shorthand T3T and times are parsed and rendered", async () => {
  const { normalizeSig } = await import("./sig.ts");
  const st = { forms: {}, take: false, upper: true, samples: 500, code: true, time: "dot_sp" };
  const a = normalizeSig("Take 3 tablets by mouth at 8 PM", { style: st, known: [] });
  assert.equal(a.sig, "T3T AT 8 P.M.");
  const b = normalizeSig("T3T AT 8 P.M.", { style: null, known: [] });
  assert.equal(b.key, a.key);
  const c = normalizeSig("1 capsule twice daily", { style: st, known: [] });
  assert.equal(c.sig, "T1C BID");
  const po = { forms: { OD: "QD", QHS: "HS", PO: "PO" }, take: false, upper: true, samples: 500, code: true, code_po: true, time: "plain" };
  assert.equal(normalizeSig("Take 1 tablet by mouth once daily", { style: po, known: [] }).sig, "T1T PO QD");
  assert.equal(normalizeSig("Take 2 tablets by mouth at bedtime", { style: po, known: [] }).sig, "T2T PO HS");
  assert.equal(normalizeSig("1 capsule twice daily", { style: po, known: [] }).sig, "T1C PO BID");
  const d = normalizeSig("Take 3 tablets at 8 PM", { style: null, known: ["T3T AT 8 P.M."] });
  assert.equal(d.sig, "T3T AT 8 P.M.");
});

test("pharmacy's most used exact sigs are reused when the meaning is the same", async () => {
  const { normalizeSig } = await import("./sig.ts");
  const st = { forms: { OD: "QD" }, take: false, upper: true, samples: 9000, code: true, code_po: true, time: "plain",
    common: [{ s: "T1T PO QD", n: 2222 }, { s: "T 1 TAB DY", n: 1283 }, { s: "*1", n: 900 }, { s: "T1T PO BID", n: 611 }] };
  assert.equal(normalizeSig("Take 1 tablet by mouth once daily", { style: st, known: [] }).sig, "T1T PO QD");
  assert.equal(normalizeSig("1 tab po bid", { style: st, known: [] }).sig, "T1T PO BID");
  assert.equal(normalizeSig("1 tab po bid", { style: st, known: [] }).source, "history");
  // this drug's own sig still wins over the pharmacy-wide one
  assert.equal(normalizeSig("1 tab po bid", { style: st, known: ["T1T BID"] }).sig, "T1T BID");
});

test("Kroll DY / UD / F7D wording is understood and written the pharmacy's way", async () => {
  const { normalizeSig } = await import("./sig.ts");
  const st = { forms: { OD: "QD", QID: "QID", PO: "PO" }, take: false, upper: true, samples: 9000, code: true, code_po: true, time: "plain", dur: "fd",
    common: [{ s: "T1T PO QD", n: 500 }, { s: "T 1 TAB PO DY", n: 300 }, { s: "T UD", n: 70 }] };
  assert.equal(normalizeSig("T 1 TAB PO DY", { style: null, known: [] }).confident, true);
  assert.equal(normalizeSig("T 1 TAB PO DY", { style: null, known: [] }).key, normalizeSig("T1T PO QD", { style: null, known: [] }).key);
  assert.equal(normalizeSig("Take 1 tablet by mouth once daily", { style: st, known: [] }).sig, "T1T PO QD");   // today's wording beats the old DY
  assert.equal(normalizeSig("Take 1 tablet by mouth four times daily for 7 days", { style: st, known: [] }).sig, "T1T PO QID F7D");
  assert.equal(normalizeSig("T1T PO QID F 7 DAYS", { style: null, known: [] }).key, normalizeSig("T1T PO QID F7D", { style: null, known: [] }).key);
  assert.equal(normalizeSig("Take as directed", { style: st, known: [] }).confident, true);
  assert.equal(normalizeSig("T UD", { style: st, known: [] }).sig, "T UD");
  assert.equal(normalizeSig("1 tab bid x 10 days", { style: { ...st, dur: "x", code: false }, known: [] }).sig.endsWith("X 10D"), true);
});

test("half tablets, creams, eye drops and inhalers use the pharmacy's abbreviations", async () => {
  const { normalizeSig } = await import("./sig.ts");
  const st = { forms: { OD: "QD", BID: "BID", PO: "PO", APPLY: "APP", INHALE: "INH", INSTILL: "INS", "TO AFFECTED AREA": "AA", "BOTH EYES": "OU", PUFF: "PFS" },
    take: false, upper: true, samples: 9000, code: true, code_po: true, time: "plain", dur: "fd", common: [] };
  assert.equal(normalizeSig("Take 1/2 tablet by mouth once daily", { style: st, known: [] }).sig, "TSST PO QD");
  assert.equal(normalizeSig("Apply to affected area twice daily", { style: st, known: [] }).sig, "APP AA BID");
  assert.equal(normalizeSig("Instill 1 drop in both eyes twice daily", { style: st, known: [] }).sig, "INS 1 GTT OU BID");
  assert.equal(normalizeSig("Inhale 2 puffs twice daily", { style: st, known: [] }).sig, "INH 2 PFS BID");
  assert.equal(normalizeSig("T SS OF A TAB PO DY", { style: null, known: [] }).key, normalizeSig("TSST PO QD", { style: null, known: [] }).key);
});

test("sigs that start with TAKE / TK, UD, and messy free text", async () => {
  const { normalizeSig } = await import("./sig.ts");
  const st = { forms: { OD: "QD", PO: "PO" }, take: false, upper: true, samples: 9000, code: true, code_po: true, time: "plain", dur: "fd", common: [{ s: "T UD", n: 99 }] };
  assert.equal(normalizeSig("TAKE PO UD", { style: st, known: [] }).sig, "T UD");
  assert.equal(normalizeSig("TAKE 1T PO QD", { style: st, known: [] }).sig, "T1T PO QD");
  assert.equal(normalizeSig("TK 1 TAB PO BID", { style: st, known: [] }).sig, "T1T PO BID");
  const messy = normalizeSig("TAKE 1 QAM & 1 HS", { style: st, known: [] });
  assert.equal(messy.sig, "TAKE 1 QAM & 1 HS"); assert.equal(messy.confident, false);   // never a scrambled rewrite
});

test("fax gives strength + 'N time daily': that is 1 tablet, not '60 MG'", () => {
  const r = normalizeSig("60 mg 1 time daily", { drug: "edoxaban (Tablet)", strength: "60 mg" });
  assert.equal(r.sig, "1 TAB PO OD");
  assert.equal(normalizeSig("12.5 mg BID for 100 days", { drug: "metoprolol (Tablet)", strength: "12.5 mg" }).sig, "1 TAB PO BID X 100D");
});
test("'1 time daily' with no dose assumes 1 tablet and warns", () => {
  const r = normalizeSig("1 time daily", { drug: "Eltroxin (Tablet)", strength: "125 mcg" });
  assert.equal(r.sig, "1 TAB PO OD");
  assert.ok(r.warnings.some((w) => /assumed/.test(w)));
});
test("mg dose that is a multiple of the strength becomes a tablet count with a warning", () => {
  const r = normalizeSig("100 mg once daily", { drug: "X (Tablet)", strength: "50 mg" });
  assert.equal(r.sig, "2 TAB PO OD");
  assert.ok(r.warnings.length > 0);
});
test("a real mg dose is left alone when the drug is not a tablet", () => {
  assert.match(normalizeSig("60 mg once daily", { drug: "X (Solution)", strength: "60 mg" }).sig, /60 MG/);
});

import { cleanStrength, daysIn, suggestQuantity } from "./sig.ts";
test("dosing text is not a strength", () => {
  assert.equal(cleanStrength("375 mg at bedtime plus 100 mg in the afternoon"), "");
  assert.equal(cleanStrength("60 mg"), "60 mg");
  assert.equal(cleanStrength("5/325 mg"), "5/325 mg");
});
test("days from text and quantity from a plain sig", () => {
  assert.equal(daysIn("dispense for 100 days"), 100);
  assert.equal(daysIn("for 1 year"), 365);
  assert.deepEqual(suggestQuantity("1 tablet twice daily", 100, { drug: "metoprolol (Tablet)" }), { qty: 200, perDay: 2 });
  assert.equal(suggestQuantity("1 tab at bedtime", 100, { drug: "x (Tablet)" }), null);
  assert.equal(suggestQuantity("1 tab prn", 30, { drug: "x (Tablet)" }), null);
});
