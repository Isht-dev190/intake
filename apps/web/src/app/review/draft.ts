/**
 * The review form's draft: the receipt as typed text while a reviewer edits it, and the changes
 * it makes, in the review API's edit paths. Add-ons (receipt-v3) are edited like line items: a
 * changed value is one edit, and an item whose add-ons were added or removed sends its whole
 * list. Its one value import is the receipt shape, so scripts/review-draft.test.mjs loads it.
 */

import {
  ADD_ON_FIELDS,
  HEADER_FIELDS,
  ITEM_FIELDS,
  addOnEditPath,
  addOnVerdictPath,
  addOnsEditPath,
  editPath,
  verdictPath,
  type AddOn,
  type AddOnField,
  type HeaderField,
  type ItemField,
  type LineItem,
  type Receipt,
} from "@/lib/receipt";
import type { FieldEdit } from "@/lib/review";

export const MAX_EDITS = 50; // review.py MAX_EDITS

/** Field values while editing, as typed. An empty input means "not printed" (null). */
export type DraftAddOn = Record<AddOnField, string>;
export type DraftItem = Record<ItemField, string> & { add_ons: DraftAddOn[] };
export type Draft = { header: Record<HeaderField, string>; items: DraftItem[] };

export const EMPTY_ADD_ON: DraftAddOn = { name: "", quantity: "", price: "" };
export const EMPTY_ITEM: DraftItem = { name: "", quantity: "", unit_price: "", price: "", add_ons: [] };

export function toDraft(receipt: Receipt): Draft {
  const header = {} as Record<HeaderField, string>;
  for (const [key] of HEADER_FIELDS) header[key] = receipt[key] ?? "";
  return {
    header,
    items: receipt.line_items.map((item) => ({
      name: item.name ?? "",
      quantity: item.quantity ?? "",
      unit_price: item.unit_price ?? "",
      price: item.price ?? "",
      add_ons: item.add_ons.map((addOn) => ({
        name: addOn.name ?? "",
        quantity: addOn.quantity ?? "",
        price: addOn.price ?? "",
      })),
    })),
  };
}

/** Typed text as stored: blank means not printed; anything else is kept exactly as typed. */
function stored(value: string): string | null {
  return value.trim() === "" ? null : value;
}

export function draftItems(draft: Draft): LineItem[] {
  return draft.items.map((item) => ({
    name: stored(item.name),
    quantity: stored(item.quantity),
    unit_price: stored(item.unit_price),
    price: stored(item.price),
    add_ons: item.add_ons.map((addOn) => ({
      name: stored(addOn.name),
      quantity: stored(addOn.quantity),
      price: stored(addOn.price),
    })),
  }));
}

function blankAddOn(addOn: AddOn): boolean {
  return ADD_ON_FIELDS.every(([key]) => addOn[key] === null);
}

function blankItem(item: LineItem): boolean {
  return ITEM_FIELDS.every(([key]) => item[key] === null) && item.add_ons.length === 0;
}

/** The lines to send: a row left (or made) wholly blank is dropped, so nothing empty is
 * delivered. One that was already blank in the receipt stays: the reviewer didn't touch it. */
function sentItems(receipt: Receipt, draft: Draft): LineItem[] {
  return draftItems(draft)
    .map((item, i) => {
      const before = receipt.line_items[i]?.add_ons ?? [];
      const kept = item.add_ons.filter(
        (addOn, j) => !blankAddOn(addOn) || (before[j] !== undefined && blankAddOn(before[j])),
      );
      return { ...item, add_ons: kept };
    })
    .filter((item, i) => {
      const before = receipt.line_items[i];
      return !blankItem(item) || (before !== undefined && blankItem(before));
    });
}

export function draftHeader(draft: Draft, key: HeaderField): string | null {
  return stored(draft.header[key]);
}

/** The draft with one line changed. */
export function withItem(draft: Draft, line: number, change: Partial<DraftItem>): Draft {
  return {
    ...draft,
    items: draft.items.map((item, i) => (i === line ? { ...item, ...change } : item)),
  };
}

/** The draft with one add-on's values changed. */
export function withAddOn(
  draft: Draft,
  line: number,
  index: number,
  change: Partial<DraftAddOn>,
): Draft {
  const addOns = draft.items[line].add_ons;
  return withItem(draft, line, {
    add_ons: addOns.map((addOn, j) => (j === index ? { ...addOn, ...change } : addOn)),
  });
}

/** The draft without one add-on; its item and the item's other add-ons stay. */
export function withoutAddOn(draft: Draft, line: number, index: number): Draft {
  return withItem(draft, line, {
    add_ons: draft.items[line].add_ons.filter((_, j) => j !== index),
  });
}

function addOnEdits(before: AddOn[], after: AddOn[], line: number): FieldEdit[] {
  if (before.length !== after.length) return [{ path: addOnsEditPath(line), value: after }];
  return after.flatMap((addOn, j) =>
    ADD_ON_FIELDS.filter(([key]) => addOn[key] !== before[j][key]).map(([key]) => ({
      path: addOnEditPath(line, j, key),
      value: addOn[key],
    })),
  );
}

/** The changes from the receipt under review to the draft, in the API's edit paths. */
export function diff(receipt: Receipt, draft: Draft): FieldEdit[] {
  const edits: FieldEdit[] = [];
  for (const [key] of HEADER_FIELDS) {
    const value = draftHeader(draft, key);
    if (value !== receipt[key]) edits.push({ path: editPath(key), value });
  }
  const items = sentItems(receipt, draft);
  const cells: FieldEdit[] = [];
  const sameLength = items.length === receipt.line_items.length;
  if (sameLength) {
    items.forEach((item, i) => {
      const before = receipt.line_items[i];
      for (const [key] of ITEM_FIELDS) {
        if (item[key] !== before[key]) cells.push({ path: editPath(key, i), value: item[key] });
      }
      cells.push(...addOnEdits(before.add_ons, item.add_ons, i));
    });
  }
  // Lines added or removed, or too many cells for one request: replace the whole list.
  if (!sameLength || edits.length + cells.length > MAX_EDITS) {
    edits.push({ path: "line_items", value: items });
  } else {
    edits.push(...cells);
  }
  return edits;
}

/** The edit paths that have an input in the form, where a problem is shown beside it. */
export function inputPaths(draft: Draft | null): Set<string> {
  const paths = new Set<string>(HEADER_FIELDS.map(([key]) => editPath(key)));
  draft?.items.forEach((item, i) => {
    for (const [key] of ITEM_FIELDS) paths.add(editPath(key, i));
    item.add_ons.forEach((_, j) => {
      for (const [key] of ADD_ON_FIELDS) paths.add(addOnEditPath(i, j, key));
    });
  });
  return paths;
}

/** A field the reviewer asked to see on the page image (follow-up 299): a header field, one
 * line's cell or one of its add-ons' cells. */
export type FieldRef =
  | { kind: "header"; key: HeaderField; label: string }
  | { kind: "item"; key: ItemField; line: number; label: string }
  | { kind: "add_on"; key: AddOnField; line: number; index: number; label: string };

/** The ref's value as the panel shows it now: the draft while editing, else the receipt. */
export function refValue(ref: FieldRef, receipt: Receipt, draft: Draft | null): string | null {
  if (ref.kind === "header") return draft ? draftHeader(draft, ref.key) : receipt[ref.key];
  const row = (draft ? draftItems(draft) : receipt.line_items)[ref.line];
  if (ref.kind === "item") return row?.[ref.key] ?? null;
  return row?.add_ons[ref.index]?.[ref.key] ?? null;
}

/** The ref's path in the review API, which also names it uniquely in the panel. */
export function refEditPath(ref: FieldRef): string {
  if (ref.kind === "header") return editPath(ref.key);
  if (ref.kind === "item") return editPath(ref.key, ref.line);
  return addOnEditPath(ref.line, ref.index, ref.key);
}

/** The ref's name in the validation verdict. */
export function refVerdictPath(ref: FieldRef): string {
  if (ref.kind === "header") return verdictPath(ref.key);
  if (ref.kind === "item") return verdictPath(ref.key, ref.line);
  return addOnVerdictPath(ref.line, ref.index, ref.key);
}
