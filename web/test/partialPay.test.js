import test from "node:test";
import assert from "node:assert/strict";
import { validatePartialPay } from "../src/partialPay.js";

test("TC-204-01 rejects an amount below INR 500", () => {
  assert.equal(validatePartialPay(499, 5000).ok, false);
});

test("TC-204-02 rejects an amount above the overdue total", () => {
  assert.equal(validatePartialPay(6000, 5000).ok, false);
});

test("TC-204-03 accepts an amount inside the bounds", () => {
  assert.equal(validatePartialPay(1500, 5000).ok, true);
});
