/**
 * The page image beside the review form (U4): the web route that relays one page's image from
 * the API (app/review/page-image/[document]/[n]/route.ts, which calls
 * GET /documents/{id}/pages/{n}/image, apps/api/src/intake_api/page_images.py), the page list
 * read defensively, and keyboard zoom. No value imports, so Node's test runner loads this file
 * as it is (scripts/page-image.test.mjs).
 *
 * The browser only ever asks this web server, which forwards the session: the API URL and the
 * object store stay server-side, and no presigned URL exists (ADR 0013).
 */

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const POSITIVE = /^[1-9][0-9]{0,8}$/;
// page_images.py takes pages 1..STORED_MAX_PAGES (parse.py STORED_MAX_PAGES, 50): new parses
// stop at 25 pages (follow-up 362), pages stored before then stay readable.
export const STORED_MAX_PAGES = 50;

// page_images.py CACHE_CONTROL and FALLBACK_CACHE_CONTROL: an image of the generation's own
// parse is kept for 5 minutes; one from an earlier generation's parse (after "extract again",
// follow-up 920) is asked for again each time, as the generation's own parse may still land.
export const IMAGE_CACHE_CONTROL = "private, max-age=300";
const REVALIDATE = "private, no-cache";

/** The Cache-Control to relay a page image with: 5 minutes only when the API says exactly that;
 * anything else (no header, another value) is revalidated, failing toward fresh, not cached. */
export function imageCacheControl(fromApi: string | null): string {
  return fromApi === IMAGE_CACHE_CONTROL ? IMAGE_CACHE_CONTROL : REVALIDATE;
}

export type PageInfo = { page: number; width: number | null; height: number | null };
export type PageList = { generation: number; pages: PageInfo[] };
export type ImageRequest = { documentId: string; page: number; generation: number | null };

/** The web route for a page's image. The generation pins it to the receipt under review. */
export function pageImageHref(documentId: string, page: number, generation: number): string {
  return `/review/page-image/${documentId}/${page}?generation=${generation}`;
}

/** The route's parameters, checked before anything reaches the API; null for a bad request. */
export function parseImageRequest(
  documentId: string,
  page: string,
  generation: string | null,
): ImageRequest | null {
  if (!UUID.test(documentId) || !POSITIVE.test(page)) return null;
  const n = Number(page);
  if (n > STORED_MAX_PAGES) return null;
  if (generation !== null && !POSITIVE.test(generation)) return null;
  return {
    documentId: documentId.toLowerCase(),
    page: n,
    generation: generation === null ? null : Number(generation),
  };
}

function size(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? value : null;
}

/** A GET /documents/{id}/pages body, or null when it isn't one. Pages in page order, once each. */
export function parsePageList(body: unknown): PageList | null {
  if (typeof body !== "object" || body === null) return null;
  const b = body as Record<string, unknown>;
  if (!Number.isSafeInteger(b.generation) || !Array.isArray(b.pages)) return null;
  const seen = new Set<number>();
  const pages: PageInfo[] = [];
  for (const entry of b.pages as unknown[]) {
    if (typeof entry !== "object" || entry === null) continue;
    const e = entry as Record<string, unknown>;
    const page = e.page;
    if (typeof page !== "number" || !Number.isSafeInteger(page) || page < 1 || page > STORED_MAX_PAGES) {
      continue;
    }
    if (seen.has(page)) continue;
    seen.add(page);
    pages.push({ page, width: size(e.width), height: size(e.height) });
  }
  pages.sort((a, b) => a.page - b.page);
  return { generation: b.generation as number, pages };
}

/** Zoom levels, as a multiple of the panel's width; the first is "fit to the panel". */
export const ZOOM_STEPS: readonly number[] = [1, 1.5, 2, 3, 4];

/** The zoom step after a key: `+` or `=` in, `-` out, `0` back to fit; null for any other key. */
export function zoomAfterKey(key: string, step: number): number | null {
  const last = ZOOM_STEPS.length - 1;
  switch (key) {
    case "+":
    case "=":
      return Math.min(step + 1, last);
    case "-":
    case "_":
      return Math.max(step - 1, 0);
    case "0":
      return 0;
    default:
      return null;
  }
}

/** A zoom step in words: "Fit to panel" or "200%". */
export function zoomLabel(step: number): string {
  const factor = ZOOM_STEPS[step] ?? 1;
  return factor === 1 ? "Fit to panel" : `${Math.round(factor * 100)}%`;
}

/**
 * The image's alt text. It can't describe what the page says (that is what review checks), so
 * it names the document and the page; the filename is untrusted document data, set as text.
 */
export function pageAlt(filename: string, page: number, pages: number): string {
  const which = pages > 1 ? `Page ${page} of ${pages}` : "The page";
  return `${which} of ${filename}, as stored after parsing: the document under review`;
}
