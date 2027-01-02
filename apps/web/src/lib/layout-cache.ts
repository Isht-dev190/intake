/**
 * The review page's layout cache (follow-up 542). `GET /documents/{id}/layout` sends an ETag
 * naming the generation, its parse's generation and the stored layout's hash
 * (apps/api/src/intake_api/page_images.py), and answers a matching If-None-Match with a 304
 * before it reads the store, which the API's
 * read limit doesn't count. So the page viewer keeps the layouts it has been sent, keyed by
 * document and generation, in this tab's memory, and asks again with the ETag it holds: a
 * re-render, or a return to a document, costs a 304 instead of a counted read.
 *
 * A held layout is used only when the API answers 304 to this request: the API makes its tenant
 * check before it compares the ETag, so a layout this tab once read under another session is
 * never shown to a caller whose tenant lacks the document (a 404 drops it). Nothing is shown
 * from the cache when the API refuses or can't be reached. The cache is small and in memory
 * only: it holds untrusted document text and is never written to storage.
 *
 * No imports but types: the tests load this file directly (scripts/layout-cache.test.mjs).
 */

import type { Layout } from "./field-boxes";

// page_images.py: `"<LAYOUT_ETAG_VERSION>-<generation>-<parse generation>-<sha256>"` since
// layout-v2 (follow-up 920: the generation whose parse stored the layout, an earlier one after
// "extract again"); layout-v1 had no parse generation. The version is `layout-v<N>`, so a later
// version still matches.
export const LAYOUT_ETAG = /^"layout-v[0-9]{1,4}-[0-9]{1,10}(?:-[0-9]{1,10})?-[0-9a-f]{64}"$/;
// Layouts kept per tab: a reviewer moves between a handful of documents. A first value.
export const LAYOUT_CACHE_SIZE = 16;

/** What the server asked the API for a layout, as the Server Action returns it. */
export type LayoutAnswer =
  | { ok: true; data: Layout; etag: string | null }
  | { ok: true; notModified: true }
  | { ok: false; absent: boolean; message: string };

/** What the viewer shows. */
export type LayoutResult =
  | { ok: true; data: Layout }
  | { ok: false; absent: boolean; message: string };

type Held = { etag: string; data: Layout };

/** An ETag the API could have sent for a layout, or null. */
export function layoutEtag(value: unknown): string | null {
  return typeof value === "string" && LAYOUT_ETAG.test(value) ? value : null;
}

export class LayoutCache {
  readonly #entries = new Map<string, Held>();
  readonly #size: number;

  constructor(size: number = LAYOUT_CACHE_SIZE) {
    this.#size = Math.max(1, Math.floor(size));
  }

  static key(documentId: string, generation: number): string {
    return `${documentId.toLowerCase()}:${generation}`;
  }

  get size(): number {
    return this.#entries.size;
  }

  /** The held layout, marked as the most recently used. */
  get(documentId: string, generation: number): Held | undefined {
    const key = LayoutCache.key(documentId, generation);
    const held = this.#entries.get(key);
    if (held !== undefined) {
      this.#entries.delete(key);
      this.#entries.set(key, held);
    }
    return held;
  }

  /** Hold a layout the API sent with a usable ETag; the least recently used one goes first. */
  put(documentId: string, generation: number, etag: string, data: Layout): void {
    const key = LayoutCache.key(documentId, generation);
    this.#entries.delete(key);
    this.#entries.set(key, { etag, data });
    while (this.#entries.size > this.#size) {
      const oldest = this.#entries.keys().next().value;
      if (oldest === undefined) break;
      this.#entries.delete(oldest);
    }
  }

  delete(documentId: string, generation: number): void {
    this.#entries.delete(LayoutCache.key(documentId, generation));
  }
}

/**
 * Ask for a layout with the ETag held for it, and keep what comes back. A 304 shows the held
 * layout; a 200 replaces it (or, without a usable ETag, drops it); a refusal drops it, so a
 * document the caller can't see is never shown from the cache. A 304 for a layout no longer
 * held (another view evicted it meanwhile) is asked once more without an ETag.
 */
export async function loadLayout(
  cache: LayoutCache,
  documentId: string,
  generation: number,
  ask: (ifNoneMatch: string | null) => Promise<LayoutAnswer>,
): Promise<LayoutResult> {
  let held = cache.get(documentId, generation);
  let answer = await ask(held?.etag ?? null);
  if (answer.ok && "notModified" in answer) {
    held = cache.get(documentId, generation);
    if (held !== undefined) return { ok: true, data: held.data };
    answer = await ask(null);
    if (answer.ok && "notModified" in answer) {
      return { ok: false, absent: false, message: "The Intake API sent an unexpected answer." };
    }
  }
  if (!answer.ok) {
    cache.delete(documentId, generation);
    return answer;
  }
  const etag = layoutEtag(answer.etag);
  if (etag === null) cache.delete(documentId, generation);
  else cache.put(documentId, generation, etag, answer.data);
  return { ok: true, data: answer.data };
}
