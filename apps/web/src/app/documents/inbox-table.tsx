"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useEffectEvent, useId, useRef, useState } from "react";

import { inputClass } from "@/components/controls";
import { StatusMark } from "@/components/status-mark";
import { Timestamp } from "@/components/timestamp";
import type { DocumentSummary } from "@/lib/api";
import { shortSha } from "@/lib/inbox";
import { isPlainKey, isTypingTarget } from "@/lib/keys";
import { POSITION_MARK, STAGE_STATUS_MARK, describeWaitingReason } from "@/lib/status";

/** The fields a row shows: the API's document, or a recorded snapshot's (the showcase). */
export type InboxRow = Pick<
  DocumentSummary,
  | "id"
  | "filename"
  | "sha256"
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
    links.current[next]?.focus();
  };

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
      <div className="flex items-baseline gap-2">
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
        <div className="overflow-x-auto rounded-panel border border-border bg-surface">
          <table className="w-full border-collapse text-left">
            <caption className="sr-only">{caption}</caption>
            <thead className="text-muted">
              <tr className="border-b border-border">
                <th scope="col" className="px-3 py-1.5 font-medium">
                  File
                </th>
                <th scope="col" className="px-3 py-1.5 font-medium">
                  Position
                </th>
                <th scope="col" className="px-3 py-1.5 font-medium">
                  Stage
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
                  <th scope="row" className="px-3 py-1.5 font-normal">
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
                      className="break-all"
                    >
                      {doc.filename}
                    </Link>
                  </th>
                  <td className="px-3 py-1.5">
                    <StatusMark
                      mark={
                        POSITION_MARK[doc.position] ?? {
                          symbol: "?",
                          label: doc.position,
                          tone: "muted",
                        }
                      }
                    />
                  </td>
                  <td className="px-3 py-1.5">
                    <StageCell doc={doc} />
                  </td>
                  <td className="px-3 py-1.5 whitespace-nowrap text-muted">
                    <Timestamp iso={doc.created_at} />
                  </td>
                  <td className="px-3 py-1.5 font-mono text-small text-muted">
                    {shortSha(doc.sha256)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <p className="text-small text-muted">
        <kbd>j</kbd> <kbd>k</kbd> move · <kbd>Enter</kbd> open · <kbd>/</kbd> find
        {appShortcuts ? (
          <>
            {" "}
            · <kbd>g</kbd> <kbd>r</kbd> review queue · <kbd>Ctrl K</kbd> commands
          </>
        ) : null}
      </p>
    </div>
  );
}
