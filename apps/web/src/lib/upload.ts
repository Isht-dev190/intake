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

import type { AccountState } from "@/lib/whoami";

/** The API's default `upload_max_bytes` (apps/api settings.py: 20 MiB, settable up to 100 MiB). */
export const API_UPLOAD_MAX_BYTES = 20 * 1024 * 1024;
/** The most the API's `upload_max_bytes` can be set to (settings.py's bound). */
export const API_UPLOAD_CAP_LIMIT = 100 * 1024 * 1024;
/**
 * The path of this server's upload route. `src/proxy.ts` leaves it out of its matcher: Next.js
 * buffers a body for the proxy only up to `proxyClientMaxBodySize` (10 MB by default) and
 * silently cuts the rest (seen on a `next start` probe, 2026-12-27), so a larger upload through
 * the proxy arrived truncated. The route applies the proxy's session and Host rule itself, and
 * its body is then read straight from the request (follow-up 289).
 */
export const UPLOAD_PATH = "/documents/upload";
/**
 * The inbox's cap for the account the header read (`lib/account.ts` `readAccount`), so the
 * page asks `/whoami` once per render (follow-up 333): signed in, from that same answer; with no
 * session (the loopback dev tenant, where `readAccount` makes no call), from `ask` (lib/api.ts
 * `getUploadCap`); when the API couldn't say who is signed in, the default.
 */
export async function capForAccount(
  state: AccountState,
  ask: () => Promise<number>,
): Promise<number> {
  if (state.kind === "signed_in") return uploadCapFrom({ upload_max_bytes: state.who.uploadMaxBytes });
  if (state.kind === "signed_out") return ask();
  return UPLOAD_MAX_BYTES;
}

/** Room for the multipart boundary and part headers (the API allows 64 KiB too). */
export const MULTIPART_ALLOWANCE_BYTES = 64 * 1024;
/**
 * The largest file the inbox sends when the API doesn't say: the API's default cap. The API
 * reports its own cap on `GET /whoami` (`upload_max_bytes`, follow-up 333), which the inbox and
 * the upload route use instead (`uploadCapFrom`, lib/api.ts `getUploadCap`).
 */
export const UPLOAD_MAX_BYTES = API_UPLOAD_MAX_BYTES;
/** The largest request body the upload route reads for a file of up to `maxBytes`. */
export function uploadBodyMaxBytes(maxBytes: number = UPLOAD_MAX_BYTES): number {
  return maxBytes + MULTIPART_ALLOWANCE_BYTES;
}
/** The default cap's body bound: one file plus its multipart framing. */
export const UPLOAD_BODY_MAX_BYTES = uploadBodyMaxBytes(UPLOAD_MAX_BYTES);

/**
 * The cap a `/whoami` answer reports (`upload_max_bytes`): a whole number of bytes from 1 to the
 * API's own bound. Anything else (absent, an older API, a string, a fraction, a value past the
 * bound) is not trusted, and the API's default is used instead.
 */
export function uploadCapFrom(body: unknown): number {
  if (typeof body !== "object" || body === null) return UPLOAD_MAX_BYTES;
  const value = (body as Record<string, unknown>).upload_max_bytes;
  return typeof value === "number" &&
    Number.isSafeInteger(value) &&
    value > 0 &&
    value <= API_UPLOAD_CAP_LIMIT
    ? value
    : UPLOAD_MAX_BYTES;
}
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

/** Why a file isn't sent, or null when it may be; `maxBytes` is the API's cap. */
export function checkFile(
  size: number,
  head: Uint8Array,
  maxBytes: number = UPLOAD_MAX_BYTES,
): string | null {
  if (size === 0) return "The file is empty.";
  if (size > maxBytes) {
    return `${formatBytes(size)} is over the ${formatBytes(maxBytes)} the inbox can send.`;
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
  /** The refusal was a missing or ended session: the row offers Sign in again (follow-up 320). */
  signIn: boolean;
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
    signIn: false,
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
  | {
      ok: false;
      message: string;
      retryable: boolean;
      retryAfterS: number | null;
      /** No session, or the API refused it (401/403): signing in again is the way on. */
      signIn: boolean;
    };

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
      signIn: false,
    };
  }
  return {
    ...item,
    state: answer.retryable ? "failed" : "refused",
    progress: null,
    message: answer.message,
    retryAfterS: answer.retryAfterS,
    signIn: answer.signIn,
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

/**
 * The inbox is shown to the account that added the row again (`upload-store` `claim`): a row
 * refused for want of a session (follow-up 320) can now be retried, with its first key.
 * Anything else is unchanged.
 */
export function itemSignedIn(item: UploadItem): UploadItem {
  if (!item.signIn || item.state !== "refused") return item;
  return { ...item, state: "failed", signIn: false, message: "Signed in again: retry to upload it." };
}

/** Whether a row is finished (nothing more will happen to it). */
export function isFinished(item: Pick<UploadItem, "state">): boolean {
  return item.state === "done" || item.state === "refused";
}

/**
 * Whether leaving the page would lose work: a row still checking, queued or uploading, or a
 * failed one, whose key (the only safe way to retry it) lives only in this page's memory
 * (review of wave 11). In-app moves keep the rows (`lib/upload-store.ts`, follow-up 316); a
 * reload or a closed tab doesn't, so the panel warns before unload while this holds.
 */
export function holdsUnsentWork(items: readonly Pick<UploadItem, "state">[]): boolean {
  return items.some((i) => !isFinished(i));
}

function rows(count: number): string {
  return `${count} upload ${count === 1 ? "row" : "rows"}`;
}

/**
 * What an explicit sign-out would drop (follow-up 334): sign-out empties this tab's upload rows
 * (`app/sign-in/forget-uploads.tsx`), so the Sign out buttons say this first and ask again.
 * Null when every row is finished (or there are none): signing out loses nothing then. Counts
 * only, never file names: the rows may be another account's that used this tab.
 */
export function signOutWarning(items: readonly Pick<UploadItem, "state">[]): string | null {
  let sending = 0;
  let waiting = 0;
  let failed = 0;
  for (const item of items) {
    if (item.state === "uploading") sending += 1;
    else if (item.state === "checking" || item.state === "queued") waiting += 1;
    else if (item.state === "failed") failed += 1;
  }
  const total = sending + waiting + failed;
  if (total === 0) return null;
  const parts = [
    sending > 0 ? `${sending} still sending` : null,
    waiting > 0 ? `${waiting} waiting to send` : null,
    failed > 0 ? `${failed} failed` : null,
  ].filter((part): part is string => part !== null);
  const late =
    sending > 0
      ? " An upload still sending may reach the API anyway: it would show in the inbox, not as a row."
      : "";
  return `Signing out drops ${rows(total)} in this tab that ${total === 1 ? "isn’t" : "aren’t"} finished (${parts.join(", ")}), and the keys a retry would need.${late}`;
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
      signIn: v.signIn === true,
    };
  }
  return {
    ok: false,
    message: `This server answered ${status} without a usable reply. It is safe to retry: the same key is sent.`,
    retryable: true,
    retryAfterS: null,
    signIn: false,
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
      signIn: false,
    });
    xhr.open("POST", UPLOAD_PATH);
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
