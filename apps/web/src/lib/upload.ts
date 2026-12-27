/**
 * Uploads from the inbox (U1, maintainer decision of 2026-12-27): files dropped on or chosen in
 * `/documents` go one request each to this server's `/documents/upload` route, which forwards
 * them to `POST /documents` with the session (the API URL stays server-side).
 *
 * Each file gets its own `Idempotency-Key` (a random UUID) when it is added, and keeps it until
 * an answer settles it: a retry after a network error, a timeout, a 429 or a 503 sends the same
 * key, so an upload that reached the API before the connection dropped comes back as the same
 * document (200, `Idempotent-Replayed`) instead of a second one.
 *
 * Size and type are checked here first so a wrong file fails at once, but the API stays the
 * authority: it sniffs the bytes again and applies its own cap.
 *
 * The item functions are pure (`scripts/upload.test.mjs`); `sendUpload` needs a browser
 * (XMLHttpRequest, because fetch reports no upload progress).
 */

/** The API's default `upload_max_bytes` (apps/api settings.py: 20 MiB, settable up to 100 MiB). */
export const API_UPLOAD_MAX_BYTES = 20 * 1024 * 1024;
/**
 * Next.js buffers a request body for `src/proxy.ts` up to `proxyClientMaxBodySize` (10 MB by
 * default) and silently cuts the rest, so a larger upload through this server would arrive
 * truncated. Until that limit is raised (follow-up 289), files must fit under it.
 */
export const PROXY_BODY_MAX_BYTES = 10 * 1024 * 1024;
/** Room for the multipart boundary and part headers (the API allows 64 KiB too). */
export const MULTIPART_ALLOWANCE_BYTES = 64 * 1024;
/** The largest file the inbox sends. */
export const UPLOAD_MAX_BYTES = Math.min(
  API_UPLOAD_MAX_BYTES,
  PROXY_BODY_MAX_BYTES - MULTIPART_ALLOWANCE_BYTES,
);
/** How many uploads run at once (the API's write limit is 60 a minute per caller by default). */
export const UPLOAD_CONCURRENCY = 2;
/** A request that hasn't answered by then counts as a network failure and may be retried. */
export const UPLOAD_TIMEOUT_MS = 120_000;
/** How many leading bytes `sniffType` needs. */
export const SNIFF_BYTES = 12;

/** The header the browser sends to this server, and this server to the API. */
export const IDEMPOTENCY_HEADER = "Idempotency-Key";
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Whether a key is one this app makes (a UUID): the upload route refuses anything else. */
export function isUploadKey(value: string | null | undefined): value is string {
  return typeof value === "string" && UUID.test(value);
}

/** A fresh key for one file's upload (crypto.randomUUID). */
export function newUploadKey(): string {
  return crypto.randomUUID();
}

/** For the file picker's `accept`: a hint to the browser only, never a check. */
export const ACCEPT =
  ".pdf,.png,.jpg,.jpeg,.tif,.tiff,.webp,application/pdf,image/png,image/jpeg,image/tiff,image/webp";
export const ACCEPTED_WORDS = "PDF, PNG, JPEG, TIFF or WebP";

/**
 * The file's type from its leading bytes, as the API's `uploads.sniff_content_type` decides it;
 * null when it isn't an accepted format. The name and the browser's type play no part.
 */
export function sniffType(head: Uint8Array): string | null {
  const starts = (...bytes: number[]) => bytes.every((b, i) => head[i] === b);
  if (starts(0x25, 0x50, 0x44, 0x46, 0x2d)) return "application/pdf"; // %PDF-
  if (starts(0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a)) return "image/png";
  if (starts(0xff, 0xd8, 0xff)) return "image/jpeg";
  if (starts(0x49, 0x49, 0x2a, 0x00) || starts(0x4d, 0x4d, 0x00, 0x2a)) return "image/tiff";
  const riff = starts(0x52, 0x49, 0x46, 0x46); // RIFF....WEBP
  if (riff && head.length >= 12 && [0x57, 0x45, 0x42, 0x50].every((b, i) => head[8 + i] === b)) {
    return "image/webp";
  }
  return null;
}

/** A size in words: bytes below 1 KiB, else KiB or MiB with one decimal. */
export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
}

/** Why a file isn't sent, or null when it may be. */
export function checkFile(size: number, head: Uint8Array): string | null {
  if (size === 0) return "The file is empty.";
  if (size > UPLOAD_MAX_BYTES) {
    return `${formatBytes(size)} is over the ${formatBytes(UPLOAD_MAX_BYTES)} the inbox can send.`;
  }
  if (sniffType(head) === null) {
    return `Not a ${ACCEPTED_WORDS} file: its first bytes don’t match any of them.`;
  }
  return null;
}

export type UploadState = "checking" | "queued" | "uploading" | "done" | "refused" | "failed";

/** One file in the upload list. `key` stays the same through every retry of this file. */
export type UploadItem = {
  id: string;
  name: string;
  size: number;
  key: string;
  state: UploadState;
  /** 0..1 while uploading, when the browser reports it. */
  progress: number | null;
  message: string | null;
  documentId: string | null;
  statusLabel: string | null;
  replayed: boolean;
  retryAfterS: number | null;
  attempts: number;
};

export function newItem(id: string, name: string, size: number, key: string): UploadItem {
  return {
    id,
    name,
    size,
    key,
    state: "checking",
    progress: null,
    message: null,
    documentId: null,
    statusLabel: null,
    replayed: false,
    retryAfterS: null,
    attempts: 0,
  };
}

/** After the client-side check: refused with its reason, or queued. */
export function itemChecked(item: UploadItem, problem: string | null): UploadItem {
  return problem === null
    ? { ...item, state: "queued" }
    : { ...item, state: "refused", message: `${problem} Nothing was sent.` };
}

export function itemStarted(item: UploadItem): UploadItem {
  return { ...item, state: "uploading", progress: 0, message: null, attempts: item.attempts + 1 };
}

export function itemProgress(item: UploadItem, progress: number): UploadItem {
  return item.state === "uploading" ? { ...item, progress } : item;
}

/** What this server's upload route answered (or that it didn't). */
export type UploadAnswer =
  | { ok: true; documentId: string; statusLabel: string; replayed: boolean }
  | { ok: false; message: string; retryable: boolean; retryAfterS: number | null };

export function itemAnswered(item: UploadItem, answer: UploadAnswer): UploadItem {
  if (answer.ok) {
    return {
      ...item,
      state: "done",
      progress: null,
      message: null,
      documentId: answer.documentId,
      statusLabel: answer.statusLabel,
      replayed: answer.replayed,
      retryAfterS: null,
    };
  }
  return {
    ...item,
    state: answer.retryable ? "failed" : "refused",
    progress: null,
    message: answer.message,
    retryAfterS: answer.retryAfterS,
  };
}

/**
 * Send a failed upload again: queued with the same key, so the API replays the document if the
 * first try reached it. Only a retryable failure can be retried; anything else is unchanged.
 */
export function itemRetried(item: UploadItem): UploadItem {
  if (item.state !== "failed") return item;
  return { ...item, state: "queued", message: null, retryAfterS: null };
}

/** Whether a row is finished (nothing more will happen to it). */
export function isFinished(item: Pick<UploadItem, "state">): boolean {
  return item.state === "done" || item.state === "refused";
}

/**
 * Whether leaving the page would lose work: a row still checking, queued or uploading, or a
 * failed one, whose key (the only safe way to retry it) lives only in this page (review of
 * wave 11). The panel warns before unload while this holds and opens finished documents in a
 * new tab.
 */
export function holdsUnsentWork(items: readonly Pick<UploadItem, "state">[]): boolean {
  return items.some((i) => !isFinished(i));
}

/**
 * The route's JSON answer, read defensively: anything without the expected shape is a failure
 * that may be retried (a proxy or server error page, not the route).
 */
export function parseUploadAnswer(status: number, body: string): UploadAnswer {
  let json: unknown = null;
  try {
    json = JSON.parse(body);
  } catch {
    // not JSON: decided below by the status
  }
  const v = typeof json === "object" && json !== null ? (json as Record<string, unknown>) : {};
  if (
    status >= 200 &&
    status < 300 &&
    v.ok === true &&
    typeof v.documentId === "string" &&
    UUID.test(v.documentId) &&
    typeof v.statusLabel === "string"
  ) {
    return {
      ok: true,
      documentId: v.documentId,
      statusLabel: v.statusLabel,
      replayed: v.replayed === true,
    };
  }
  if (v.ok === false && typeof v.message === "string" && typeof v.retryable === "boolean") {
    const after = v.retryAfterS;
    return {
      ok: false,
      message: v.message,
      retryable: v.retryable,
      retryAfterS: typeof after === "number" && Number.isSafeInteger(after) ? after : null,
    };
  }
  return {
    ok: false,
    message: `This server answered ${status} without a usable reply. It is safe to retry: the same key is sent.`,
    retryable: true,
    retryAfterS: null,
  };
}

/** The first bytes of a file, for `checkFile`. */
export async function readHead(file: Blob): Promise<Uint8Array> {
  return new Uint8Array(await file.slice(0, SNIFF_BYTES).arrayBuffer());
}

/**
 * POST one file to this server's upload route with its key; `onProgress` gets 0..1 as the
 * browser sends it. Never rejects: a dropped connection or a timeout is a retryable failure.
 */
export function sendUpload(
  file: File,
  key: string,
  onProgress: (fraction: number) => void,
): Promise<UploadAnswer> {
  return new Promise((resolve) => {
    const xhr = new XMLHttpRequest();
    const lost = (why: string): UploadAnswer => ({
      ok: false,
      message: `${why} The upload may or may not have reached the API; retrying sends the same key, so it can’t create a second document.`,
      retryable: true,
      retryAfterS: null,
    });
    xhr.open("POST", "/documents/upload");
    xhr.timeout = UPLOAD_TIMEOUT_MS;
    xhr.setRequestHeader(IDEMPOTENCY_HEADER, key);
    xhr.setRequestHeader("accept", "application/json");
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable && event.total > 0) onProgress(event.loaded / event.total);
    };
    xhr.onload = () => resolve(parseUploadAnswer(xhr.status, xhr.responseText));
    xhr.onerror = () => resolve(lost("The connection to this server failed."));
    xhr.ontimeout = () =>
      resolve(lost(`No answer within ${UPLOAD_TIMEOUT_MS / 1000} seconds.`));
    xhr.onabort = () => resolve(lost("The upload was stopped."));
    const form = new FormData();
    form.append("file", file, file.name);
    xhr.send(form);
  });
}
