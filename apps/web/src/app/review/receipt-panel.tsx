"use client";

import { Fragment, type Ref } from "react";

import { buttonClass, panelInputClass } from "@/components/controls";
import { StatusMark } from "@/components/status-mark";
import type { Validation } from "@/lib/api";
import {
  HEADER_FIELDS,
  ITEM_FIELDS,
  addOnVerdictPath,
  editPath,
  verdictPath,
  type AddOn,
  type HeaderField,
  type ItemField,
  type LineItem,
  type Receipt,
} from "@/lib/receipt";
import type { FieldProblem } from "@/lib/review";
import { EDITED_MARK, FIELD_MARK, NOT_VALIDATED_MARK, type Mark } from "@/lib/status";

import { flaggedFirst } from "./field-order";

/** Field values while editing, as typed. An empty input means "not printed" (null). An item's
 * add-ons (receipt-v3) ride along unchanged: they are shown but not yet editable here, so a
 * line list replaced in review keeps them with their item. */
export type DraftItem = Record<ItemField, string> & { add_ons: AddOn[] };
export type Draft = { header: Record<HeaderField, string>; items: DraftItem[] };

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
      add_ons: item.add_ons,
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
    add_ons: item.add_ons,
  }));
}

export function draftHeader(draft: Draft, key: HeaderField): string | null {
  return stored(draft.header[key]);
}

/** A field the reviewer asked to see on the page image (follow-up 299): a header field or one line's cell. */
export type FieldRef =
  | { kind: "header"; key: HeaderField; label: string }
  | { kind: "item"; key: ItemField; line: number; label: string };

/** The ref's value as the panel shows it now: the draft while editing, else the receipt. */
export function refValue(ref: FieldRef, receipt: Receipt, draft: Draft | null): string | null {
  if (ref.kind === "header") return draft ? draftHeader(draft, ref.key) : receipt[ref.key];
  const rows = draft ? draftItems(draft) : receipt.line_items;
  return rows[ref.line]?.[ref.key] ?? null;
}

function sameRef(a: FieldRef | null, b: FieldRef): boolean {
  if (a === null || a.kind !== b.kind || a.key !== b.key) return false;
  return a.kind === "header" || (b.kind === "item" && a.line === b.line);
}

/** The toggle that outlines a field's lines on the page image; pressed while it is shown. */
function ShowOnPage({
  field,
  selected,
  onSelect,
  disabled,
}: {
  field: FieldRef;
  selected: FieldRef | null;
  onSelect: (ref: FieldRef | null) => void;
  disabled: boolean;
}) {
  const pressed = sameRef(selected, field);
  return (
    <button
      type="button"
      aria-pressed={pressed}
      disabled={disabled}
      onClick={() => onSelect(pressed ? null : field)}
      className={`${buttonClass} whitespace-nowrap text-small`}
    >
      <span aria-hidden="true">{pressed ? "■ " : "□ "}</span>
      Show on page<span className="sr-only">: {field.label}</span>
    </button>
  );
}

type Props = {
  receipt: Receipt;
  validation: Validation | null;
  // Edit paths a reviewer changed in this task (`total`, `line_items/0/price`, `line_items`).
  editedPaths: ReadonlySet<string>;
  // Per-line validation marks line up only while the line list is the extraction's.
  linesMatchExtraction: boolean;
  draft: Draft | null;
  onDraft: (draft: Draft) => void;
  problems: readonly FieldProblem[];
  firstInput: Ref<HTMLInputElement>;
  disabled: boolean;
  // The field outlined on the page image, and how to change it (follow-up 299).
  selected: FieldRef | null;
  onSelect: (ref: FieldRef | null) => void;
};

function Value({ value }: { value: string | null }) {
  return value === null ? (
    <span className="text-muted italic">not printed</span>
  ) : (
    <span className="font-mono whitespace-pre-wrap break-all">{value}</span>
  );
}

function Problems({ id, problems }: { id: string; problems: readonly FieldProblem[] }) {
  if (problems.length === 0) return null;
  return (
    <span id={id} className="text-small text-danger">
      <span aria-hidden="true">✗ </span>
      {problems.map((p) => p.message).join("; ")}
    </span>
  );
}

function Marks({ marks }: { marks: Mark[] }) {
  return (
    <span className="flex flex-wrap gap-x-3 text-small">
      {marks.map((mark) => (
        <StatusMark key={mark.label} mark={mark} />
      ))}
    </span>
  );
}

export function ReceiptPanel({
  receipt,
  validation,
  editedPaths,
  linesMatchExtraction,
  draft,
  onDraft,
  problems,
  firstInput,
  disabled,
  selected,
  onSelect,
}: Props) {
  const fieldMark = (path: string): Mark => {
    const state = validation?.verdict.fields[path];
    return state ? FIELD_MARK[state] : NOT_VALIDATED_MARK;
  };
  const problemsAt = (path: string) => problems.filter((p) => p.path === path);
  const listEdited = editedPaths.has("line_items");
  const rows = draft ? draft.items : receipt.line_items;
  // U5: flagged fields first (Check, Absent, Trusted), from the verdict, so the order holds
  // while editing. Line items stay in printed order: their numbers are the receipt's lines.
  const headerFields = flaggedFirst(HEADER_FIELDS, ([key]) => validation?.verdict.fields[verdictPath(key)]);

  return (
    <div className="flex flex-col gap-4">
      {validation ? (
        <p className="text-small text-muted">Flagged fields first: Check, then Absent, then Trusted.</p>
      ) : null}
      <div className="relative overflow-x-auto rounded-panel border border-border bg-surface">
        <table className="w-full border-collapse text-left align-top">
          <caption className="sr-only">
            Receipt fields with their validation state, flagged first: Check, then Absent, then
            Trusted
          </caption>
          <thead className="text-muted">
            <tr className="border-b border-border">
              <th scope="col" className="px-3 py-2 font-medium">
                Field
              </th>
              <th scope="col" className="px-3 py-2 font-medium">
                Value
              </th>
              <th scope="col" className="px-3 py-2 font-medium">
                State
              </th>
            </tr>
          </thead>
          <tbody>
            {headerFields.map(([key, label], index) => {
              const path = editPath(key);
              const id = `field-${key}`;
              const here = problemsAt(path);
              const marks = [fieldMark(verdictPath(key))];
              if (editedPaths.has(path)) marks.push(EDITED_MARK);
              return (
                <tr key={key} className="border-b border-border align-top last:border-b-0">
                  <th scope="row" className="px-3 py-2 font-normal text-muted">
                    {draft ? <label htmlFor={id}>{label}</label> : label}
                  </th>
                  <td className="px-3 py-2">
                    {draft ? (
                      <span className="flex flex-col gap-1">
                        <input
                          id={id}
                          ref={index === 0 ? firstInput : undefined}
                          value={draft.header[key]}
                          disabled={disabled}
                          aria-invalid={here.length > 0 || undefined}
                          aria-describedby={here.length > 0 ? `${id}-problem` : undefined}
                          onFocus={() => onSelect({ kind: "header", key, label })}
                          onChange={(e) =>
                            onDraft({ ...draft, header: { ...draft.header, [key]: e.target.value } })
                          }
                          className={`w-full font-mono ${panelInputClass}`}
                        />
                        <Problems id={`${id}-problem`} problems={here} />
                      </span>
                    ) : (
                      <span className="flex flex-wrap items-baseline justify-between gap-2">
                        <Value value={receipt[key]} />
                        {receipt[key] !== null ? (
                          <ShowOnPage
                            field={{ kind: "header", key, label }}
                            selected={selected}
                            onSelect={onSelect}
                            disabled={disabled}
                          />
                        ) : null}
                      </span>
                    )}
                  </td>
                  <td className="px-3 py-2">
                    <Marks marks={marks} />
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      <div className="flex flex-col gap-2">
        <h3 className="font-semibold">Line items</h3>
        {listEdited || !linesMatchExtraction ? (
          <p className="text-small text-muted">
            <StatusMark mark={EDITED_MARK} /> The line list was changed in review, so per-line
            validation marks are hidden: they refer to the extraction’s lines.
          </p>
        ) : null}
        {rows.length === 0 ? (
          <p className="text-muted">
            {draft ? "No line items. Add one below." : "The receipt lists no line items."}
          </p>
        ) : (
          <div className="relative overflow-x-auto rounded-panel border border-border bg-surface">
            <table className="w-full border-collapse text-left align-top">
              <caption className="sr-only">Line items, in printed order</caption>
              <thead className="text-muted">
                <tr className="border-b border-border">
                  <th scope="col" className="px-3 py-2 text-right font-medium">
                    <span aria-hidden="true">#</span>
                    <span className="sr-only">Line</span>
                  </th>
                  {ITEM_FIELDS.map(([key, label]) => (
                    <th key={key} scope="col" className="px-3 py-2 font-medium">
                      {label}
                    </th>
                  ))}
                  {draft ? (
                    <th scope="col" className="px-3 py-2 font-medium">
                      <span className="sr-only">Remove</span>
                    </th>
                  ) : null}
                </tr>
              </thead>
              <tbody>
                {rows.map((row, i) => (
                  <Fragment key={i}>
                  <tr className="border-b border-border align-top last:border-b-0">
                    <th scope="row" className="px-3 py-2 text-right font-normal tabular-nums">
                      {i + 1}
                    </th>
                    {ITEM_FIELDS.map(([key, label]) => {
                      const path = editPath(key, i);
                      const id = `line-${i}-${key}`;
                      const here = problemsAt(path);
                      const marks: Mark[] = [];
                      if (linesMatchExtraction && !listEdited) {
                        marks.push(fieldMark(verdictPath(key, i)));
                      }
                      if (editedPaths.has(path) || editedPaths.has(`line_items/${i}`)) {
                        marks.push(EDITED_MARK);
                      }
                      return (
                        <td key={key} className="px-3 py-2">
                          {draft ? (
                            <span className="flex flex-col gap-1">
                              <label htmlFor={id} className="sr-only">
                                Line {i + 1} {label.toLowerCase()}
                              </label>
                              <input
                                id={id}
                                value={draft.items[i][key]}
                                disabled={disabled}
                                aria-invalid={here.length > 0 || undefined}
                                aria-describedby={here.length > 0 ? `${id}-problem` : undefined}
                                onFocus={() =>
                                  onSelect({ kind: "item", key, line: i, label: `Line ${i + 1} ${label.toLowerCase()}` })
                                }
                                onChange={(e) =>
                                  onDraft({
                                    ...draft,
                                    items: draft.items.map((row, j) =>
                                      j === i ? { ...row, [key]: e.target.value } : row,
                                    ),
                                  })
                                }
                                className={`w-full min-w-24 font-mono ${panelInputClass}`}
                              />
                              <Problems id={`${id}-problem`} problems={here} />
                            </span>
                          ) : (
                            <span className="flex flex-col items-start gap-1">
                              <Value value={receipt.line_items[i][key]} />
                              {marks.length > 0 ? <Marks marks={marks} /> : null}
                              {receipt.line_items[i][key] !== null ? (
                                <ShowOnPage
                                  field={{ kind: "item", key, line: i, label: `Line ${i + 1} ${label.toLowerCase()}` }}
                                  selected={selected}
                                  onSelect={onSelect}
                                  disabled={disabled}
                                />
                              ) : null}
                            </span>
                          )}
                        </td>
                      );
                    })}
                    {draft ? (
                      <td className="px-3 py-2">
                        <button
                          type="button"
                          disabled={disabled}
                          onClick={() =>
                            onDraft({ ...draft, items: draft.items.filter((_, j) => j !== i) })
                          }
                          className={`${buttonClass} whitespace-nowrap`}
                        >
                          Remove<span className="sr-only"> line {i + 1}</span>
                        </button>
                      </td>
                    ) : null}
                  </tr>
                  {row.add_ons.map((addOn, j) => (
                    <tr
                      key={`${i}-${j}`}
                      className="border-b border-border align-top text-small last:border-b-0"
                    >
                      <th scope="row" className="px-3 py-2 text-right font-normal text-muted">
                        <span aria-hidden="true">↳</span>
                        <span className="sr-only">
                          Line {i + 1} add-on {j + 1}
                        </span>
                      </th>
                      {ITEM_FIELDS.map(([key]) =>
                        key === "unit_price" ? (
                          <td key={key} className="px-3 py-2" />
                        ) : (
                          <td key={key} className={key === "name" ? "py-2 pr-3 pl-6" : "px-3 py-2"}>
                            <span className="flex flex-col items-start gap-1">
                              <Value value={addOn[key]} />
                              {linesMatchExtraction && !listEdited ? (
                                <Marks marks={[fieldMark(addOnVerdictPath(i, j, key))]} />
                              ) : null}
                            </span>
                          </td>
                        ),
                      )}
                      {draft ? (
                        <td className="px-3 py-2 text-muted">
                          {j === 0 ? "Add-ons can’t be edited here yet" : null}
                        </td>
                      ) : null}
                    </tr>
                  ))}
                  </Fragment>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {draft ? (
          <div>
            <button
              type="button"
              disabled={disabled}
              onClick={() =>
                onDraft({
                  ...draft,
                  items: [
                    ...draft.items,
                    { name: "", quantity: "", unit_price: "", price: "", add_ons: [] },
                  ],
                })
              }
              className={buttonClass}
            >
              Add line item
            </button>
          </div>
        ) : null}
      </div>
    </div>
  );
}
