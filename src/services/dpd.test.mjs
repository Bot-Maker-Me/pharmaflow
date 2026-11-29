import test from "node:test";
import assert from "node:assert/strict";
import { isValidDinFormat, effectiveDinStatus, normaliseDin } from "./dpd.ts";

test("DINs have no check digit: a real DIN is valid", () => {
  assert.equal(isValidDinFormat("02554224"), true);
  assert.equal(isValidDinFormat("00578444"), true);
  assert.equal(isValidDinFormat("1234"), false);
});
test("7 digits = lost leading zero", () => assert.equal(normaliseDin("2554224"), "02554224"));
test("a DIN that is a Kroll candidate shows as verified / found in Kroll", () => {
  const r = effectiveDinStatus({ din: "02554224", din_status: "invalid", din_candidates: [{ din: "02554224", brand: "Teva-Edoxaban" }] });
  assert.equal(r.status, "verified");
  assert.equal(r.inKroll, true);
});
test("a well-formed DIN not in Kroll is unverified, never invalid", () => {
  assert.equal(effectiveDinStatus({ din: "00578444", din_status: "invalid" }).status, "unverified");
});
