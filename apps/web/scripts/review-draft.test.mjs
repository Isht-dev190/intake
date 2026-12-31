#!/usr/bin/env node
/**
 * Tests for the review form's draft (src/app/review/draft.ts; follow-up 974): a reviewer edits,
 * removes and adds add-ons under a line item, and the edits sent are the review API's paths
 * (`apps/api/tests/test_deliver.py` sends the same ones through to a delivery). They run the
 * draft functions the panel's inputs and buttons call; the rendered form is not covered here.
 *
 * Usage: node --test scripts/review-draft.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import { dirname, join } from "node:path";
import { describe, test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const SRC = pathToFileURL(join(ROOT, "src") + "/").href;

// The draft imports `@/lib/receipt`: point the alias at src/, as tsconfig does.
registerHooks({
  resolve(specifier, context, nextResolve) {
    return specifier.startsWith("@/")
      ? nextResolve(`${SRC}${specifier.slice(2)}.ts`, context)
      : nextResolve(specifier, context);
  },
});

const {
  EMPTY_ADD_ON,
  EMPTY_ITEM,
  MAX_EDITS,
  diff,
  inputPaths,
  refEditPath,
  refValue,
  refVerdictPath,
  toDraft,
  withAddOn,
  withItem,
  withoutAddOn,
} = await import(`${SRC}app/review/draft.ts`);
const { isEditValue, toReceipt } = await import(`${SRC}lib/receipt.ts`);

const ICE = { name: "Ice", quantity: "1", price: "1.000" };
const PEARL = { name: "Pearl", quantity: null, price: "4.000" };

function receipt() {
  return toReceipt({
    total: "24.000",
    line_items: [
      { name: "Thai Tea", quantity: "1", unit_price: null, price: "19.000", add_ons: [ICE, PEARL] },
      { name: "Toast", quantity: "1", unit_price: null, price: "5.000", add_ons: [] },
    ],
  });
}

/** Every edit the form makes must pass the Server Action's own check. */
function edits(before, draft) {
  const out = diff(before, draft);
  for (const { path, value } of out) assert.equal(isEditValue(path, value), true, path);
  return out;
}

describe("editing an add-on", () => {
  test("a changed name, quantity or price is one edit each, at the add-on's path", () => {
    const before = receipt();
    let draft = withAddOn(toDraft(before), 0, 1, { name: "Pearl (R)", quantity: "2" });
    draft = withAddOn(draft, 0, 1, { price: "3.000" });
    assert.deepEqual(edits(before, draft), [
      { path: "line_items/0/add_ons/1/name", value: "Pearl (R)" },
      { path: "line_items/0/add_ons/1/quantity", value: "2" },
      { path: "line_items/0/add_ons/1/price", value: "3.000" },
    ]);
  });

  test("a cleared input means not printed", () => {
    const before = receipt();
    assert.deepEqual(edits(before, withAddOn(toDraft(before), 0, 0, { price: "  " })), [
      { path: "line_items/0/add_ons/0/price", value: null },
    ]);
  });

  test("removing one sends the item's remaining add-ons, and nothing about other lines", () => {
    const before = receipt();
    assert.deepEqual(edits(before, withoutAddOn(toDraft(before), 0, 0)), [
      { path: "line_items/0/add_ons", value: [PEARL] },
    ]);
  });

  test("removing the last one sends an empty list", () => {
    const before = receipt();
    const draft = withoutAddOn(withoutAddOn(toDraft(before), 0, 1), 0, 0);
    assert.deepEqual(edits(before, draft), [{ path: "line_items/0/add_ons", value: [] }]);
  });

  test("a missed add-on can be added under its line", () => {
    const before = receipt();
    const draft = withAddOn(
      withItem(toDraft(before), 1, { add_ons: [EMPTY_ADD_ON] }),
      1,
      0,
      { name: "Jam", price: "0" },
    );
    assert.deepEqual(edits(before, draft), [
      { path: "line_items/1/add_ons", value: [{ name: "Jam", quantity: null, price: "0" }] },
    ]);
  });

  test("a line replaced by a new one doesn't leave its add-ons behind", () => {
    const before = receipt();
    const draft = toDraft(before);
    // Line 1 removed (Toast moves up) and a new line added: the count is unchanged.
    const swapped = { ...draft, items: [draft.items[1], { ...EMPTY_ITEM, name: "Cake" }] };
    const sent = edits(before, swapped);
    assert.deepEqual(
      sent.find((e) => e.path === "line_items/0/add_ons"),
      { path: "line_items/0/add_ons", value: [] },
    );
  });

  test("more changes than one request holds replace the whole list, add-ons included", () => {
    const many = Array.from({ length: MAX_EDITS + 1 }, (_, j) => ({ ...ICE, name: `Part ${j}` }));
    const before = toReceipt({ line_items: [{ name: "Set", add_ons: many }] });
    let draft = toDraft(before);
    many.forEach((_, j) => (draft = withAddOn(draft, 0, j, { price: "2" })));
    const [only, ...rest] = edits(before, draft);
    assert.deepEqual([only.path, rest.length], ["line_items", 0]);
    assert.equal(only.value[0].add_ons.at(-1).price, "2");
  });

  test("negative: an untouched draft sends nothing, and an edit changes only its add-on", () => {
    const before = receipt();
    const draft = toDraft(before);
    assert.deepEqual(diff(before, draft), []);
    const changed = withAddOn(draft, 0, 0, { price: "9" });
    assert.equal(draft.items[0].add_ons[0].price, "1.000"); // the draft it came from is kept
    assert.deepEqual(changed.items[0].add_ons[1], draft.items[0].add_ons[1]);
    assert.deepEqual(changed.items[1], draft.items[1]);
  });
});

describe("a wholly blank row is never sent (negative)", () => {
  test("an added add-on or line left blank changes nothing", () => {
    const before = receipt();
    const draft = toDraft(before);
    const addOns = [...draft.items[1].add_ons, { ...EMPTY_ADD_ON, name: "  " }];
    assert.deepEqual(edits(before, withItem(draft, 1, { add_ons: addOns })), []);
    assert.deepEqual(edits(before, { ...draft, items: [...draft.items, EMPTY_ITEM] }), []);
  });

  test("clearing every value of an add-on or a line removes it", () => {
    const before = receipt();
    const draft = toDraft(before);
    assert.deepEqual(edits(before, withAddOn(draft, 0, 0, EMPTY_ADD_ON)), [
      { path: "line_items/0/add_ons", value: [PEARL] },
    ]);
    assert.deepEqual(edits(before, withItem(draft, 1, EMPTY_ITEM)), [
      { path: "line_items", value: [before.line_items[0]] },
    ]);
  });

  test("a row that was already blank in the receipt is left alone", () => {
    const blank = { name: null, quantity: null, price: null };
    const before = toReceipt({
      total: "5.000",
      line_items: [{ name: "Toast", quantity: "1", unit_price: null, price: "5.000", add_ons: [blank] }],
    });
    assert.deepEqual(edits(before, toDraft(before)), []);
  });
});

describe("a problem or an outline names the add-on's own cell", () => {
  test("add-on inputs are known paths; a removed one's is not, so its problem goes in the notice", () => {
    const draft = toDraft(receipt());
    assert.equal(inputPaths(draft).has("line_items/0/add_ons/1/price"), true);
    assert.equal(inputPaths(withoutAddOn(draft, 0, 1)).has("line_items/0/add_ons/1/price"), false);
    assert.equal(inputPaths(null).has("total"), true);
    assert.equal(inputPaths(null).has("line_items/0/price"), false);
  });

  test("the chosen field's paths and value, in the receipt and the draft", () => {
    const before = receipt();
    const ref = { kind: "add_on", key: "price", line: 0, index: 1, label: "Line 1 add-on 2 price" };
    assert.equal(refEditPath(ref), "line_items/0/add_ons/1/price");
    assert.equal(refVerdictPath(ref), "line_items[0].add_ons[1].price");
    assert.equal(refValue(ref, before, null), "4.000");
    const draft = withAddOn(toDraft(before), 0, 1, { price: "3.000" });
    assert.equal(refValue(ref, before, draft), "3.000");
    assert.equal(refValue(ref, before, withoutAddOn(draft, 0, 1)), null);
    const line = { kind: "item", key: "price", line: 0, label: "Line 1 price" };
    assert.equal(refEditPath(line), "line_items/0/price");
    assert.equal(refValue(line, before, null), "19.000");
  });
});

describe("isEditValue (the Server Action's check)", () => {
  test("negative: a list goes only where the receipt has that list, in its own shape", () => {
    assert.equal(isEditValue("total", "5"), true);
    assert.equal(isEditValue("line_items/0/add_ons/0/price", null), true);
    assert.equal(isEditValue("total", [ICE]), false);
    assert.equal(isEditValue("line_items/0/add_ons/0/price", [ICE]), false);
    assert.equal(isEditValue("line_items/0/add_ons", "Ice"), false);
    assert.equal(isEditValue("line_items/0/add_ons", [{ ...ICE, unit_price: "1" }]), false);
    assert.equal(isEditValue("line_items/0/add_ons", [{ ...ICE, price: 1 }]), false);
    assert.equal(isEditValue("line_items", [ICE]), false); // an add-on is not a line
  });
});
