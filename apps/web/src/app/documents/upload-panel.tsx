"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useId, useRef, useState, type DragEvent } from "react";

import { buttonClass, smallButtonClass } from "@/components/controls";
import { StatusMark } from "@/components/status-mark";
import type { Mark } from "@/lib/status";
import {
  ACCEPT,
  ACCEPTED_WORDS,
  UPLOAD_CONCURRENCY,
  UPLOAD_MAX_BYTES,
  checkFile,
  formatBytes,
  holdsUnsentWork,
  isFinished,
  itemAnswered,
  itemChecked,
  itemProgress,
  itemRetried,
  itemStarted,
  newItem,
  newUploadKey,
  readHead,
  sendUpload,
  type UploadItem,
} from "@/lib/upload";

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
 * File names are untrusted: rendered as text only.
 */
export function UploadPanel() {
  const router = useRouter();
  const base = useId();
  const input = useRef<HTMLInputElement>(null);
  const zone = useRef<HTMLDivElement>(null);
  const [items, setItems] = useState<UploadItem[]>([]);
  const [dragging, setDragging] = useState(false);
  const [announcement, setAnnouncement] = useState("");
  // Scheduling lives in refs, outside render: each row's file and key, the rows ready to send,
  // and how many requests are in flight. State holds only what the rows show.
  const sources = useRef(new Map<string, { file: File; key: string }>());
  const ready = useRef<string[]>([]);
  const running = useRef(0);
  const nextId = useRef(0);

  const update = (id: string, change: (item: UploadItem) => UploadItem) =>
    setItems((all) => all.map((item) => (item.id === id ? change(item) : item)));

  /** Start ready uploads while fewer than UPLOAD_CONCURRENCY are in flight. */
  const pump = () => {
    while (running.current < UPLOAD_CONCURRENCY && ready.current.length > 0) {
      const id = ready.current.shift() as string;
      const source = sources.current.get(id);
      if (source === undefined) continue; // cleared meanwhile
      running.current += 1;
      update(id, itemStarted);
      void sendUpload(source.file, source.key, (fraction) =>
        update(id, (it) => itemProgress(it, fraction)),
      ).then((answer) => {
        running.current -= 1;
        update(id, (it) => itemAnswered(it, answer));
        const name = source.file.name;
        setAnnouncement(
          answer.ok
            ? `${name}: ${answer.replayed ? "already uploaded" : "uploaded"}.`
            : `${name}: not uploaded. ${answer.message}`,
        );
        // The inbox lists the new document without waiting for its next poll.
        if (answer.ok) router.refresh();
        pump();
      });
    }
  };

  const add = (files: FileList | File[]) => {
    const list = Array.from(files);
    if (list.length === 0) return;
    const added = list.map((file) => {
      // One key per file, made now and kept through every retry of this row.
      const item = newItem(`${base}-${nextId.current++}`, file.name, file.size, newUploadKey());
      sources.current.set(item.id, { file, key: item.key });
      return item;
    });
    setItems((all) => [...all, ...added]);
    setAnnouncement(`${list.length} ${list.length === 1 ? "file" : "files"} added.`);
    for (const item of added) {
      const file = (sources.current.get(item.id) as { file: File }).file;
      void readHead(file)
        .then(
          (head) => checkFile(file.size, head),
          () => "The file couldn’t be read.",
        )
        .then((problem) => {
          update(item.id, (it) => itemChecked(it, problem));
          if (problem === null) {
            ready.current.push(item.id);
            pump();
          }
        });
    }
  };

  const retry = (item: UploadItem) => {
    if (item.state !== "failed") return;
    update(item.id, itemRetried);
    ready.current.push(item.id);
    pump();
  };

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
  // In-app moves (g r, the palette) aren't covered (follow-up 316).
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
          {ACCEPTED_WORDS}, up to {formatBytes(UPLOAD_MAX_BYTES)} each. The API checks every file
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
          <div className="overflow-x-auto rounded-panel border border-border bg-surface">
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
                        // While other rows are unsent, Open keeps this page (and their keys).
                        <Link
                          href={`/documents/${item.documentId}`}
                          {...(unsent ? { target: "_blank", rel: "noopener" } : {})}
                        >
                          Open<span className="sr-only"> {item.name}</span>
                          {unsent ? <span className="sr-only"> (opens in a new tab)</span> : null}
                        </Link>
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
                onClick={() => {
                  setItems((all) => all.filter((i) => !isFinished(i)));
                  for (const item of items.filter(isFinished)) sources.current.delete(item.id);
                }}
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
