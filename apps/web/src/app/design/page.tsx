import type { Metadata } from "next";
import { Suspense, type ReactNode } from "react";

import { StatusCell } from "@/app/documents/inbox-table";
import { STATUS_WORD_MARKS, sourceLabel } from "@/app/documents/status-word";
import {
  buttonClass,
  inputClass,
  primaryButtonClass,
  smallButtonClass,
} from "@/components/controls";
import { StatusMark } from "@/components/status-mark";
import { Timestamp } from "@/components/timestamp";
import { ApiError, listDocuments, type DocumentSummary } from "@/lib/api";
import { shortSha } from "@/lib/inbox";
import {
  DECISION_MARK,
  EDITED_MARK,
  FIELD_MARK,
  NOT_VALIDATED_MARK,
  POSITION_MARK,
  RULE_MARK,
  STAGE_STATUS_MARK,
  TASK_STATUS_MARK,
  type Mark,
} from "@/lib/status";

import { ComputedValue } from "./computed-value";

export const metadata: Metadata = { title: "Design · Intake" };

type Theme = "light" | "dark";

/** Class names are written out in full so Tailwind generates them (no string building). */
const COLOURS: { token: string; swatch: string; use: string }[] = [
  { token: "background", swatch: "bg-background", use: "Page background" },
  { token: "surface", swatch: "bg-surface", use: "Panels, tables, controls" },
  { token: "selected", swatch: "bg-selected", use: "Active row, highlighted option" },
  { token: "foreground", swatch: "bg-foreground", use: "Body text" },
  { token: "muted", swatch: "bg-muted", use: "Secondary text" },
  { token: "border", swatch: "bg-border", use: "Rules between rows, panel outlines (decorative)" },
  { token: "control-border", swatch: "bg-control-border", use: "Input and select outlines (3:1)" },
  { token: "focus", swatch: "bg-focus", use: "Focus ring" },
  { token: "ok", swatch: "bg-ok", use: "State: done, passing (with a word and symbol)" },
  { token: "warn", swatch: "bg-warn", use: "State: needs attention, waiting" },
  { token: "danger", swatch: "bg-danger", use: "State: failed, rejected" },
  { token: "backdrop", swatch: "bg-backdrop", use: "Behind a modal dialog" },
];

const SPACING: { step: string; bar: string }[] = [
  { step: "1", bar: "w-1" },
  { step: "2", bar: "w-2" },
  { step: "3", bar: "w-3" },
  { step: "4", bar: "w-4" },
  { step: "6", bar: "w-6" },
  { step: "8", bar: "w-8" },
  { step: "12", bar: "w-12" },
  { step: "16", bar: "w-16" },
];

const TYPE: { token: string; className: string }[] = [
  { token: "text-title", className: "text-title font-semibold tracking-tight" },
  { token: "text-heading", className: "text-heading font-semibold" },
  { token: "text-body", className: "text-body" },
  { token: "text-small", className: "text-small" },
];

const RADII: { token: string; className: string }[] = [
  { token: "rounded-control", className: "rounded-control" },
  { token: "rounded-panel", className: "rounded-panel" },
];

const MARK_GROUPS: { name: string; marks: readonly Mark[] }[] = [
  { name: "Status word (inbox)", marks: STATUS_WORD_MARKS },
  { name: "Position", marks: Object.values(POSITION_MARK) },
  { name: "Stage status", marks: Object.values(STAGE_STATUS_MARK) },
  { name: "Field", marks: [...Object.values(FIELD_MARK), NOT_VALIDATED_MARK, EDITED_MARK] },
  { name: "Rule", marks: Object.values(RULE_MARK) },
  { name: "Validation decision", marks: Object.values(DECISION_MARK) },
  { name: "Review task", marks: Object.values(TASK_STATUS_MARK) },
];

/**
 * The same content in a forced-light and a forced-dark panel, side by side, or one above the
 * other (`stacked`) for content as wide as the page, such as a table row (follow-up 332: at
 * half width the row's File cell wrapped every few characters and its SHA-256 was clipped).
 */
function BothThemes({
  children,
  stacked = false,
}: {
  children: (theme: Theme) => ReactNode;
  stacked?: boolean;
}) {
  return (
    <div className={stacked ? "grid grid-cols-1 gap-4" : "grid grid-cols-1 gap-4 lg:grid-cols-2"}>
      {(["light", "dark"] as const).map((theme) => (
        <div
          key={theme}
          data-theme={theme}
          className="flex flex-col gap-3 rounded-panel border border-border bg-background p-4 text-foreground"
        >
          <p className="text-small text-muted">{theme === "light" ? "Light" : "Dark"}</p>
          {children(theme)}
        </div>
      ))}
    </div>
  );
}

function Section({ id, title, children }: { id: string; title: string; children: ReactNode }) {
  return (
    <section aria-labelledby={`${id}-heading`} className="flex flex-col gap-3">
      <h2 id={`${id}-heading`} className="text-heading font-semibold">
        {title}
      </h2>
      {children}
    </section>
  );
}

export default function DesignPage() {
  return (
    <main className="mx-auto flex w-full max-w-content flex-col gap-8 px-6 py-8">
      <div className="flex flex-col gap-1">
        <h1 className="text-title font-semibold tracking-tight">Design tokens and components</h1>
        <p className="text-muted">
          Everything here is rendered live from <code>src/app/globals.css</code>, the one tokens
          file; values are read from the browser, not restated. The colours are placeholders
          until the warm-monochrome set (D30) is chosen.
        </p>
      </div>

      <Section id="colour" title="Colour">
        <BothThemes>
          {() => (
            <ul className="flex flex-col gap-2">
              {COLOURS.map((c) => (
                <li key={c.token} className="grid grid-cols-[max-content_1fr] items-center gap-3">
                  <span
                    aria-hidden="true"
                    className={`block h-6 w-10 rounded-control border border-border ${c.swatch}`}
                  />
                  <span className="flex flex-col">
                    <span>
                      <code className="font-mono">--{c.token}</code>{" "}
                      <span className="text-muted">{c.use}</span>
                    </span>
                    <span className="flex gap-1">
                      <span aria-hidden="true" className={`hidden ${c.swatch}`} />
                      <ComputedValue property="backgroundColor" />
                    </span>
                  </span>
                </li>
              ))}
            </ul>
          )}
        </BothThemes>
      </Section>

      <Section id="spacing" title="Spacing">
        <p className="text-muted">
          One step of the scale is <code>--spacing</code>; <code>p-2</code> is two steps.
        </p>
        <ul className="flex flex-col gap-1">
          {SPACING.map((s) => (
            <li key={s.step} className="grid grid-cols-[max-content_max-content_1fr] items-center gap-3">
              <code className="w-8 font-mono">{s.step}</code>
              <span aria-hidden="true" className={`block h-3 bg-foreground ${s.bar}`} />
              <ComputedValue property="width" />
            </li>
          ))}
        </ul>
      </Section>

      <Section id="type" title="Type">
        <ul className="flex flex-col gap-3">
          {TYPE.map((t) => (
            <li key={t.token} className="flex flex-col">
              <code className="font-mono text-small text-muted">{t.token}</code>
              <span className="flex flex-wrap items-baseline gap-3">
                <span className={t.className}>Documents in, validated data out.</span>
                <ComputedValue property="fontSize" />
              </span>
            </li>
          ))}
        </ul>
      </Section>

      <Section id="radius" title="Radius">
        <ul className="flex flex-wrap gap-6">
          {RADII.map((r) => (
            <li key={r.token} className="flex items-center gap-3">
              <span
                aria-hidden="true"
                className={`block h-10 w-16 border border-border bg-surface ${r.className}`}
              />
              <ComputedValue property="borderRadius" />
              <code className="font-mono">{r.token}</code>
            </li>
          ))}
        </ul>
      </Section>

      <Section id="status" title="StatusMark">
        <p className="text-muted">
          Every state is a symbol and a word; the colour only reinforces them.
        </p>
        <BothThemes>
          {() => (
            <dl className="grid grid-cols-[max-content_1fr] gap-x-6 gap-y-2">
              {MARK_GROUPS.map((group) => (
                <div key={group.name} className="contents">
                  <dt className="text-muted">{group.name}</dt>
                  <dd className="flex flex-wrap gap-x-4 gap-y-1">
                    {group.marks.map((mark) => (
                      <StatusMark key={mark.label} mark={mark} />
                    ))}
                  </dd>
                </div>
              ))}
            </dl>
          )}
        </BothThemes>
      </Section>

      <Section id="controls" title="Timestamp, buttons and inputs">
        <BothThemes>
          {(theme) => (
            <div className="flex flex-col gap-3">
              <p className="text-muted">
                Timestamps appear in the table row below, from a real document.
              </p>
              <div className="flex flex-wrap items-center gap-2">
                <button type="button" className={primaryButtonClass}>
                  Primary
                </button>
                <button type="button" className={buttonClass}>
                  Secondary
                </button>
                <button type="button" className={buttonClass} disabled>
                  Disabled
                </button>
                <button type="button" className={smallButtonClass}>
                  Small
                </button>
              </div>
              <div className="flex flex-wrap items-end gap-3">
                <label className="flex flex-col gap-1">
                  <span className="text-small text-muted">Text input</span>
                  <input
                    id={`design-${theme}-input`}
                    type="text"
                    placeholder="Placeholder"
                    className={inputClass}
                  />
                </label>
                <label className="flex flex-col gap-1">
                  <span className="text-small text-muted">Select</span>
                  <select className={inputClass} defaultValue="needs_review">
                    <option value="received">Received</option>
                    <option value="needs_review">Needs review</option>
                  </select>
                </label>
              </div>
            </div>
          )}
        </BothThemes>
      </Section>

      <Section id="row" title="Table row">
        <p className="text-muted">
          The newest document from the API, rendered as the inbox renders it (CLAUDE.md §9: no
          invented rows). The second row is the same document, styled as the active row.
        </p>
        <Suspense fallback={<p className="text-muted">Loading the newest document…</p>}>
          <LiveRow />
        </Suspense>
      </Section>
    </main>
  );
}

function RowCells({ doc, active }: { doc: DocumentSummary; active: boolean }) {
  return (
    <tr
      data-active={active ? "" : undefined}
      className={active ? "bg-selected align-top" : "border-b border-border align-top"}
    >
      <th scope="row" className="min-w-48 px-3 py-1.5 font-normal">
        <span aria-hidden="true" className="inline-block w-2 font-mono">
          {active ? "›" : ""}
        </span>{" "}
        <span className="wrap-anywhere">{doc.filename}</span>
        {active ? <span className="text-muted"> (active row)</span> : null}
      </th>
      <td className="px-3 py-1.5">
        <StatusCell doc={doc} />
      </td>
      <td className="px-3 py-1.5 whitespace-nowrap">{sourceLabel(doc.source)}</td>
      <td className="px-3 py-1.5 whitespace-nowrap text-muted">
        <Timestamp iso={doc.created_at} />
      </td>
      <td className="px-3 py-1.5 font-mono text-small whitespace-nowrap text-muted">
        {shortSha(doc.sha256)}
      </td>
    </tr>
  );
}

/** The newest real document, or a plain state when there is none or the API is down. */
async function LiveRow() {
  let doc: DocumentSummary | undefined;
  try {
    doc = (await listDocuments(undefined, 1)).items[0];
  } catch (error) {
    if (!(error instanceof ApiError)) throw error;
    return (
      <p role="status" className="text-muted">
        <span aria-hidden="true">✗ </span>
        The API is not reachable, so no row is shown. Start it and reload.
      </p>
    );
  }
  if (doc === undefined) {
    return (
      <p role="status" className="text-muted">
        No documents yet. Upload one and the newest is shown here.
      </p>
    );
  }
  const row = doc;
  return (
    <BothThemes stacked>
      {() => (
        <div className="relative overflow-x-auto rounded-panel border border-border bg-surface">
          <table className="w-full border-collapse text-left">
            <caption className="sr-only">The newest document, as an inbox row</caption>
            <thead className="text-muted">
              <tr className="border-b border-border">
                <th scope="col" className="px-3 py-1.5 font-medium">
                  File
                </th>
                <th scope="col" className="px-3 py-1.5 font-medium">
                  Status
                </th>
                <th scope="col" className="px-3 py-1.5 font-medium">
                  Source
                </th>
                <th scope="col" className="px-3 py-1.5 font-medium">
                  Received
                </th>
                <th scope="col" className="px-3 py-1.5 font-medium">
                  SHA-256
                </th>
              </tr>
            </thead>
            <tbody>
              <RowCells doc={row} active={false} />
              <RowCells doc={row} active />
            </tbody>
          </table>
        </div>
      )}
    </BothThemes>
  );
}
