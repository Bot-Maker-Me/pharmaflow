import test from "node:test";
import assert from "node:assert/strict";
import { buildSplitRows, splitSigFor } from "./splitMeds.ts";

const raw = "375 mg every day at bedtime for 100 days add 100 mg pregabalin in the afternoon, dispense for 100 days";
const splits = [
  { dose: "375 mg", pairs: [{ n: 51, parts: [{ strength: "75 mg", din: "02268434", name: "LYRICA 75mg" }, { strength: "300 mg", din: "02436019", name: "Jamp 300mg" }] }] },
  { dose: "100 mg", pairs: [{ n: 29, parts: [{ strength: "25 mg", din: "02423804", name: "Mint 25mg" }, { strength: "75 mg", din: "02268434", name: "LYRICA 75mg" }] }] },
];
test("two split doses become four lines, one capsule each, with the right timing", () => {
  const r = buildSplitRows({ drug_name: "pregabalin (Capsule)", sig: raw, refills: 0 }, splits);
  assert.equal(r.replace, true);
  assert.equal(r.rows.length, 4);
  assert.deepEqual(r.rows.map((x) => x.din), ["02268434", "02436019", "02423804", "02268434"]);
  assert.match(r.rows[0].sig, /1 CAP/);
  assert.match(r.rows[0].sig, /(bedtime|HS|QHS)/i);
  assert.match(r.rows[2].sig, /afternoon/i);
  assert.doesNotMatch(r.rows[2].sig, /375|bedtime/i);
});
test("a dose that has its own product keeps the original line", () => {
  const r = buildSplitRows({ drug_name: "pregabalin (Capsule)", sig: "300 mg at bedtime plus 100 mg in the afternoon", refills: 0 }, [splits[1]]);
  assert.equal(r.replace, false);
});
test("segment of a single dose", () => {
  assert.match(splitSigFor("375 mg at bedtime", "375 mg", "pregabalin (Capsule)", "75 mg"), /1 CAP/);
});
