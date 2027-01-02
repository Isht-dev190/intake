#!/usr/bin/env node
/**
 * Tests for the receipt shape the web reads (src/lib/receipt.ts, receipt-v3): add-ons under an
 * item are read defensively, a receipt-v2 item gets none, and the verdict paths match the
 * rules' (`line_items[0].add_ons[1].price`). They import the real TypeScript module (Node strips
 * the types).
 *
 * Usage: node --test scripts/receipt.test.mjs.
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import {
  addOnVerdictPath,
  inputModeText,
  isLineItemList,
  pageImagesUnread,
  pricedAddOn,
  toLineItem,
  toReceipt,
  verdictPath,
} from "../src/lib/receipt.ts";

describe("toReceipt", () => {
  test("keeps add-ons under their item, in order", () => {
    const receipt = toReceipt({
      total: "20.000",
      line_items: [
        {
          name: "Dum Dum Thai Coffee",
          quantity: "1",
          unit_price: null,
          price: "19.000",
          add_ons: [{ name: "Ice", quantity: "1", price: "1.000" }],
        },
      ],
    });
    assert.deepEqual(receipt.line_items[0].add_ons, [{ name: "Ice", quantity: "1", price: "1.000" }]);
    assert.equal(receipt.total, "20.000");
  });

  test("a receipt-v2 item (no add_ons) gets an empty list", () => {
    const item = toLineItem({ name: "X", quantity: null, unit_price: null, price: "1" });
    assert.deepEqual(item.add_ons, []);
  });

  test("negative: junk add-ons are read as text or dropped keys, never trusted shapes", () => {
    const item = toLineItem({ name: "X", add_ons: [null, 5, { name: 7, extra: "y" }] });
    assert.deepEqual(item.add_ons, [
      { name: null, quantity: null, price: null },
      { name: null, quantity: null, price: null },
      { name: "7", quantity: null, price: null },
    ]);
    assert.deepEqual(toLineItem({ add_ons: "not a list" }).add_ons, []);
  });
});

describe("verdict paths", () => {
  test("match the rules' paths", () => {
    assert.equal(verdictPath("price", 0), "line_items[0].price");
    assert.equal(addOnVerdictPath(2, 1, "price"), "line_items[2].add_ons[1].price");
  });
});

describe("pricedAddOn", () => {
  const output = {
    line_items: [
      { name: "Tea", add_ons: [] },
      { name: "Toast", add_ons: [{ name: "Ice" }, { name: "<b>Keju</b>", price: "1.50" }] },
    ],
  };
  const rule = { rule: "add_on_priced", fields: ["line_items[1].add_ons[1].price"] };

  test("is the add-on the rule names, its text as extracted", () => {
    assert.deepEqual(pricedAddOn(rule, output), {
      name: "<b>Keju</b>",
      quantity: null,
      price: "1.50",
    });
  });

  test("negative: another rule, another path, or an extraction without it gives none", () => {
    assert.equal(pricedAddOn({ ...rule, rule: "grounded" }, output), null);
    assert.equal(pricedAddOn({ ...rule, fields: ["line_items[1].price"] }, output), null);
    assert.equal(pricedAddOn({ ...rule, fields: [] }, output), null);
    assert.equal(pricedAddOn({ ...rule, fields: ["line_items[9].add_ons[0].price"] }, output), null);
    assert.equal(pricedAddOn(rule, undefined), null);
    assert.equal(pricedAddOn(rule, { line_items: "junk" }), null);
  });
});

describe("an extraction that read no page image", () => {
  const failed = { rule: "page_images_read", status: "fail", detail: "The parse stored none." };

  test("the verdict says why, in the check's own words", () => {
    const grounded = { rule: "grounded", status: "pass", detail: "" };
    assert.equal(pageImagesUnread([grounded, failed]), failed.detail);
  });

  test("negative: no such result, or one that did not fail, says nothing", () => {
    assert.equal(pageImagesUnread([]), null);
    assert.equal(pageImagesUnread([{ ...failed, rule: "grounded" }]), null);
    assert.equal(pageImagesUnread([{ ...failed, status: "pass" }]), null);
  });

  test("the input mode names the mode asked for only when it was another", () => {
    assert.equal(
      inputModeText({ input_mode: "text", input_mode_requested: "hybrid" }),
      "text (hybrid was asked for; the parse stored no page image)",
    );
    assert.equal(inputModeText({ input_mode: "text", input_mode_requested: "text" }), "text");
    assert.equal(inputModeText({ input_mode: "text", input_mode_requested: null }), "text");
    assert.equal(inputModeText({ input_mode: "hybrid" }), "hybrid");
  });
});

describe("isLineItemList", () => {
  const item = { name: "Tea", quantity: "1", unit_price: null, price: "19.000" };

  test("accepts items with and without add-ons", () => {
    assert.equal(isLineItemList([item]), true);
    assert.equal(
      isLineItemList([{ ...item, add_ons: [{ name: "Ice", quantity: "1", price: "1.000" }] }]),
      true,
    );
  });

  test("negative: unknown keys, non-text values or a malformed add-on list are refused", () => {
    assert.equal(isLineItemList([{ ...item, sku: "9" }]), false);
    assert.equal(isLineItemList([{ ...item, price: 5 }]), false);
    assert.equal(isLineItemList([{ ...item, add_ons: "Ice" }]), false);
    assert.equal(isLineItemList([{ ...item, add_ons: [{ name: "Ice", unit_price: "1" }] }]), false);
    assert.equal(isLineItemList([{ ...item, add_ons: [null] }]), false);
    assert.equal(isLineItemList("x"), false);
  });
});
