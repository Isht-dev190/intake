"use client";

import { useEffect, useEffectEvent, useState } from "react";

import { buttonClass } from "@/components/controls";
import {
  ZOOM_STEPS,
  pageAlt,
  pageImageHref,
  zoomAfterKey,
  zoomLabel,
  type PageList,
} from "@/lib/pageImage";

import { pagesAction } from "./actions";

type Listing =
  | { state: "loading" }
  | { state: "failed"; message: string }
  | { state: "ready"; list: PageList };

function Kbd({ children }: { children: string }) {
  return (
    <kbd className="rounded-control border border-border bg-surface px-1 font-mono text-small">
      {children}
    </kbd>
  );
}

/**
 * The receipt's page image beside the review form (U4, D16), for the generation under review,
 * served through this web server and the API (one tenant check; lib/pageImage.ts). Zoom by
 * keyboard (`+` in, `-` out, `0` to fit, when no text field has focus) or with the buttons; once
 * zoomed, the image scrolls inside its focusable frame with the arrow keys. Field boxes on the
 * image come later (U4). Key it by document and generation: its state belongs to one of each.
 */
export function PageViewer({
  documentId,
  generation,
  filename,
}: {
  documentId: string;
  generation: number;
  filename: string;
}) {
  const [listing, setListing] = useState<Listing>({ state: "loading" });
  const [attempt, setAttempt] = useState(0);
  const [index, setIndex] = useState(0);
  const [zoom, setZoom] = useState(0);
  const [image, setImage] = useState<"loading" | "loaded" | "failed">("loading");
  const [imageAttempt, setImageAttempt] = useState(0);

  useEffect(() => {
    // State starts at "loading" (the parent keys this component by document and generation,
    // so a new task mounts a new one) and Try again sets it before bumping `attempt`.
    let current = true;
    pagesAction(documentId, generation).then(
      (out) => {
        if (!current) return;
        setListing(out.ok ? { state: "ready", list: out.data } : { state: "failed", message: out.message });
      },
      (cause: unknown) => {
        console.error(cause);
        if (current) setListing({ state: "failed", message: "The web server didn’t answer." });
      },
    );
    return () => {
      current = false;
    };
  }, [documentId, generation, attempt]);

  const onKey = useEffectEvent((event: KeyboardEvent) => {
    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
    const target = event.target;
    if (
      target instanceof HTMLElement &&
      target.closest("input, textarea, select, [contenteditable]:not([contenteditable='false'])")
    ) {
      return;
    }
    if (listing.state !== "ready" || listing.list.pages.length === 0) return;
    // A modal dialog (the palette, the ? help) has the keys while it is open.
    if (document.querySelector("dialog[open]")) return;
    const next = zoomAfterKey(event.key, zoom);
    if (next !== null) {
      event.preventDefault();
      setZoom(next);
    }
  });
  useEffect(() => {
    const listener = (event: KeyboardEvent) => onKey(event);
    window.addEventListener("keydown", listener);
    return () => window.removeEventListener("keydown", listener);
  }, []);

  let body;
  if (listing.state === "loading") {
    body = (
      <p role="status" className="text-muted">
        Loading the page image…
      </p>
    );
  } else if (listing.state === "failed") {
    body = (
      <div role="alert" className="flex flex-col gap-2">
        <p>
          <span aria-hidden="true">✗ </span>
          The page image couldn’t be listed. {listing.message}
        </p>
        <p className="text-small text-muted">The review form works without it.</p>
        <div>
          <button type="button" onClick={() => {
              setListing({ state: "loading" });
              setAttempt((n) => n + 1);
            }} className={buttonClass}>
            Try again
          </button>
        </div>
      </div>
    );
  } else if (listing.list.pages.length === 0) {
    body = (
      <p className="text-muted">
        No page image is stored for generation {generation}: parse stores one per page only when
        the parser renders it. Compare the values with the original file instead.
      </p>
    );
  } else {
    const pages = listing.list.pages;
    const page = pages[Math.min(index, pages.length - 1)];
    const factor = ZOOM_STEPS[zoom] ?? 1;
    const src = `${pageImageHref(documentId, page.page, generation)}${imageAttempt > 0 ? `&try=${imageAttempt}` : ""}`;
    body = (
      <>
        <div role="toolbar" aria-label="Page image" className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => setZoom((z) => zoomAfterKey("-", z) ?? z)}
            disabled={zoom === 0}
            aria-keyshortcuts="-"
            className={buttonClass}
          >
            Zoom out <Kbd>-</Kbd>
          </button>
          <button
            type="button"
            onClick={() => setZoom(0)}
            disabled={zoom === 0}
            aria-keyshortcuts="0"
            className={buttonClass}
          >
            Fit <Kbd>0</Kbd>
          </button>
          <button
            type="button"
            onClick={() => setZoom((z) => zoomAfterKey("+", z) ?? z)}
            disabled={zoom === ZOOM_STEPS.length - 1}
            aria-keyshortcuts="+"
            className={buttonClass}
          >
            Zoom in <Kbd>+</Kbd>
          </button>
          <span aria-live="polite" className="text-small text-muted">
            Zoom: {zoomLabel(zoom)}
          </span>
          {pages.length > 1 ? (
            <span className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => {
                  setIndex((i) => Math.max(i - 1, 0));
                  setImage("loading");
                }}
                disabled={index === 0}
                className={buttonClass}
              >
                Previous page
              </button>
              <span aria-live="polite" className="text-small tabular-nums">
                Page {page.page} of {pages.length}
              </span>
              <button
                type="button"
                onClick={() => {
                  setIndex((i) => Math.min(i + 1, pages.length - 1));
                  setImage("loading");
                }}
                disabled={index >= pages.length - 1}
                className={buttonClass}
              >
                Next page
              </button>
            </span>
          ) : null}
        </div>
        {image === "loading" ? (
          <p role="status" className="text-small text-muted">
            Loading page {page.page}…
          </p>
        ) : null}
        {image === "failed" ? (
          <div role="alert" className="flex flex-wrap items-baseline gap-3">
            <p>
              <span aria-hidden="true">✗ </span>
              Page {page.page} couldn’t be loaded from the API.
            </p>
            <button
              type="button"
              onClick={() => {
                setImage("loading");
                setImageAttempt((n) => n + 1);
              }}
              className={buttonClass}
            >
              Try again
            </button>
          </div>
        ) : null}
        <div
          role="region"
          aria-label={`${pageAlt(filename, page.page, pages.length)}; scrolls with the arrow keys when zoomed`}
          tabIndex={0}
          className="max-h-160 overflow-auto rounded-panel border border-border bg-surface"
        >
          {/* A plain img: next/image would fetch the page through its optimiser without the
              session, and this route already sends a private, typed image. */}
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img
            key={src}
            src={src}
            alt={pageAlt(filename, page.page, pages.length)}
            onLoad={() => setImage("loaded")}
            onError={() => setImage("failed")}
            className="block h-auto max-w-none"
            style={{
              width: `${factor * 100}%`,
              aspectRatio: page.width && page.height ? `${page.width} / ${page.height}` : undefined,
            }}
          />
        </div>
      </>
    );
  }

  return (
    <section aria-labelledby="page-image-heading" className="flex flex-col gap-3">
      <h3 id="page-image-heading" className="text-heading font-semibold">
        The document
      </h3>
      {body}
    </section>
  );
}
