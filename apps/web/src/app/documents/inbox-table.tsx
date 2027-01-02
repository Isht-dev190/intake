"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useEffectEvent, useId, useLayoutEffect, useRef, useState } from "react";

import { inputClass } from "@/components/controls";
import { StatusMark } from "@/components/status-mark";
import { Timestamp } from "@/components/timestamp";
import type { DocumentSummary } from "@/lib/api";
import { shortSha } from "@/lib/inbox";
import { isPlainKey, isTypingTarget, revealDelta } from "@/lib/keys";
import {
  POSITION_LABEL,
  STAGE_STATUS_MARK,
  describeWaitingReason,
} from "@/lib/status";

import { sourceLabel, stageDetail, statusWordMark } from "./status-word";

/** The fields a row shows: the API's document, or a recorded snapshot's (the showcase). */
export type InboxRow = Pick<
  DocumentSummary,
  | "id"
  | "source"
  | "filename"
  | "sha256"
  | "generation"
  | "status_label"
  | "position"
  | "stage_status"
  | "failed_stage"
  | "waiting_reason"
  | "resumes_after"
  | "created_at"
>;

/** Stage status, the failed stage and, while waiting, why. */
export function StageCell({ doc }: { doc: InboxRow }) {
  return (
    <span className="flex flex-col">
      <span>
        <StatusMark mark={STAGE_STATUS_MARK[doc.stage_status]} />
        {doc.failed_stage ? <span className="text-muted"> at {doc.failed_stage}</span> : null}
      </span>
      {doc.stage_status === "waiting" ? (
        <span className="text-small text-muted">
          {describeWaitingReason(doc.waiting_reason)}
          {doc.resumes_after ? (
            <>
              ; resumes after <Timestamp iso={doc.resumes_after} />
            </>
          ) : null}
        </span>
      ) : null}
    </span>
  );
}

/**
 * The single status word the API computes (U6), with the stage as detail: in the tooltip, for a
 * screen reader in the cell's text, and in full in the peek panel. Never colour alone.
 */
export function StatusCell({ doc }: { doc: InboxRow }) {
  const detail = stageDetail(doc);
  return (
    <span title={detail}>
      <StatusMark mark={statusWordMark(doc.status_label)} />
      <span className="sr-only">: {detail}</span>
    </span>
  );
}

/**
 * The selected row's details (U6: the stage lives here, not in a column of its own). Sticky at
 * the window's bottom, so the table scrolls under it: the row chosen with j/k is scrolled clear
 * of it (`revealDelta`, follow-up 521).
 */
function Peek({ doc, ref }: { doc: InboxRow | null; ref: React.Ref<HTMLElement> }) {
  return (
    <aside
      ref={ref}
      aria-label="Selected document"
      // With no row chosen it is only a hint: on a phone it doesn't stay over the Find field.
      className={`${doc === null ? "sm:sticky" : "sticky"} bottom-0 rounded-panel border border-border bg-surface px-3 py-2`}
    >
      {doc === null ? (
        <p className="text-small text-muted">
          No row chosen. Move with <kbd>j</kbd> and <kbd>k</kbd>, or Tab to a row, to see its stage
          here.
        </p>
      ) : (
        <dl className="flex flex-wrap gap-x-6 gap-y-1 text-small">
          <div className="flex min-w-0 gap-1">
            <dt className="text-muted">File</dt>
            <dd className="wrap-anywhere">{doc.filename}</dd>
          </div>
          <div className="flex gap-1">
            <dt className="text-muted">Status</dt>
            <dd>
              <StatusMark mark={statusWordMark(doc.status_label)} />
            </dd>
          </div>
          <div className="flex gap-1">
            <dt className="text-muted">Stage</dt>
            <dd>{stageDetail(doc)}</dd>
          </div>
          <div className="flex gap-1">
            <dt className="text-muted">Position</dt>
            <dd>{POSITION_LABEL[doc.position] ?? doc.position}</dd>
          </div>
          <div className="flex gap-1">
            <dt className="text-muted">Stage status</dt>
            <dd>
              <StageCell doc={doc} />
            </dd>
          </div>
          <div className="flex gap-1">
            <dt className="text-muted">Source</dt>
            <dd>{sourceLabel(doc.source)}</dd>
          </div>
          <div className="flex gap-1">
            <dt className="text-muted">Generation</dt>
            <dd className="tabular-nums">{doc.generation}</dd>
          </div>
        </dl>
      )}
    </aside>
  );
}

/**
 * The inbox table with its keyboard: j and k move between rows, Enter opens the row, "/"
 * finds on this page, Escape leaves the find box. Filenames are untrusted document data,
 * rendered as text only. `appShortcuts` lists the app-wide keys (the command palette's), which
 * the showcase doesn't have.
 */
export function InboxTable({
  docs,
  caption,
  appShortcuts = true,
}: {
  docs: InboxRow[];
  caption: string;
  appShortcuts?: boolean;
}) {
  const router = useRouter();
  const findId = useId();
  const findRef = useRef<HTMLInputElement>(null);
  const links = useRef<(HTMLAnchorElement | null)[]>([]);
  const peek = useRef<HTMLElement>(null);
  const [find, setFind] = useState("");
  const [active, setActive] = useState(-1);

  const needle = find.trim().toLowerCase();
  const rows =
    needle === ""
      ? docs
      : docs.filter(
          (d) => d.filename.toLowerCase().includes(needle) || d.sha256.startsWith(needle),
        );
  const current = Math.min(active, rows.length - 1);

  const moveTo = (index: number) => {
    if (rows.length === 0) return;
    const next = Math.max(0, Math.min(rows.length - 1, index));
    setActive(next);
    // The scroll is the layout effect's below: the browser's own would leave the row under the
    // peek panel.
    links.current[next]?.focus({ preventScroll: true });
  };

  // Keep the active row in view and clear of the sticky peek panel, after the panel has
  // rendered the row's details (its height changes with them). Runs for j/k and for Tab.
  useLayoutEffect(() => {
    const row = current >= 0 ? links.current[current]?.closest("tr") : null;
    if (!row) return;
    const panel = peek.current?.getBoundingClientRect();
    const bottom = panel ? Math.min(window.innerHeight, panel.top) : window.innerHeight;
    const delta = revealDelta(row.getBoundingClientRect(), { top: 0, bottom });
    if (delta !== 0) window.scrollBy({ top: delta });
  }, [current]);

  const onKeyDown = useEffectEvent((event: KeyboardEvent) => {
    if (!isPlainKey(event) || isTypingTarget(event.target)) return;
    if (document.querySelector("dialog[open]")) return;
    if (event.key === "j" || event.key === "k") {
      event.preventDefault();
      moveTo(current < 0 ? 0 : current + (event.key === "j" ? 1 : -1));
    } else if (event.key === "/") {
      event.preventDefault();
      findRef.current?.focus();
    } else if (event.key === "Enter" && event.target === document.body && current >= 0) {
      // A focused row link opens itself; this covers a row chosen and then focus lost.
      event.preventDefault();
      router.push(`/documents/${rows[current].id}`);
    }
  });

  useEffect(() => {
    const listener = (event: KeyboardEvent) => onKeyDown(event);
    window.addEventListener("keydown", listener);
    return () => window.removeEventListener("keydown", listener);
  }, []);

  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap items-baseline gap-2">
        <label htmlFor={findId} className="text-muted">
          Find on this page
        </label>
        <input
          ref={findRef}
          id={findId}
          type="search"
          value={find}
          onChange={(e) => {
            setFind(e.target.value);
            setActive(-1);
          }}
          onKeyDown={(e) => {
            if (e.key === "Escape") {
              if (find !== "") setFind("");
              else e.currentTarget.blur();
            } else if (e.key === "ArrowDown" || e.key === "Enter") {
              e.preventDefault();
              moveTo(0);
            }
          }}
          placeholder="filename or SHA-256 prefix"
          autoComplete="off"
          spellCheck={false}
          aria-describedby={`${findId}-hint`}
          className={inputClass}
        />
        <span id={`${findId}-hint`} className="text-small text-muted">
          Press <kbd>/</kbd> to focus
        </span>
      </div>

      {/* Always present, so each change to the find box is announced (a live region added
          with its text often isn't). */}
      <p role="status" className="sr-only">
        {needle === "" ? "" : `${rows.length} of ${docs.length} documents on this page match.`}
      </p>
      {rows.length === 0 ? (
        <p className="text-muted">No document on this page matches “{find.trim()}”.</p>
      ) : (
        <div className="relative overflow-x-auto rounded-panel border border-border bg-surface">
          <table className="w-full border-collapse text-left">
            <caption className="sr-only">{caption}</caption>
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
              {rows.map((doc, i) => (
                <tr
                  key={doc.id}
                  data-active={i === current ? "" : undefined}
                  className="border-b border-border align-top last:border-b-0 data-active:bg-selected"
                >
                  <th scope="row" className="min-w-48 px-3 py-1.5 font-normal">
                    {/* The active row is marked by a symbol too, not by its background alone. */}
                    <span aria-hidden="true" className="inline-block w-2 font-mono">
                      {i === current ? "›" : ""}
                    </span>{" "}
                    <Link
                      ref={(el) => {
                        links.current[i] = el;
                      }}
                      href={`/documents/${doc.id}`}
                      onFocus={() => setActive(i)}
                      className="wrap-anywhere"
                    >
                      {doc.filename}
                    </Link>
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
              ))}
            </tbody>
          </table>
        </div>
      )}

      {rows.length > 0 ? <Peek ref={peek} doc={current >= 0 ? rows[current] : null} /> : null}

      <p className="text-small text-muted">
        <kbd>j</kbd> <kbd>k</kbd> move · <kbd>Enter</kbd> open · <kbd>/</kbd> find
        {appShortcuts ? (
          <>
            {" "}
            · <kbd>g</kbd> <kbd>r</kbd> review queue · <kbd>g</kbd> <kbd>u</kbd> runs ·{" "}
            <kbd>Ctrl K</kbd> commands · <kbd>?</kbd> all keys
          </>
        ) : null}
      </p>
    </div>
  );
}
