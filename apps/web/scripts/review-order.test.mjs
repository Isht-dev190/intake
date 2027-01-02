#!/usr/bin/env node
/**
 * Tests for the review form's field order (U5; src/app/review/field-order.ts): flagged fields
 * first, Check, then Absent, then Trusted, then fields without a verdict, the schema's order kept
 * within each group. They import the real TypeScript module (Node strips the types).
 *
 * Usage: node --test scripts/review-order.test.mjs.
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import { flaggedFirst } from "../src/app/review/field-order.ts";

const SCHEMA = ["subtotal", "tax", "service_charge", "discount", "total", "cash", "change"];

describe("flaggedFirst", () => {
  test("Check, then Absent, then Trusted, schema order within each", () => {
    const verdict = {
      subtotal: "trusted",
      tax: "absent",
      service_charge: "absent",
      discount: "untrusted",
      total: "untrusted",
      cash: "trusted",
    };
    assert.deepEqual(flaggedFirst(SCHEMA, (f) => verdict[f]), [
      "discount",
      "total",
      "tax",
      "service_charge",
      "subtotal",
      "cash",
      "change", // no verdict: last
    ]);
  });

  test("without a verdict the schema's order stands, and the input is not changed", () => {
    const fields = [...SCHEMA];
    assert.deepEqual(flaggedFirst(fields, () => undefined), SCHEMA);
    assert.deepEqual(fields, SCHEMA);
  });

  test("a state this build doesn't know sorts with the unvalidated, not first", () => {
    assert.deepEqual(flaggedFirst(["a", "b"], (f) => (f === "a" ? "weird" : "untrusted")), ["b", "a"]);
  });
});

describe("flaggedFirst with states the API never sends (review of wave 11)", () => {
  test("inherited names such as constructor or toString count as no verdict", () => {
    const verdict = { subtotal: "constructor", tax: "toString", total: "untrusted", cash: "__proto__" };
    const order = flaggedFirst(SCHEMA, (f) => verdict[f]);
    assert.deepEqual(order, ["total", "subtotal", "tax", "service_charge", "discount", "cash", "change"]);
  });
});
