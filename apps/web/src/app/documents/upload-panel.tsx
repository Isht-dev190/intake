"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useId, useRef, useState, useSyncExternalStore, type DragEvent } from "react";

import { buttonClass, smallButtonClass } from "@/components/controls";
import { SignInAgain } from "@/components/sign-in-again";
import { StatusMark } from "@/components/status-mark";
import type { Mark } from "@/lib/status";
import {
  ACCEPT,
  ACCEPTED_WORDS,
  formatBytes,
  holdsUnsentWork,
  isFinished,
  type UploadItem,
} from "@/lib/upload";
import { uploadStore } from "@/lib/upload-store";

import { statusWordMark } from "./status-word";

function stateMark(item: UploadItem): Mark {
  switch (item.state) {
    case "checking":
      return { symbol: "…", label: "Checking", tone: "muted" };
    case "queued":
      return { symbol: "○", label: "Queued", tone: "muted" };
    case "uploading":
      return {
        symbol: "↑",
        label:
          item.progress === null ? "Uploading" : `Uploading ${Math.round(item.progress * 100)} %`,
        tone: "muted",
      };
    case "done":
      return item.replayed
        ? { symbol: "✓", label: "Already uploaded", tone: "ok" }
        : { symbol: "✓", label: "Uploaded", tone: "ok" };
    case "refused":
      return { symbol: "✗", label: "Refused", tone: "danger" };
    case "failed":
      return { symbol: "!", label: "Not uploaded", tone: "warn" };
  }
}

/** Whether a drag carries files (not text or a link dragged from the page). */
function carriesFiles(event: DragEvent | globalThis.DragEvent): boolean {
  return Array.from(event.dataTransfer?.types ?? []).includes("Files");
}

/**
 * The inbox's upload control (U1): a "Choose files" button (the keyboard path) and a drop zone
 * around it (an enhancement). Files are checked here first (size, and type by their first bytes)
 * and then sent one request each, two at a time, each with its own `Idempotency-Key` that a
 * retry reuses (`lib/upload.ts`). Every file has its own row with its state in words.
 * The rows live in `lib/upload-store.ts`, not in this component, so they survive a move to
 * another page in the app and back (follow-up 316); a reload still loses them. `owner` is the
 * signed-in account (`accountKey`, null when the API can't say): rows another account added in
 * this tab are never shown and are dropped, the same account's are kept (`uploadStore.claim`).
 * `maxBytes` is the API's upload cap as `GET /whoami` reports it (follow-up 333).
 * File names are untrusted: rendered as text only.
 */
export function UploadPanel({ owner, maxBytes }: { owner: string | null; maxBytes: number }) {
  const router = useRouter();
  const base = useId();
  const input = useRef<HTMLInputElement>(null);
  const zone = useRef<HTMLDivElement>(null);
  const rows = useSyncExternalStore(
    uploadStore.subscribe,
    uploadStore.getSnapshot,
    uploadStore.getServerSnapshot,
  );
  // Hidden from the first render on, then dropped, if they are another account's.
  const items = rows.length === 0 ? rows : uploadStore.rowsFor(owner);
  useEffect(() => {
    if (owner !== null) uploadStore.claim(owner);
  }, [owner]);
  const [dragging, setDragging] = useState(false);
  const [announcement, setAnnouncement] = useState("");

  // Answers while this panel is mounted: announced, and the inbox lists a new document without
  // waiting for its next poll. Answers that came while it was unmounted are in their rows.
  useEffect(
    () =>
      uploadStore.onAnswer(({ name, answer }) => {
        setAnnouncement(
          answer.ok
            ? `${name}: ${answer.replayed ? "already uploaded" : "uploaded"}.`
            : `${name}: not uploaded. ${answer.message}`,
        );
        if (answer.ok) router.refresh();
      }),
    [router],
  );

  const add = (files: FileList | File[]) => {
    const count = uploadStore.add(Array.from(files), maxBytes);
    if (count > 0) setAnnouncement(`${count} ${count === 1 ? "file" : "files"} added.`);
  };

  const retry = (item: UploadItem) => uploadStore.retry(item.id);

  // A file dropped outside the zone would make the browser leave the page to open it.
  useEffect(() => {
    const block = (event: globalThis.DragEvent) => {
      if (!carriesFiles(event)) return;
      if (zone.current?.contains(event.target as Node)) return;
      event.preventDefault();
    };
    window.addEventListener("dragover", block);
    window.addEventListener("drop", block);
    return () => {
      window.removeEventListener("dragover", block);
      window.removeEventListener("drop", block);
    };
  }, []);

  const busy = items.some((i) => i.state === "uploading" || i.state === "queued" || i.state === "checking");
  const finished = items.filter(isFinished).length;
  const unsent = holdsUnsentWork(items);

  // Leaving the page (reload, close, a typed URL) loses the rows and their keys: ask first.
  // In-app moves (g r, the palette, Open) keep them: they live in `uploadStore`.
  useEffect(() => {
    if (!unsent) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [unsent]);

  return (
    <section aria-labelledby={`${base}-heading`} className="flex flex-col gap-2">
      <h2 id={`${base}-heading`} className="sr-only">
        Upload
      </h2>
      <div
        ref={zone}
        data-dragging={dragging ? "" : undefined}
        onDragEnter={(event) => {
          if (!carriesFiles(event)) return;
          event.preventDefault();
          setDragging(true);
        }}
        onDragOver={(event) => {
          if (!carriesFiles(event)) return;
          event.preventDefault();
          event.dataTransfer.dropEffect = "copy";
        }}
        onDragLeave={(event) => {
          if (!zone.current?.contains(event.relatedTarget as Node | null)) setDragging(false);
        }}
        onDrop={(event) => {
          if (!carriesFiles(event)) return;
          event.preventDefault();
          setDragging(false);
          add(event.dataTransfer.files);
        }}
        className="flex flex-wrap items-center gap-3 rounded-panel border border-dashed border-control-border bg-surface px-4 py-3 data-dragging:bg-selected"
      >
        <button type="button" className={buttonClass} onClick={() => input.current?.click()}>
          Choose files…
        </button>
        <input
          ref={input}
          type="file"
          multiple
          accept={ACCEPT}
          className="sr-only"
          tabIndex={-1}
          aria-hidden="true"
          onChange={(event) => {
            if (event.target.files) add(event.target.files);
            event.target.value = ""; // the same file can be chosen again
          }}
        />
        <p className="text-muted">
          {dragging ? (
            <span className="font-medium text-foreground">Drop to upload.</span>
          ) : (
            "or drop receipts here."
          )}{" "}
          {ACCEPTED_WORDS}, up to {formatBytes(maxBytes)} each. The API checks every file
          again.
        </p>
      </div>

      {/* Always present, so each change is announced (a live region added with its text often
          isn't). */}
      <p role="status" className="sr-only">
        {announcement}
      </p>

      {items.length > 0 ? (
        <div className="flex flex-col gap-2">
          <div className="relative overflow-x-auto rounded-panel border border-border bg-surface">
            <table className="w-full border-collapse text-left">
              <caption className="sr-only">Uploads from this page, in the order added</caption>
              <thead className="text-muted">
                <tr className="border-b border-border">
                  <th scope="col" className="px-3 py-1.5 font-medium">
                    File
                  </th>
                  <th scope="col" className="px-3 py-1.5 text-right font-medium">
                    Size
                  </th>
                  <th scope="col" className="px-3 py-1.5 font-medium">
                    Upload
                  </th>
                  <th scope="col" className="px-3 py-1.5 font-medium">
                    <span className="sr-only">Action</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {items.map((item) => (
                  <tr key={item.id} className="border-b border-border align-top last:border-b-0">
                    <th scope="row" className="px-3 py-1.5 font-normal break-all">
                      {item.name}
                    </th>
                    <td className="px-3 py-1.5 text-right whitespace-nowrap tabular-nums text-muted">
                      {formatBytes(item.size)}
                    </td>
                    <td className="px-3 py-1.5">
                      <span className="flex flex-col">
                        <StatusMark mark={stateMark(item)} />
                        {item.message ? (
                          <span className="text-small text-muted">{item.message}</span>
                        ) : null}
                        {item.state === "done" && item.statusLabel ? (
                          <span className="text-small text-muted">
                            Now: {statusWordMark(item.statusLabel).label}
                          </span>
                        ) : null}
                      </span>
                    </td>
                    <td className="px-3 py-1.5 whitespace-nowrap">
                      {item.state === "done" && item.documentId ? (
                        // An in-app move: the other rows and their keys stay in the store.
                        <Link href={`/documents/${item.documentId}`}>
                          Open<span className="sr-only"> {item.name}</span>
                        </Link>
                      ) : item.signIn ? (
                        <SignInAgain context={item.name} />
                      ) : item.state === "failed" ? (
                        <button
                          type="button"
                          className={smallButtonClass}
                          onClick={() => retry(item)}
                        >
                          Retry<span className="sr-only"> {item.name}</span>
                        </button>
                      ) : null}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {finished > 0 ? (
            <div>
              <button
                type="button"
                className={smallButtonClass}
                onClick={() => uploadStore.clearFinished()}
              >
                Clear {finished} finished {finished === 1 ? "row" : "rows"}
              </button>
              {busy ? <span className="ml-3 text-small text-muted">Uploads still running.</span> : null}
            </div>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}
