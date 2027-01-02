/**
 * The review form's draft: the receipt as typed text while a reviewer edits it, and the changes
 * it makes, in the review API's edit paths. Add-ons (receipt-v3) are edited like line items: a
 * changed value is one edit, and an item whose add-ons were added or removed sends its whole
 * list. A removed row takes its problems and its outline with it and the rows after it keep
 * theirs (follow-up 995), and an "Edited" mark follows its row (974). Its one value import is the
 * receipt shape, so scripts/review-draft.test.mjs loads it.
 */

import {
  ADD_ON_FIELDS,
  HEADER_FIELDS,
  ITEM_FIELDS,
  addOnEditPath,
  addOnVerdictPath,
  addOnsEditPath,
  editPath,
  toAddOns,
  toLineItem,
  verdictPath,
  type AddOn,
  type AddOnField,
  type HeaderField,
  type ItemField,
  type LineItem,
  type Receipt,
} from "@/lib/receipt";
import type { FieldEdit, FieldProblem, ReviewEdit } from "@/lib/review";

export const MAX_EDITS = 50; // review.py MAX_EDITS

/** Field values while editing, as typed. An empty input means "not printed" (null). `was` is the
 * row's place in the receipt under review; a row the reviewer added has none. */
export type DraftAddOn = Record<AddOnField, string> & { was?: number };
export type DraftItem = Record<ItemField, string> & { add_ons: DraftAddOn[]; was?: number };
export type Draft = { header: Record<HeaderField, string>; items: DraftItem[] };

export const EMPTY_ADD_ON: DraftAddOn = { name: "", quantity: "", price: "" };
export const EMPTY_ITEM: DraftItem = { name: "", quantity: "", unit_price: "", price: "", add_ons: [] };

export function toDraft(receipt: Receipt): Draft {
  const header = {} as Record<HeaderField, string>;
  for (const [key] of HEADER_FIELDS) header[key] = receipt[key] ?? "";
  return {
    header,
    items: receipt.line_items.map((item, i) => ({
      was: i,
      name: item.name ?? "",
      quantity: item.quantity ?? "",
      unit_price: item.unit_price ?? "",
      price: item.price ?? "",
      add_ons: item.add_ons.map((addOn, j) => ({
        was: j,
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

/** A line to send, with the draft rows it and its add-ons come from. */
type SentRow = { line: number; addOns: number[]; item: LineItem };

/** The lines to send: a row left (or made) wholly blank is dropped, so nothing empty is
 * delivered. One that was already blank in the receipt stays: the reviewer didn't touch it. */
function sentRows(receipt: Receipt, draft: Draft): SentRow[] {
  return draftItems(draft)
    .map((item, line) => {
      const { was, add_ons: rows } = draft.items[line];
      const before = was === undefined ? [] : receipt.line_items[was].add_ons;
      const addOns = item.add_ons.flatMap((addOn, j) => {
        const from = rows[j].was;
        return !blankAddOn(addOn) || (from !== undefined && blankAddOn(before[from])) ? [j] : [];
      });
      return { line, addOns, item: { ...item, add_ons: addOns.map((j) => item.add_ons[j]) } };
    })
    .filter(({ line, item }) => {
      const { was } = draft.items[line];
      return !blankItem(item) || (was !== undefined && blankItem(receipt.line_items[was]));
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

/** A row the reviewer removes: a line (with its add-ons), or one add-on (`index`) of a line. */
export type RowRef = { line: number; index?: number };

export function withoutRow(draft: Draft, { line, index }: RowRef): Draft {
  if (index !== undefined) return withoutAddOn(draft, line, index);
  return { ...draft, items: draft.items.filter((_, i) => i !== line) };
}

/** Where an edit path points once `removed` is gone: the rows after it move up by one. Null for
 * a path of the removed row itself. A header field's path and a whole list's stay. */
export function pathAfterRemoval(path: string, removed: RowRef): string | null {
  const parts = path.split("/");
  const at = removed.index === undefined ? 1 : 3;
  if (parts[0] !== "line_items" || parts.length <= at) return path;
  if (at === 3 && (parts[1] !== String(removed.line) || parts[2] !== "add_ons")) return path;
  const gone = removed.index ?? removed.line;
  const row = Number(parts[at]);
  if (row === gone) return null;
  if (row > gone) parts[at] = String(row - 1);
  return parts.join("/");
}

/** The problems still to fix once a row is removed, each beside the row it was about. */
export function problemsAfterRemoval(
  problems: readonly FieldProblem[],
  removed: RowRef,
): FieldProblem[] {
  return problems.flatMap((p) => {
    if (p.path === null) return [p];
    const path = pathAfterRemoval(p.path, removed);
    return path === null ? [] : [{ ...p, path }];
  });
}

/** The API's problems, which count the rows as sent, on the draft's own rows: a blank row the
 * save left out still shows in the form, so the rows after it sit one further down there. */
export function problemsInDraft(
  problems: readonly FieldProblem[],
  receipt: Receipt,
  draft: Draft,
): FieldProblem[] {
  const rows = sentRows(receipt, draft);
  return problems.map((p) => {
    const parts = p.path?.split("/") ?? [];
    const row = parts[0] === "line_items" ? rows[Number(parts[1])] : undefined;
    if (row === undefined) return p;
    parts[1] = String(row.line);
    const addOn = parts[2] === "add_ons" ? row.addOns[Number(parts[3])] : undefined;
    if (addOn !== undefined) parts[3] = String(addOn);
    return { ...p, path: parts.join("/") };
  });
}

/** The ids of the form's row buttons, where the keyboard focus goes after a removal. */
export const ADD_LINE_ID = "add-line-item";
export function addAddOnId(line: number): string {
  return `line-${line}-add-add-on`;
}
export function removeId({ line, index }: RowRef): string {
  return index === undefined ? `line-${line}-remove` : `line-${line}-add-on-${index}-remove`;
}

/** The button to focus once `removed` is gone from `after`: Remove on the row that took its
 * place, else on the row before it, else the button that adds such a row. */
export function focusAfterRemoval(after: Draft, removed: RowRef): string {
  const { line, index } = removed;
  if (index === undefined) {
    const last = after.items.length - 1;
    return last < 0 ? ADD_LINE_ID : removeId({ line: Math.min(line, last) });
  }
  const last = after.items[line].add_ons.length - 1;
  return last < 0 ? addAddOnId(line) : removeId({ line, index: Math.min(index, last) });
}

/** Whether the rows sent are the receipt's own, each at its place: only then is a change one
 * value's edit. With a row removed and another added the count is the same, but an edit per
 * value would say the wrong rows were changed. */
function inPlace(sent: readonly (number | undefined)[], before: readonly unknown[]): boolean {
  return sent.length === before.length && sent.every((was, i) => was === i);
}

function same(before: unknown, after: unknown): boolean {
  return JSON.stringify(before) === JSON.stringify(after);
}

function addOnEdits(before: AddOn[], after: AddOn[], kept: boolean, line: number): FieldEdit[] {
  if (!kept) return same(before, after) ? [] : [{ path: addOnsEditPath(line), value: after }];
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
  const rows = sentRows(receipt, draft);
  const items = rows.map((row) => row.item);
  const kept = inPlace(rows.map(({ line }) => draft.items[line].was), receipt.line_items);
  if (!kept && same(receipt.line_items, items)) return edits;
  const cells: FieldEdit[] = [];
  if (kept) {
    rows.forEach(({ item, line, addOns }, i) => {
      const before = receipt.line_items[i];
      for (const [key] of ITEM_FIELDS) {
        if (item[key] !== before[key]) cells.push({ path: editPath(key, i), value: item[key] });
      }
      const from = addOns.map((j) => draft.items[line].add_ons[j].was);
      cells.push(...addOnEdits(before.add_ons, item.add_ons, inPlace(from, before.add_ons), i));
    });
  }
  // Lines added or removed, or too many cells for one request: replace the whole list.
  if (!kept || edits.length + cells.length > MAX_EDITS) {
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

export function itemRef(key: ItemField, line: number): FieldRef {
  return { kind: "item", key, line, label: pathLabel(editPath(key, line)) };
}

export function addOnRef(key: AddOnField, line: number, index: number): FieldRef {
  return { kind: "add_on", key, line, index, label: pathLabel(addOnEditPath(line, index, key)) };
}

/** The outlined field once a row is removed: the same value at its new place, or none when it
 * was in the removed row. */
export function refAfterRemoval(ref: FieldRef, removed: RowRef): FieldRef | null {
  if (ref.kind === "header") return ref;
  const path = pathAfterRemoval(refEditPath(ref), removed);
  if (path === null) return null;
  const parts = path.split("/");
  if (ref.kind === "item") return itemRef(ref.key, Number(parts[1]));
  return addOnRef(ref.key, Number(parts[1]), Number(parts[3]));
}

/** The outlined field at another place of its line and add-on; none when either has none. */
function refMoved(
  ref: FieldRef,
  line: number | undefined,
  addOn: (index: number) => number | undefined,
): FieldRef | null {
  if (ref.kind === "header") return ref;
  if (line === undefined) return null;
  if (ref.kind === "item") return itemRef(ref.key, line);
  const index = addOn(ref.index);
  return index === undefined ? null : addOnRef(ref.key, line, index);
}

/** The outlined field once the draft is discarded: back at its row's place in the receipt, or
 * none when the reviewer had added the row. */
export function refAfterDiscard(ref: FieldRef, draft: Draft): FieldRef | null {
  const row = ref.kind === "header" ? undefined : draft.items[ref.line];
  return refMoved(ref, row?.was, (index) => row?.add_ons[index]?.was);
}

/** The outlined field once the draft is saved: a blank row left out moves the later ones up. */
export function refAfterSave(ref: FieldRef, receipt: Receipt, draft: Draft): FieldRef | null {
  const place = (i: number) => (i < 0 ? undefined : i);
  const rows = sentRows(receipt, draft);
  const line = ref.kind === "header" ? -1 : rows.findIndex((row) => row.line === ref.line);
  return refMoved(ref, place(line), (index) => place(rows[line].addOns.indexOf(index)));
}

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

const LABELS = new Map<string, string>([...HEADER_FIELDS, ...ITEM_FIELDS]);

/** An edit path as the form names it, counting from 1: `line_items/0/add_ons/1/price` is
 * "Line 1 add-on 2 price". A path the receipt doesn't have stays as it is. */
export function pathLabel(path: string): string {
  if (path === "line_items") return "Line items";
  const at = /^line_items\/([0-9]+)(?:\/(add_ons)(?:\/([0-9]+))?)?(?:\/([a-z_]+))?$/.exec(path);
  if (at === null) return LABELS.get(path) ?? path;
  const [, line, addOns, index, key] = at;
  const field = key === undefined ? "" : LABELS.get(key)?.toLowerCase();
  if (field === undefined || (key !== undefined && addOns !== undefined && index === undefined)) {
    return path;
  }
  const row =
    `Line ${Number(line) + 1}` +
    (addOns === undefined ? "" : index === undefined ? " add-ons" : ` add-on ${Number(index) + 1}`);
  return field === "" ? row : `${row} ${field}`;
}

/** A row in words: its name, then each other value under its field's name. */
function rowText(row: LineItem | AddOn): string {
  const parts = ITEM_FIELDS.flatMap(([key, label]) => {
    const value = key in row ? (row as LineItem)[key] : null;
    if (key === "name") return [value ?? "(no name)"];
    return value === null ? [] : [`${label.toLowerCase()} ${value}`];
  });
  return parts.join(", ");
}

/** A changed value from the edit log as lines of text: a list or a row in words, an add-on
 * indented under its line. Null when it is not printed. Untrusted: rendered as text only. */
export function changedValue(path: string, value: unknown): string[] | null {
  if (value === null || value === undefined) return null;
  if (typeof value === "string") return [value];
  const addOnText = (addOn: AddOn) => `+ ${rowText(addOn)}`;
  const items = (raw: unknown[]) =>
    raw.map(toLineItem).flatMap((item) => [rowText(item), ...item.add_ons.map(addOnText)]);
  if (path === "line_items" && Array.isArray(value)) return value.length > 0 ? items(value) : ["none"];
  if (/^line_items\/[0-9]+$/.test(path) && !Array.isArray(value)) return items([value]);
  if (/^line_items\/[0-9]+\/add_ons$/.test(path) && Array.isArray(value)) {
    return value.length > 0 ? toAddOns(value).map(addOnText) : ["none"];
  }
  if (/^line_items\/[0-9]+\/add_ons\/[0-9]+$/.test(path) && !Array.isArray(value)) {
    return toAddOns([value]).map(addOnText);
  }
  return [JSON.stringify(value)];
}

type Row = LineItem | AddOn;

function cells(row: Row): (string | null)[] {
  return ITEM_FIELDS.map(([key]) => (key in row ? (row as LineItem)[key] : null));
}

/** How many printed values two rows share; -1 when they can't be taken for the same row: another
 * name, or fewer than half of the values the new one prints. Two wholly blank rows are the same. */
function likeness(before: Row, after: Row): number {
  if (before.name !== after.name) return -1;
  const old = cells(before);
  const now = cells(after);
  const printed = now.filter((v) => v !== null).length;
  if (printed === 0) return old.every((v) => v === null) ? 1 : -1;
  const same = now.filter((v, k) => v !== null && v === old[k]).length;
  return same * 2 >= printed ? same : -1;
}

/** For each row of `after`, the rows of `before` it may be, by the pairings in order that keep
 * the most values; none for a new row. Several when rows are too alike to tell which is left. */
function matchRows(before: readonly Row[], after: readonly Row[]): number[][] {
  const grid = () =>
    Array.from({ length: before.length + 1 }, () => new Array<number>(after.length + 1).fill(0));
  const score = before.map((was) => after.map((now) => likeness(was, now)));
  const upTo = grid(); // the most values kept by the rows before (i, j)
  const rest = grid(); // and by those from (i, j) on
  before.forEach((_, i) =>
    after.forEach((_, j) => {
      const paired = score[i][j] < 0 ? -1 : score[i][j] + upTo[i][j];
      upTo[i + 1][j + 1] = Math.max(upTo[i][j + 1], upTo[i + 1][j], paired);
    }),
  );
  for (let i = before.length - 1; i >= 0; i--) {
    for (let j = after.length - 1; j >= 0; j--) {
      const paired = score[i][j] < 0 ? -1 : score[i][j] + rest[i + 1][j + 1];
      rest[i][j] = Math.max(rest[i + 1][j], rest[i][j + 1], paired);
    }
  }
  const kept = new Set<number>(); // the rows of one best pairing: the others are new
  for (let i = 0, j = 0; i < before.length && j < after.length; ) {
    if (score[i][j] >= 0 && rest[i][j] === score[i][j] + rest[i + 1][j + 1]) {
      kept.add(j++);
      i++;
    } else if (rest[i][j] === rest[i + 1][j]) i++;
    else j++;
  }
  return after.map((_, j) =>
    kept.has(j)
      ? before.flatMap((_, i) =>
          score[i][j] >= 0 && upTo[i][j] + score[i][j] + rest[i + 1][j + 1] === rest[0][0] ? [i] : [],
        )
      : [],
  );
}

/** The marks at or below `path`, relative to it ("" is `path` itself). */
function marksUnder(marks: ReadonlySet<string>, path: string): Set<string> {
  const under = new Set<string>();
  for (const mark of marks) {
    if (mark === path) under.add("");
    else if (mark.startsWith(`${path}/`)) under.add(mark.slice(path.length + 1));
  }
  return under;
}

/** A row's marks once it is `now`: the ones it had, and the values that changed. */
function rowMarks(was: Row, now: Row, had: ReadonlySet<string>): Set<string> {
  const nested = "add_ons" in was && "add_ons" in now ? { was: was.add_ons, now: now.add_ons } : null;
  // Add-ons that changed are matched on their own; the row's other marks stay as they are.
  const changed = nested !== null && JSON.stringify(nested.was) !== JSON.stringify(nested.now);
  const marks = new Set([...had].filter((path) => !(changed && path.startsWith("add_ons/"))));
  const old = cells(was);
  cells(now).forEach((value, k) => {
    if (value !== old[k]) marks.add(ITEM_FIELDS[k][0]);
  });
  if (changed) {
    marks.add("add_ons");
    for (const path of listMarks(nested.was, nested.now, marksUnder(had, "add_ons"))) {
      marks.add(`add_ons/${path}`);
    }
  }
  return marks;
}

/** A replaced list's marks, relative to the list: each row's own, at its new place. A row that is
 * new, or may be either of two rows marked differently, is marked whole: rather a mark too many
 * than a reviewer's value read as the model's. */
function listMarks(
  before: readonly Row[],
  after: readonly Row[],
  had: ReadonlySet<string>,
): Set<string> {
  const marks = new Set<string>();
  matchRows(before, after).forEach((candidates, j) => {
    const found = candidates.map((i) => rowMarks(before[i], after[j], marksUnder(had, String(i))));
    const agreed =
      found.length > 0 &&
      found.every((row) => row.size === found[0].size && [...row].every((p) => found[0].has(p)));
    for (const path of agreed ? found[0] : [""]) marks.add(path === "" ? `${j}` : `${j}/${path}`);
  });
  return marks;
}

/**
 * The paths a reviewer changed, as the rows stand now: the edit log replayed in order. A cell's
 * edit marks its cell. A list replaced (rows added or removed) marks the list, and each earlier
 * mark follows its own row to its new place or goes with it (follow-up 974). The log doesn't say
 * which row was removed, so rows are matched by name and values: one that is new, renamed in the
 * same save or too alike another to tell is marked whole. What it can't show: a row removed and
 * another of the same name corrected, in one save, to the removed row's values.
 */
export function editedPaths(edits: readonly ReviewEdit[]): Set<string> {
  let marks = new Set<string>();
  for (const { field_path: path, old_value: before, new_value: after } of edits) {
    const lines = path === "line_items";
    marks.add(path);
    if (!lines && !/^line_items\/[0-9]+\/add_ons$/.test(path)) {
      // A whole line replaced (the API allows it, the form never does) with other add-ons.
      if (/^line_items\/[0-9]+$/.test(path)) {
        const count = (value: unknown) => toLineItem(value).add_ons.length;
        if (count(before) !== count(after)) marks.add(`${path}/add_ons`);
      }
      continue;
    }
    const rows = (value: unknown): Row[] =>
      lines ? (Array.isArray(value) ? value.map(toLineItem) : []) : toAddOns(value);
    const moved = listMarks(rows(before), rows(after), marksUnder(marks, path));
    marks = new Set([...marks].filter((p) => !p.startsWith(`${path}/`)));
    for (const p of moved) marks.add(`${path}/${p}`);
  }
  return marks;
}
