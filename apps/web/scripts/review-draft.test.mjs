#!/usr/bin/env node
/**
 * Tests for the review form's draft (src/app/review/draft.ts; follow-up 974): a reviewer edits,
 * removes and adds add-ons under a line item, and the edits sent are the review API's paths
 * (`apps/api/tests/test_deliver.py` sends the same ones through to a delivery). They run the
 * draft functions the panel's inputs and buttons call; the rendered form is checked in a browser
 * by tools/browser-check ("review form: add-ons …"). A removed row takes its problems with it (995), and
 * the focus and the "Edited" marks follow the rows (974).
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
  ADD_LINE_ID,
  MAX_EDITS,
  addAddOnId,
  addOnRef,
  changedValue,
  diff,
  editedPaths,
  focusAfterRemoval,
  inputPaths,
  itemRef,
  pathAfterRemoval,
  pathLabel,
  problemsAfterRemoval,
  problemsInDraft,
  refAfterDiscard,
  refAfterRemoval,
  refAfterSave,
  refEditPath,
  refValue,
  refVerdictPath,
  removeId,
  toDraft,
  withAddOn,
  withItem,
  withoutAddOn,
  withoutRow,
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
    const cake = { name: "Cake", quantity: null, unit_price: null, price: null, add_ons: [] };
    assert.deepEqual(edits(before, swapped), [
      { path: "line_items", value: [before.line_items[1], cake] },
    ]);
  });

  test("one removed and one added in the same save send the list, not edits of other rows", () => {
    const before = receipt();
    const draft = withoutAddOn(toDraft(before), 0, 0);
    const jam = { ...EMPTY_ADD_ON, name: "Jam" };
    const sent = edits(before, withItem(draft, 0, { add_ons: [...draft.items[0].add_ons, jam] }));
    const added = { name: "Jam", quantity: null, price: null };
    assert.deepEqual(sent, [{ path: "line_items/0/add_ons", value: [PEARL, added] }]);
    // Pearl, which nobody touched, is not marked as edited; Jam is, whole.
    const log = [{ field_path: sent[0].path, old_value: [ICE, PEARL], new_value: sent[0].value }];
    assert.deepEqual([...editedPaths(log)], ["line_items/0/add_ons", "line_items/0/add_ons/1"]);
  });

  test("negative: a row removed and typed again as it was changes nothing", () => {
    const before = receipt();
    const draft = withoutAddOn(toDraft(before), 0, 1);
    const pearl = { ...EMPTY_ADD_ON, name: "Pearl", price: "4.000" };
    const again = withItem(draft, 0, { add_ons: [...draft.items[0].add_ons, pearl] });
    assert.deepEqual(edits(before, again), []);
    const toast = { ...EMPTY_ITEM, name: "Toast", quantity: "1", price: "5.000" };
    const lines = withoutRow(toDraft(before), { line: 1 });
    assert.deepEqual(edits(before, { ...lines, items: [...lines.items, toast] }), []);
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

  test("a line that was already blank in the receipt stays when one before it is removed", () => {
    const blank = { name: null, quantity: null, unit_price: null, price: null, add_ons: [] };
    const [tea, toast] = receipt().line_items;
    const before = toReceipt({ line_items: [tea, blank, toast] });
    assert.deepEqual(edits(before, withoutRow(toDraft(before), { line: 0 })), [
      { path: "line_items", value: [blank, toast] },
    ]);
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

const at = (path, message = "too long") => ({ path, message });
const paths = (problems) => problems.map((p) => p.path);

describe("problems after a refused save stay beside their rows (follow-up 995)", () => {
  test("removing an add-on drops its problem and moves up those of the add-ons after it", () => {
    const problems = [
      at("line_items/0/add_ons/0/price"),
      at("line_items/0/add_ons/1/price"),
      at("line_items/0/add_ons/2/name"),
    ];
    assert.deepEqual(paths(problemsAfterRemoval(problems, { line: 0, index: 1 })), [
      "line_items/0/add_ons/0/price",
      "line_items/0/add_ons/1/name",
    ]);
  });

  test("removing a line drops its problems, its add-ons' too, and moves up the lines after it", () => {
    const problems = [
      at("line_items/0/price"),
      at("line_items/1/name"),
      at("line_items/1/add_ons/0/price"),
      at("line_items/2/add_ons/1/price"),
      at("line_items/10/price"),
    ];
    assert.deepEqual(paths(problemsAfterRemoval(problems, { line: 1 })), [
      "line_items/0/price",
      "line_items/1/add_ons/1/price",
      "line_items/9/price",
    ]);
  });

  test("negative: other lines, header fields, whole lists and the request keep their problems", () => {
    const problems = [
      at("total"),
      at("line_items"),
      at("line_items/0/add_ons"),
      at("line_items/1/add_ons/1/price"),
      at("line_items/0/price"),
      at(null),
    ];
    assert.deepEqual(problemsAfterRemoval(problems, { line: 0, index: 0 }), problems);
    assert.deepEqual(paths(problemsAfterRemoval(problems, { line: 5 })), paths(problems));
  });

  test("a problem names the row as sent: blank rows left out of the save are counted back in", () => {
    const before = receipt();
    let draft = toDraft(before);
    draft = { ...draft, items: [...draft.items, EMPTY_ITEM, { ...EMPTY_ITEM, name: "Cake" }] };
    draft = withItem(draft, 1, { add_ons: [EMPTY_ADD_ON, { ...EMPTY_ADD_ON, name: "Jam" }] });
    // Sent: Thai Tea, Toast + Jam, Cake.
    assert.deepEqual(diff(before, draft)[0].value.map((i) => i.name), ["Thai Tea", "Toast", "Cake"]);
    const problems = [
      at("line_items/0/price"),
      at("line_items/1/add_ons/0/name"),
      at("line_items/2/name"),
      at("line_items/1/add_ons"),
      at("total"),
      at(null),
    ];
    assert.deepEqual(paths(problemsInDraft(problems, before, draft)), [
      "line_items/0/price",
      "line_items/1/add_ons/1/name",
      "line_items/3/name",
      "line_items/1/add_ons",
      "total",
      null,
    ]);
  });

  test("negative: a row the API names that wasn't sent is left as it came", () => {
    const before = receipt();
    const problems = [at("line_items/9/price"), at("line_items/0/add_ons/9/price")];
    assert.deepEqual(problemsInDraft(problems, before, toDraft(before)), problems);
  });

  test("the outlined field goes with its row, and its label with its new number", () => {
    const ref = addOnRef("price", 0, 1);
    assert.equal(ref.label, "Line 1 add-on 2 price");
    assert.deepEqual(refAfterRemoval(ref, { line: 0, index: 0 }), addOnRef("price", 0, 0));
    assert.equal(refAfterRemoval(ref, { line: 0, index: 1 }), null);
    assert.equal(refAfterRemoval(ref, { line: 0 }), null);
    assert.deepEqual(refAfterRemoval(itemRef("name", 2), { line: 0 }), itemRef("name", 1));
    assert.deepEqual(refAfterRemoval(itemRef("name", 0), { line: 0, index: 0 }), itemRef("name", 0));
    const header = { kind: "header", key: "total", label: "Total" };
    assert.equal(refAfterRemoval(header, { line: 0 }), header);
    assert.equal(pathAfterRemoval("line_items/0/price", { line: 0 }), null);
  });

  test("discarding puts the outline back on its row's place in the receipt", () => {
    const draft = withoutRow(toDraft(receipt()), { line: 0 }); // Toast is now line 1
    assert.deepEqual(refAfterDiscard(itemRef("price", 0), draft), itemRef("price", 1));
    const pearl = withoutRow(toDraft(receipt()), { line: 0, index: 0 });
    assert.deepEqual(refAfterDiscard(addOnRef("price", 0, 0), pearl), addOnRef("price", 0, 1));
    const added = { ...draft, items: [...draft.items, EMPTY_ITEM] };
    assert.equal(refAfterDiscard(itemRef("price", 1), added), null); // an added row is gone
    const header = { kind: "header", key: "total", label: "Total" };
    assert.equal(refAfterDiscard(header, draft), header);
  });

  test("saving moves the outline up past a blank row the save left out", () => {
    const before = receipt();
    const cake = { ...EMPTY_ITEM, name: "Cake" };
    let draft = toDraft(before);
    draft = { ...draft, items: [...draft.items, EMPTY_ITEM, cake] };
    draft = withItem(draft, 1, { add_ons: [EMPTY_ADD_ON, { ...EMPTY_ADD_ON, name: "Jam" }] });
    assert.deepEqual(refAfterSave(itemRef("name", 3), before, draft), itemRef("name", 2));
    assert.deepEqual(refAfterSave(addOnRef("name", 1, 1), before, draft), addOnRef("name", 1, 0));
    assert.deepEqual(refAfterSave(itemRef("name", 0), before, draft), itemRef("name", 0));
    assert.equal(refAfterSave(itemRef("name", 2), before, draft), null);
    assert.equal(refAfterSave(addOnRef("name", 1, 0), before, draft), null);
  });
});

describe("the focus after a row is removed (follow-up 974)", () => {
  const removed = (draft, row) => focusAfterRemoval(withoutRow(draft, row), row);

  test("the next row's Remove, else the one before, else the button that adds one", () => {
    let draft = toDraft(receipt());
    assert.equal(removed(draft, { line: 0, index: 0 }), removeId({ line: 0, index: 0 }));
    assert.equal(removed(draft, { line: 0, index: 1 }), removeId({ line: 0, index: 0 }));
    draft = withoutRow(draft, { line: 0, index: 1 });
    assert.equal(removed(draft, { line: 0, index: 0 }), addAddOnId(0));
    assert.equal(removed(draft, { line: 0 }), removeId({ line: 0 }));
    assert.equal(removed(draft, { line: 1 }), removeId({ line: 0 }));
    draft = withoutRow(draft, { line: 1 });
    assert.equal(removed(draft, { line: 0 }), ADD_LINE_ID);
  });

  test("negative: a line's button and its first add-on's are not the same", () => {
    assert.notEqual(removeId({ line: 0 }), removeId({ line: 0, index: 0 }));
    assert.equal(withoutRow(toDraft(receipt()), { line: 0, index: 0 }).items.length, 2);
  });
});

describe("the Edited mark follows its row (follow-up 974)", () => {
  const [TEA, TOAST] = receipt().line_items;
  const edit = (field_path, old_value, new_value) => ({ field_path, old_value, new_value });
  const marks = (...edits) => [...editedPaths(edits)].sort();

  test("an add-on edited, then the one before it removed", () => {
    const pearl = { ...PEARL, price: "3.000" };
    assert.deepEqual(
      marks(
        edit("line_items/0/add_ons/1/price", "4.000", "3.000"),
        edit("line_items/0/add_ons", [ICE, pearl], [pearl]),
      ),
      ["line_items/0/add_ons", "line_items/0/add_ons/0/price"],
    );
  });

  test("a line edited, then the one before it removed; the removed line's marks go with it", () => {
    const toast = { ...TOAST, price: "6.000" };
    const tea = { ...TEA, name: "Tea" };
    assert.deepEqual(
      marks(
        edit("total", "24.000", "6.000"),
        edit("line_items/0/name", "Thai Tea", "Tea"),
        edit("line_items/1/price", "5.000", "6.000"),
        edit("line_items", [tea, toast], [toast]),
      ),
      ["line_items", "line_items/0/price", "total"],
    );
  });

  test("a value changed in the same save as a removal is marked, and an added line whole", () => {
    const cake = { name: "Cake", quantity: null, unit_price: null, price: "9.000", add_ons: [] };
    assert.deepEqual(marks(edit("line_items", [TEA, TOAST], [{ ...TOAST, price: "6.000" }, cake])), [
      "line_items",
      "line_items/0/price",
      "line_items/1",
    ]);
  });

  test("an add-on's mark follows its line, and its own list when that changed too", () => {
    const pearl = { ...PEARL, price: "3.000" };
    const tea = { ...TEA, add_ons: [ICE, pearl] };
    const priced = edit("line_items/1/add_ons/1/price", "4.000", "3.000");
    assert.deepEqual(marks(priced, edit("line_items", [TOAST, tea], [tea])), [
      "line_items",
      "line_items/0/add_ons/1/price",
    ]);
    assert.deepEqual(
      marks(priced, edit("line_items", [TOAST, tea], [{ ...tea, add_ons: [pearl] }])),
      ["line_items", "line_items/0/add_ons", "line_items/0/add_ons/0/price"],
    );
  });

  test("a removed row's mark never lands on a neighbour with the same quantity and price", () => {
    const line = (name, price) => ({ name, quantity: "1", unit_price: null, price, add_ons: [] });
    const priced = edit("line_items/0/price", "4", "5");
    // Tea (price edited) removed, "Toats" corrected to "Toast": renamed in the same save, so the
    // log can't say which it was, and it is marked whole.
    assert.deepEqual(
      marks(priced, edit("line_items", [line("Tea", "5"), line("Toats", "5")], [line("Toast", "5")])),
      ["line_items", "line_items/0"],
    );
    assert.deepEqual(
      marks(priced, edit("line_items", [line("Tea", "5"), line("Toast", "5")], [line("Toast", "5")])),
      ["line_items"],
    );
  });

  test("one of two alike rows left: marked whole if one was edited, else not at all", () => {
    const two = [ICE, ICE];
    const removal = edit("line_items/0/add_ons", two, [ICE]);
    assert.deepEqual(marks(removal), ["line_items/0/add_ons"]);
    assert.deepEqual(marks(edit("line_items/0/add_ons/1/price", "2.000", "1.000"), removal), [
      "line_items/0/add_ons",
      "line_items/0/add_ons/0",
    ]);
    // Another like it added: the new one is marked, the first is not.
    assert.deepEqual(marks(edit("line_items/0/add_ons", [ICE], two)), [
      "line_items/0/add_ons",
      "line_items/0/add_ons/1",
    ]);
  });

  test("negative: a removal alone marks no value, and no edits mark nothing", () => {
    assert.deepEqual(marks(edit("line_items", [TEA, TOAST], [TOAST])), ["line_items"]);
    assert.deepEqual(marks(edit("line_items/0/add_ons", [ICE, PEARL], [PEARL])), [
      "line_items/0/add_ons",
    ]);
    assert.deepEqual(marks(), []);
    // A log value that isn't a list (nothing the API writes) marks the list only.
    assert.deepEqual(marks(edit("line_items", null, "x")), ["line_items"]);
  });

  test("a line replaced whole through the API with other add-ons hides their validation marks", () => {
    assert.deepEqual(marks(edit("line_items/0", TEA, { ...TEA, add_ons: [] })), [
      "line_items/0",
      "line_items/0/add_ons",
    ]);
    assert.deepEqual(marks(edit("line_items/0", TEA, { ...TEA, price: "1" })), ["line_items/0"]);
  });
});

describe("the change log in the form's words", () => {
  test("paths are named and numbered as the form does; an unknown one stays as it is", () => {
    assert.equal(pathLabel("service_charge"), "Service charge");
    assert.equal(pathLabel("line_items"), "Line items");
    assert.equal(pathLabel("line_items/1"), "Line 2");
    assert.equal(pathLabel("line_items/0/unit_price"), "Line 1 unit price");
    assert.equal(pathLabel("line_items/0/add_ons"), "Line 1 add-ons");
    assert.equal(pathLabel("line_items/0/add_ons/2"), "Line 1 add-on 3");
    assert.equal(pathLabel("line_items/0/add_ons/2/price"), "Line 1 add-on 3 price");
    for (const path of ["colour", "line_items/0/colour", "line_items/0/add_ons/price", "edits/1"]) {
      assert.equal(pathLabel(path), path);
    }
  });

  test("a list is shown one row a line, add-ons under their line; null is not printed", () => {
    const [tea, toast] = receipt().line_items;
    assert.deepEqual(changedValue("line_items", [tea, toast]), [
      "Thai Tea, quantity 1, price 19.000",
      "+ Ice, quantity 1, price 1.000",
      "+ Pearl, price 4.000",
      "Toast, quantity 1, price 5.000",
    ]);
    assert.deepEqual(changedValue("line_items/0/add_ons", [PEARL]), ["+ Pearl, price 4.000"]);
    assert.deepEqual(changedValue("line_items/0/add_ons", []), ["none"]);
    assert.deepEqual(changedValue("line_items/1", toast), ["Toast, quantity 1, price 5.000"]);
    assert.deepEqual(changedValue("total", "24.000"), ["24.000"]);
    assert.equal(changedValue("total", null), null);
  });

  test("negative: a value of another shape is shown as JSON, never dropped", () => {
    assert.deepEqual(changedValue("total", { a: 1 }), ['{"a":1}']);
    assert.deepEqual(changedValue("line_items", { a: 1 }), ['{"a":1}']);
  });
});
