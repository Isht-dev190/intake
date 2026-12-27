/**
 * Server-side calls for the page image beside the review form (U4): the page list
 * (GET /documents/{id}/pages) and one page's image (GET /documents/{id}/pages/{n}/image;
 * apps/api/src/intake_api/page_images.py). Only the review Server Action and the page-image
 * route call these, so the API URL never reaches the browser. Each takes the session first
 * (`sessionHeaders`): the API makes the one tenant check.
 */

import { sessionHeaders } from "@/lib/auth";
import { config } from "@/lib/config";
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
