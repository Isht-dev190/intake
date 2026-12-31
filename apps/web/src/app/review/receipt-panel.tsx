"use client";

import { Fragment, type Ref } from "react";

import { buttonClass, panelInputClass } from "@/components/controls";
import { StatusMark } from "@/components/status-mark";
import type { Validation } from "@/lib/api";
import {
  HEADER_FIELDS,
  ITEM_FIELDS,
  addOnEditPath,
  addOnVerdictPath,
  addOnsEditPath,
  editPath,
  verdictPath,
  type ItemField,
  type Receipt,
} from "@/lib/receipt";
import type { FieldProblem } from "@/lib/review";
import { EDITED_MARK, FIELD_MARK, NOT_VALIDATED_MARK, type Mark } from "@/lib/status";

import {
  ADD_LINE_ID,
  EMPTY_ADD_ON,
  EMPTY_ITEM,
  addAddOnId,
  addOnRef,
  itemRef,
  refEditPath,
  removeId,
  withAddOn,
  withItem,
  type Draft,
  type FieldRef,
  type RowRef,
} from "./draft";
import { flaggedFirst } from "./field-order";

/** The toggle that outlines a field's lines on the page image; pressed while it is shown. In a
 * line item's cell (`wrap`) its label may take two lines, so all five columns fit the panel. */
function ShowOnPage({
  field,
  selected,
  onSelect,
  disabled,
  wrap = false,
}: {
  field: FieldRef;
  selected: FieldRef | null;
  onSelect: (ref: FieldRef | null) => void;
  disabled: boolean;
  wrap?: boolean;
}) {
  const pressed = selected !== null && refEditPath(selected) === refEditPath(field);
  return (
    <button
      type="button"
      aria-pressed={pressed}
      disabled={disabled}
      onClick={() => onSelect(pressed ? null : field)}
      className={`${buttonClass} text-small ${wrap ? "text-left" : "whitespace-nowrap"}`}
    >
      <span className="whitespace-nowrap">
        <span aria-hidden="true">{pressed ? "■ " : "□ "}</span>
        Show
      </span>{" "}
      <span className="whitespace-nowrap">on page</span>
      <span className="sr-only">: {field.label}</span>
    </button>
  );
}

type Props = {
  receipt: Receipt;
  validation: Validation | null;
  // Edit paths a reviewer changed in this task, as the rows stand now (`draft.editedPaths`):
  // `total`, `line_items/0/add_ons`, `line_items`.
  editedPaths: ReadonlySet<string>;
  // Per-line validation marks line up only while the line list is the extraction's.
  linesMatchExtraction: boolean;
  draft: Draft | null;
  onDraft: (draft: Draft) => void;
  // Removes a row with its problems, and moves the keyboard focus to the next one.
  onRemove: (row: RowRef) => void;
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
    // Broken only between words: an amount split over two lines reads as another amount.
    <span className="block max-w-md font-mono whitespace-pre-wrap break-words">{value}</span>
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

/** Narrowest inputs that show a usual value, so the table fits the panel with its buttons. */
const CELL_WIDTH: Record<ItemField, string> = {
  name: "min-w-20",
  quantity: "min-w-14",
  unit_price: "min-w-20",
  price: "min-w-20",
};

/** One editable cell of the line-item table: a line's or an add-on's, with its problems. */
function CellInput({
  id,
  field,
  value,
  problems,
  disabled,
  onSelect,
  onChange,
}: {
  id: string;
  field: FieldRef;
  value: string;
  problems: readonly FieldProblem[];
  disabled: boolean;
  onSelect: (ref: FieldRef) => void;
  onChange: (value: string) => void;
}) {
  return (
    <span className="flex flex-col gap-1">
      <label htmlFor={id} className="sr-only">
        {field.label}
      </label>
      <input
        id={id}
        value={value}
        disabled={disabled}
        aria-invalid={problems.length > 0 || undefined}
        aria-describedby={problems.length > 0 ? `${id}-problem` : undefined}
        onFocus={() => onSelect(field)}
        onChange={(e) => onChange(e.target.value)}
        size={1} // the column's share sets the width, not the browser's 20 characters
        className={`w-full font-mono ${field.kind === "header" ? "" : CELL_WIDTH[field.key]} ${panelInputClass}`}
      />
      <Problems id={`${id}-problem`} problems={problems} />
    </span>
  );
}

/** One read-only cell of the line-item table: a line's or an add-on's. */
function CellValue({
  field,
  value,
  marks,
  selected,
  disabled,
  onSelect,
}: {
  field: FieldRef;
  value: string | null;
  marks: Mark[];
  selected: FieldRef | null;
  disabled: boolean;
  onSelect: (ref: FieldRef | null) => void;
}) {
  return (
    <span className="flex flex-col items-start gap-1">
      <Value value={value} />
      {marks.length > 0 ? <Marks marks={marks} /> : null}
      {value !== null ? (
        <ShowOnPage wrap field={field} selected={selected} onSelect={onSelect} disabled={disabled} />
      ) : null}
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
  onRemove,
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
  const showLineMarks = linesMatchExtraction && !listEdited;
  // Lines whose add-on list was replaced: the extraction's marks no longer line up there.
  const addOnsEdited = (line: number) => editedPaths.has(addOnsEditPath(line));
  const addOnsEditedLines = showLineMarks
    ? rows.flatMap((_, i) => (addOnsEdited(i) ? [i + 1] : []))
    : [];
  // Tighter while editing, so five columns of inputs and the row's buttons fit the panel.
  const cell = draft ? "px-2 py-2" : "px-3 py-2";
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
        {!showLineMarks ? (
          <p className="text-small text-muted">
            <StatusMark mark={EDITED_MARK} />: the line list was changed in review, so per-line
            validation marks are hidden: they refer to the extraction’s lines.
          </p>
        ) : null}
        {addOnsEditedLines.length > 0 ? (
          <p className="text-small text-muted">
            <StatusMark mark={EDITED_MARK} />: add-ons were added or removed in review under line{" "}
            {addOnsEditedLines.join(", ")}, so their validation marks are hidden: they refer to the
            extraction’s add-ons.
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
                  <th scope="col" className={`${cell} text-right font-medium`}>
                    <span aria-hidden="true">#</span>
                    <span className="sr-only">Line</span>
                  </th>
                  {ITEM_FIELDS.map(([key, label]) => (
                    <th
                      key={key}
                      scope="col"
                      // While editing, a name gets the width the other inputs don't need.
                      className={`${cell} font-medium ${draft && key === "name" ? "w-full" : ""}`}
                    >
                      {label}
                    </th>
                  ))}
                  {draft ? (
                    <th scope="col" className={`${cell} font-medium`}>
                      <span className="sr-only">Actions</span>
                    </th>
                  ) : null}
                </tr>
              </thead>
              <tbody>
                {rows.map((row, i) => (
                  <Fragment key={i}>
                  <tr className="border-b border-border align-top last:border-b-0">
                    <th scope="row" className={`${cell} text-right font-normal tabular-nums`}>
                      {i + 1}
                    </th>
                    {ITEM_FIELDS.map(([key]) => {
                      const path = editPath(key, i);
                      const field = itemRef(key, i);
                      const marks: Mark[] = [];
                      if (showLineMarks) marks.push(fieldMark(verdictPath(key, i)));
                      if (editedPaths.has(path) || editedPaths.has(`line_items/${i}`)) {
                        marks.push(EDITED_MARK);
                      }
                      return (
                        <td key={key} className={cell}>
                          {draft ? (
                            <CellInput
                              id={`line-${i}-${key}`}
                              field={field}
                              value={draft.items[i][key]}
                              problems={problemsAt(path)}
                              disabled={disabled}
                              onSelect={onSelect}
                              onChange={(value) => onDraft(withItem(draft, i, { [key]: value }))}
                            />
                          ) : (
                            <CellValue
                              field={field}
                              value={receipt.line_items[i][key]}
                              marks={marks}
                              selected={selected}
                              disabled={disabled}
                              onSelect={onSelect}
                            />
                          )}
                        </td>
                      );
                    })}
                    {draft ? (
                      <td className={cell}>
                        <span className="flex flex-col items-start gap-1">
                          <button
                            id={removeId({ line: i })}
                            type="button"
                            disabled={disabled}
                            onClick={() => onRemove({ line: i })}
                            className={`${buttonClass} whitespace-nowrap`}
                          >
                            Remove<span className="sr-only"> line {i + 1}</span>
                          </button>
                          <button
                            id={addAddOnId(i)}
                            type="button"
                            disabled={disabled}
                            onClick={() =>
                              onDraft(
                                withItem(draft, i, {
                                  add_ons: [...draft.items[i].add_ons, EMPTY_ADD_ON],
                                }),
                              )
                            }
                            className={`${buttonClass} whitespace-nowrap`}
                          >
                            Add add-on<span className="sr-only"> to line {i + 1}</span>
                          </button>
                        </span>
                      </td>
                    ) : null}
                  </tr>
                  {row.add_ons.map((_, j) => (
                    <tr
                      key={`${i}-${j}`}
                      className="border-b border-border align-top text-small last:border-b-0"
                    >
                      <th scope="row" className={`${cell} text-right font-normal text-muted`}>
                        <span aria-hidden="true">↳</span>
                        <span className="sr-only">
                          Line {i + 1} add-on {j + 1}
                        </span>
                      </th>
                      {ITEM_FIELDS.map(([key]) => {
                        // An add-on has no unit price (receipt-v3).
                        if (key === "unit_price") return <td key={key} className={cell} />;
                        const path = addOnEditPath(i, j, key);
                        const field = addOnRef(key, i, j);
                        const marks: Mark[] = [];
                        if (showLineMarks && !addOnsEdited(i)) {
                          marks.push(fieldMark(addOnVerdictPath(i, j, key)));
                        }
                        if (
                          editedPaths.has(path) ||
                          editedPaths.has(`${addOnsEditPath(i)}/${j}`) ||
                          editedPaths.has(`line_items/${i}`)
                        ) {
                          marks.push(EDITED_MARK);
                        }
                        return (
                          <td key={key} className={key === "name" ? `${cell} pl-6` : cell}>
                            {draft ? (
                              <CellInput
                                id={`line-${i}-add-on-${j}-${key}`}
                                field={field}
                                value={draft.items[i].add_ons[j][key]}
                                problems={problemsAt(path)}
                                disabled={disabled}
                                onSelect={onSelect}
                                onChange={(value) =>
                                  onDraft(withAddOn(draft, i, j, { [key]: value }))
                                }
                              />
                            ) : (
                              <CellValue
                                field={field}
                                value={receipt.line_items[i].add_ons[j][key]}
                                marks={marks}
                                selected={selected}
                                disabled={disabled}
                                onSelect={onSelect}
                              />
                            )}
                          </td>
                        );
                      })}
                      {draft ? (
                        <td className={cell}>
                          <button
                            id={removeId({ line: i, index: j })}
                            type="button"
                            disabled={disabled}
                            onClick={() => onRemove({ line: i, index: j })}
                            className={`${buttonClass} whitespace-nowrap`}
                          >
                            Remove
                            <span className="sr-only">
                              {" "}
                              line {i + 1} add-on {j + 1}
                            </span>
                          </button>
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
              id={ADD_LINE_ID}
              type="button"
              disabled={disabled}
              onClick={() =>
                onDraft({ ...draft, items: [...draft.items, EMPTY_ITEM] })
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
