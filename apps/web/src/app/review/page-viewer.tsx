"use client";

import { useEffect, useEffectEvent, useMemo, useState } from "react";

import { buttonClass } from "@/components/controls";
import {
  boxesByPage,
  groundingBoxes,
  outlineFit,
  type FieldBox,
  type FieldSelection,
  type Layout,
  type OutlineFit,
  type Size,
} from "@/lib/field-boxes";
import { LayoutCache, loadLayout } from "@/lib/layout-cache";
import {
  ZOOM_STEPS,
  pageAlt,
  pageImageHref,
  zoomAfterKey,
  zoomLabel,
  type PageList,
} from "@/lib/pageImage";

import { layoutAction, pagesAction } from "./actions";

// This tab's layouts, kept across renders and documents (lib/layout-cache.ts, follow-up 542).
const LAYOUTS = new LayoutCache();

type Listing =
  | { state: "loading" }
  | { state: "failed"; message: string }
  | { state: "ready"; list: PageList };

type LayoutState =
  | { state: "loading" }
  | { state: "absent"; message: string }
  | { state: "failed"; message: string }
  | { state: "ready"; layout: Layout };

/** A line's text in the summary: untrusted document data, shown as text, cut to one line. */
function lineText(text: string): string {
  const one = text.replace(/\s+/g, " ").trim();
  return one.length > 80 ? `${one.slice(0, 79)}…` : one;
}

/**
 * The outlines over the page image, one per line of this page the selected field's value was
 * found in, numbered from 1 per page as the summary's list is. Each is a double outline (foreground inside, background outside) so it shows on light and dark
 * parts of a scan, with its number on a label: the summary below names the same lines by number,
 * so nothing depends on seeing the colour, or the box at all.
 */
function Boxes({ boxes }: { boxes: readonly FieldBox[] }) {
  return (
    <div aria-hidden="true" data-field-boxes="" className="pointer-events-none absolute inset-0">
      {boxes.map((box, i) => (
        <span
          key={`${box.page}:${box.line}`}
          data-field-box=""
          className="absolute rounded-control border-2 border-foreground ring-2 ring-background"
          style={{
            left: `${box.left}%`,
            top: `${box.top}%`,
            width: `${box.width}%`,
            height: `${box.height}%`,
          }}
        >
          <span className="absolute -top-5 left-0 rounded-control bg-foreground px-1 font-mono text-small text-background ring-1 ring-background">
            {i + 1}
          </span>
        </span>
      ))}
    </div>
  );
}

/** The selected value's lines on other pages, each with a way there. */
function Elsewhere({
  elsewhere,
  onPage,
}: {
  elsewhere: ReadonlyMap<number, number>;
  onPage: (page: number) => void;
}) {
  return (
    <>
      {[...elsewhere].map(([other, n]) => (
        <p key={other}>
          Also on {n} {n === 1 ? "line" : "lines"} of page {other}.{" "}
          <button type="button" onClick={() => onPage(other)} className={buttonClass}>
            Go to page {other}
          </button>
        </p>
      ))}
    </>
  );
}

/** In words, what the outlines show for the selected field (or why there are none). */
function BoxSummary({
  selection,
  layout,
  boxes,
  page,
  fit,
  onPage,
  onClear,
  onRetry,
}: {
  selection: FieldSelection | null;
  layout: LayoutState;
  boxes: readonly FieldBox[];
  page: number;
  /** Whether outlines fit this page's image (null until it has loaded); see `outlineFit`. */
  fit: OutlineFit | null;
  onPage: (page: number) => void;
  onClear: () => void;
  onRetry: () => void;
}) {
  let body;
  if (layout.state === "loading") {
    body = <p className="text-small text-muted">Loading the page layout for field outlines…</p>;
  } else if (layout.state === "absent") {
    body = (
      <p className="text-small text-muted">
        <span aria-hidden="true">– </span>
        No field outlines: {layout.message} Compare the values with the image by eye.
      </p>
    );
  } else if (layout.state === "failed") {
    body = (
      <p role="alert" className="flex flex-wrap items-baseline gap-2 text-small">
        <span>
          <span aria-hidden="true">✗ </span>
          The page layout couldn’t be read, so no field outlines are drawn. {layout.message}
        </span>
        <button type="button" onClick={onRetry} className={buttonClass}>
          Try again
        </button>
      </p>
    );
  } else if (selection === null) {
    body = (
      <p className="text-small text-muted">
        Choose <q>Show on page</q> beside a field (or focus a field while editing) to outline the
        lines its value is printed on.
      </p>
    );
  } else if (selection.value === null) {
    body = (
      <p className="text-small text-muted">
        {selection.label}: not printed, so there is nothing to outline.
      </p>
    );
  } else if (fit !== null && !fit.ok && boxesByPage(boxes, page).here.length > 0) {
    // Follow-up 411: the lines are named, but not outlined where they would land off the text.
    const { here, elsewhere } = boxesByPage(boxes, page);
    body = (
      <div className="flex flex-col gap-1 text-small">
        <p data-outline-refused="">
          <span aria-hidden="true">! </span>
          {selection.label} <span className="font-mono break-all">“{selection.value}”</span> is on{" "}
          {here.length} {here.length === 1 ? "line" : "lines"} of this page, not outlined: {fit.reason}{" "}
          Compare the values with the image by eye.
        </p>
        <ol className="flex flex-col gap-0.5" aria-label="Lines that hold the value, not outlined">
          {here.map((box) => (
            <li key={`${box.page}:${box.line}`} className="font-mono break-all">
              {lineText(box.text)}
            </li>
          ))}
        </ol>
        <Elsewhere elsewhere={elsewhere} onPage={onPage} />
        <p>
          <button type="button" onClick={onClear} className={buttonClass}>
            Clear selection
          </button>
        </p>
      </div>
    );
  } else {
    const { here, elsewhere } = boxesByPage(boxes, page);
    body = (
      <div className="flex flex-col gap-1 text-small">
        <p>
          {boxes.length === 0 && selection.ocrTolerant ? (
            <>
              <span aria-hidden="true">~ </span>
              {selection.label} <span className="font-mono break-all">“{selection.value}”</span> is
              on no line exactly: validation matched it to the OCR text with OCR tolerance, so
              check it against the image.
            </>
          ) : boxes.length === 0 ? (
            <>
              <span aria-hidden="true">! </span>
              {selection.label} <span className="font-mono break-all">“{selection.value}”</span> is
              on no line of the layout a person can see: check it against the image.
            </>
          ) : (
            <>
              <span aria-hidden="true">□ </span>
              {selection.label} <span className="font-mono break-all">“{selection.value}”</span>:{" "}
              {here.length === 0
                ? "on no line of this page"
                : `outlined on ${here.length} ${here.length === 1 ? "line" : "lines"} of this page`}
              .
            </>
          )}
        </p>
        {here.length > 0 ? (
          <ol className="flex flex-col gap-0.5" aria-label="Outlined lines, by their number on the image">
            {here.map((box, i) => (
              <li key={`${box.page}:${box.line}`} className="flex gap-2">
                <span className="font-mono tabular-nums">{i + 1}.</span>
                <span className="font-mono break-all">{lineText(box.text)}</span>
              </li>
            ))}
          </ol>
        ) : null}
        <Elsewhere elsewhere={elsewhere} onPage={onPage} />
        <p className="text-muted">
          Outlines mark where the value’s text appears in the parsed lines, matched in the browser;
          they are not the line validation checked.{" "}
          <button type="button" onClick={onClear} className={buttonClass}>
            Clear outlines
          </button>
        </p>
      </div>
    );
  }
  return (
    <div aria-live="polite" data-outline-summary="" className="flex flex-col gap-1">
      {body}
    </div>
  );
}

function Kbd({ children }: { children: string }) {
  return (
    <kbd className="rounded-control border border-border bg-surface px-1 font-mono text-small text-foreground">
      {children}
    </kbd>
  );
}

/**
 * The receipt's page image beside the review form (U4, D16), for the generation under review,
 * served through this web server and the API (one tenant check; lib/pageImage.ts). Zoom by
 * keyboard (`+` in, `-` out, `0` to fit, when no text field has focus) or with the buttons; once
 * zoomed, the image scrolls inside its focusable frame with the arrow keys. Field boxes on the
 * image (follow-up 299): the lines the selected field's value is printed on are outlined and
 * numbered, and named in words below the image, from the parse's layout (lib/field-boxes.ts).
 * Key it by document and generation: its state belongs to one of each.
 */
export function PageViewer({
  documentId,
  generation,
  filename,
  selection,
  onClearSelection,
}: {
  documentId: string;
  generation: number;
  filename: string;
  selection: FieldSelection | null;
  onClearSelection: () => void;
}) {
  const [listing, setListing] = useState<Listing>({ state: "loading" });
  const [attempt, setAttempt] = useState(0);
  const [index, setIndex] = useState(0);
  const [zoom, setZoom] = useState(0);
  const [image, setImage] = useState<"loading" | "loaded" | "failed">("loading");
  // The loaded image's natural size, for the image it was read from (follow-up 411).
  const [natural, setNatural] = useState<{ src: string; size: Size } | null>(null);
  const [imageAttempt, setImageAttempt] = useState(0);
  const [layout, setLayout] = useState<LayoutState>({ state: "loading" });
  const [layoutAttempt, setLayoutAttempt] = useState(0);

  useEffect(() => {
    let current = true;
    // With the ETag held for this document and generation: a 304 costs no counted read (542).
    loadLayout(LAYOUTS, documentId, generation, (etag) =>
      layoutAction(documentId, generation, etag),
    ).then(
      (out) => {
        if (!current) return;
        if (out.ok) setLayout({ state: "ready", layout: out.data });
        else setLayout({ state: out.absent ? "absent" : "failed", message: out.message });
      },
      (cause: unknown) => {
        console.error(cause);
        if (current) setLayout({ state: "failed", message: "The web server didn’t answer." });
      },
    );
    return () => {
      current = false;
    };
  }, [documentId, generation, layoutAttempt]);

  const value = selection?.value ?? null;
  const boxes = useMemo(
    () => (layout.state === "ready" ? groundingBoxes(layout.layout, value) : []),
    [layout, value],
  );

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
    // Outlines are placed by percentage of the layout's page: only on an image of its shape.
    const layoutPage =
      layout.state === "ready" ? layout.layout.pages.find((p) => p.page === page.page) : undefined;
    const fit =
      image === "loaded" && layoutPage !== undefined
        ? outlineFit(natural !== null && natural.src === src ? natural.size : null, layoutPage)
        : null;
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
          <div className="relative" style={{ width: `${factor * 100}%` }}>
            {/* A plain img: next/image would fetch the page through its optimiser without the
                session, and this route already sends a private, typed image. */}
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img
              key={src}
              src={src}
              alt={pageAlt(filename, page.page, pages.length)}
              onLoad={(event) => {
                const img = event.currentTarget;
                setNatural({ src, size: { width: img.naturalWidth, height: img.naturalHeight } });
                setImage("loaded");
              }}
              onError={() => setImage("failed")}
              className="block h-auto w-full max-w-none"
              style={{
                // Space held before it loads; once loaded the image's own shape wins (`auto`),
                // so the outlines' percentages are of what is shown.
                aspectRatio:
                  page.width && page.height ? `auto ${page.width} / ${page.height}` : undefined,
              }}
            />
            {image === "loaded" && fit !== null && fit.ok ? (
              <Boxes boxes={boxes.filter((b) => b.page === page.page)} />
            ) : null}
          </div>
        </div>
        <BoxSummary
          selection={selection}
          layout={layout}
          boxes={boxes}
          page={page.page}
          fit={fit}
          onPage={(target) => {
            const at = pages.findIndex((p) => p.page === target);
            if (at >= 0 && at !== index) {
              setIndex(at);
              setImage("loading");
            }
          }}
          onClear={onClearSelection}
          onRetry={() => {
            setLayout({ state: "loading" });
            setLayoutAttempt((n) => n + 1);
          }}
        />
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
