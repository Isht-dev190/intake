/**
 * Server-side calls for the page image beside the review form (U4): the page list
 * (GET /documents/{id}/pages), one page's image (GET /documents/{id}/pages/{n}/image) and the
 * parse's layout for the field outlines (GET /documents/{id}/layout; all three in
 * apps/api/src/intake_api/page_images.py). Only the review Server Action and the page-image
 * route call these, so the API URL never reaches the browser. Each takes the session first
 * (`sessionHeaders`): the API makes the one tenant check.
 */

import { sessionHeaders } from "@/lib/auth";
import { config } from "@/lib/config";
import { parseLayout } from "@/lib/field-boxes";
import { layoutEtag, type LayoutAnswer } from "@/lib/layout-cache";
import { parsePageList, type ImageRequest, type PageList } from "@/lib/pageImage";

const LIST_TIMEOUT_MS = 5000;
const IMAGE_TIMEOUT_MS = 10_000;
// page_images.py sends the artefact's sha256 as its ETag.
export const ETAG = /^"[0-9a-f]{64}"$/;

export type PagesOutcome = { ok: true; data: PageList } | { ok: false; message: string };

/** The page images stored for a generation, or why they can't be listed. Never throws for the API. */
export async function listPages(documentId: string, generation: number): Promise<PagesOutcome> {
  const session = await sessionHeaders(); // outside the try: it may redirect to /sign-in
  const path = `/documents/${documentId}/pages?generation=${generation}`;
  let res: Response;
  try {
    res = await fetch(`${config.apiUrl}${path}`, {
      cache: "no-store",
      headers: { accept: "application/json", ...session },
      signal: AbortSignal.timeout(LIST_TIMEOUT_MS),
    });
  } catch (cause) {
    console.error(`pages ${path} failed: ${String(cause)}`);
    return { ok: false, message: "The Intake API didn’t answer." };
  }
  if (res.status === 404) return { ok: false, message: "The API has no such document." };
  if (!res.ok) {
    console.error(`pages ${path}: the API answered ${res.status}`);
    return {
      ok: false,
      message:
        res.status === 503
          ? "The Intake API is up, but its database is unreachable."
          : `The Intake API answered ${res.status}.`,
    };
  }
  let body: unknown = null;
  try {
    body = await res.json();
  } catch {
    // Not JSON: refused below.
  }
  const list = parsePageList(body);
  return list === null
    ? { ok: false, message: "The Intake API sent an unexpected answer." }
    : { ok: true, data: list };
}

/**
 * One page's image as the API answers it (the caller checks the type before relaying it), or
 * null when the API didn't answer. `ifNoneMatch` is forwarded only when it is an ETag the API
 * could have sent.
 */
export async function fetchPageImage(
  asked: ImageRequest,
  ifNoneMatch: string | null,
): Promise<Response | null> {
  const session = await sessionHeaders(); // outside the try: it may redirect to /sign-in
  const query = asked.generation === null ? "" : `?generation=${asked.generation}`;
  const path = `/documents/${asked.documentId}/pages/${asked.page}/image${query}`;
  try {
    return await fetch(`${config.apiUrl}${path}`, {
      cache: "no-store",
      headers: {
        accept: "image/png",
        ...(ifNoneMatch !== null && ETAG.test(ifNoneMatch) ? { "if-none-match": ifNoneMatch } : {}),
        ...session,
      },
      signal: AbortSignal.timeout(IMAGE_TIMEOUT_MS),
    });
  } catch (cause) {
    console.error(`page image ${path}: the API didn't answer (${String(cause)})`);
    return null;
  }
}

export type LayoutOutcome = LayoutAnswer;

/** Seconds a 429 asks to wait (`Retry-After` in seconds), or null. */
function retryAfterS(res: Response): number | null {
  const value = res.headers.get("retry-after")?.trim() ?? "";
  return /^[0-9]{1,6}$/.test(value) ? Number(value) : null;
}

/**
 * The parse's layout for a generation (its lines and their boxes), for the field boxes on the
 * page image (follow-up 299), read from `GET /documents/{id}/layout?generation=N`.
 *
 * `ifNoneMatch` is the ETag the browser holds for this document and generation
 * (lib/layout-cache.ts; follow-up 542), forwarded only when it is one the API could have sent.
 * The API answers a match with a 304 after its tenant check and before any store read, so it
 * isn't counted against the read limit; this then returns `notModified`. A 200 comes back with
 * its ETag for the browser to hold.
 *
 * The API answers 409 when parse stored no layout for the generation (it hasn't run, or failed)
 * and 404 for a document the tenant doesn't have (or an API without the route): both are
 * `absent`, and the viewer says that no field outlines can be drawn. A 429 (the read limit) says
 * how long to wait. A line the API marks as unseen (`hidden`: by the parser, or off its page or
 * too small, as validate reads it) comes with its visible part only. Never throws for the API.
 */
export async function fetchLayout(
  documentId: string,
  generation: number,
  ifNoneMatch: string | null = null,
): Promise<LayoutOutcome> {
  const session = await sessionHeaders(); // outside the try: it may redirect to /sign-in
  const path = `/documents/${documentId}/layout?generation=${generation}`;
  const held = layoutEtag(ifNoneMatch);
  let res: Response;
  try {
    res = await fetch(`${config.apiUrl}${path}`, {
      cache: "no-store",
      headers: {
        accept: "application/json",
        ...(held !== null ? { "if-none-match": held } : {}),
        ...session,
      },
      signal: AbortSignal.timeout(LIST_TIMEOUT_MS),
    });
  } catch (cause) {
    console.error(`layout ${path} failed: ${String(cause)}`);
    return { ok: false, absent: false, message: "The Intake API didn’t answer." };
  }
  if (res.status === 304) {
    // Only an answer to the ETag sent: a 304 to a request without one is unexpected.
    if (held !== null) return { ok: true, notModified: true };
    console.error(`layout ${path}: the API answered 304 to a request without an ETag`);
    return { ok: false, absent: false, message: "The Intake API sent an unexpected answer." };
  }
  if (res.status === 429) {
    const wait = retryAfterS(res);
    return {
      ok: false,
      absent: false,
      message:
        wait === null
          ? "The Intake API’s read limit was reached; try again shortly."
          : `The Intake API’s read limit was reached; try again in ${wait} s.`,
    };
  }
  if (res.status === 409) {
    return { ok: false, absent: true, message: "Parse stored no layout for this generation." };
  }
  if (res.status === 404) {
    return {
      ok: false,
      absent: true,
      message: "The Intake API serves no layout for this document.",
    };
  }
  if (!res.ok) {
    console.error(`layout ${path}: the API answered ${res.status}`);
    return {
      ok: false,
      absent: false,
      message:
        res.status === 503
          ? "The Intake API is up, but its database is unreachable."
          : `The Intake API answered ${res.status}.`,
    };
  }
  let body: unknown = null;
  try {
    body = await res.json();
  } catch {
    // Not JSON: refused below.
  }
  const layout = parseLayout(body);
  // A layout of another generation than the one under review would put boxes on the wrong page.
  if (layout === null || (layout.generation !== null && layout.generation !== generation)) {
    return { ok: false, absent: false, message: "The Intake API sent an unexpected layout." };
  }
  return { ok: true, data: layout, etag: layoutEtag(res.headers.get("etag")) };
}
