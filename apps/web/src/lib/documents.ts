/**
 * Server-side writes to a document (U1, U2; maintainer decisions of 2026-12-27): upload,
 * retry a failed stage and reprocess, each forwarded to the Intake API with the session. Called
 * only from Server Actions (`app/documents/actions.ts`) and the upload route
 * (`app/documents/upload/route.ts`); the browser never sees the API URL.
 *
 * Every answer becomes an outcome in plain words, not an exception: a 409 from the generation
 * guard says what changed, a 429 says when to try again. The API's `detail` is its own text,
 * shown after ours; document data never reaches a message.
 */

import type { DocumentSummary } from "@/lib/api";
import { sessionHeaders } from "@/lib/auth";
import { config } from "@/lib/config";
import { IDEMPOTENCY_HEADER, UPLOAD_TIMEOUT_MS } from "@/lib/upload";

const TIMEOUT_MS = 5000;
/** The server's own wait for the API: below the browser's, so the browser hears why. */
const UPLOAD_API_TIMEOUT_MS = UPLOAD_TIMEOUT_MS - 10_000;
/** Longest API `detail` shown; the rest is cut. */
const DETAIL_MAX = 300;

export type FailureKind =
  | "conflict"
  | "signed_out"
  | "not_found"
  | "invalid"
  | "too_large"
  | "unsupported"
  | "rate_limited"
  | "unavailable"
  | "timeout"
  | "unreachable"
  | "failed";

export type Failure = {
  kind: FailureKind;
  message: string;
  /** The API's status, null when it didn't answer. */
  status: number | null;
  /** Whether sending the same request again may work (and, for an upload, is safe). */
  retryable: boolean;
  retryAfterS: number | null;
};

export type WriteOutcome =
  | { ok: true; document: DocumentSummary; replayed: boolean }
  | { ok: false; failure: Failure };

export type Action = "upload" | "retry" | "reprocess";

/** The API's `detail` when it is a string (FastAPI's HTTPException), cut to a readable length. */
function detailOf(json: unknown): string | null {
  const detail = (json as { detail?: unknown } | null)?.detail;
  if (typeof detail !== "string" || detail.trim() === "") return null;
  return detail.length > DETAIL_MAX ? `${detail.slice(0, DETAIL_MAX)}…` : detail;
}

function retryAfterOf(header: string | null): number | null {
  if (header === null || !/^\d{1,6}$/.test(header.trim())) return null;
  return Number(header.trim());
}

const NOTHING: Record<Action, string> = {
  upload: "Nothing was created.",
  retry: "Nothing was retried.",
  reprocess: "Nothing was reprocessed.",
};

/** The 409s of the generation guard and the queue check (documents.py), in plain words. */
function conflictMessage(action: Action, detail: string | null): string {
  if (action === "retry" && detail === "a job for that stage is already queued") {
    return "Nothing was retried: a job for that stage is already queued and runs on its own.";
  }
  if (action === "retry") {
    return "Nothing was retried: the document changed since this page loaded (it was reprocessed, or its stage is no longer failed). The page now shows its current state.";
  }
  if (action === "reprocess") {
    return "Nothing was reprocessed: the document moved to a newer generation since this page loaded, or it has no parse output to extract from yet. The page now shows its current state.";
  }
  return `The API refused the upload as a conflict${detail ? ` (${detail})` : ""}. ${NOTHING[action]}`;
}

/** An API answer other than success, as a failure in plain words. */
export function failureFor(
  action: Action,
  status: number,
  detail: string | null,
  retryAfterS: number | null,
): Failure {
  const base = { status, retryAfterS: null as number | null };
  const said = detail ? ` The API said: “${detail}”.` : "";
  switch (status) {
    case 401:
    case 403:
      // The route's cookie check let the request through, but the API refused the session (it
      // expired or was revoked): sending it again can't work until the person signs in again.
      return {
        ...base,
        kind: "signed_out",
        retryable: false,
        message: `The API refused this browser’s session (it may have expired). Sign in again, then try again. ${NOTHING[action]}`,
      };
    case 404:
      return {
        ...base,
        kind: "not_found",
        retryable: false,
        message: "The document doesn’t exist in this workspace (or no longer does).",
      };
    case 409:
      return { ...base, kind: "conflict", retryable: false, message: conflictMessage(action, detail) };
    case 413:
      return {
        ...base,
        kind: "too_large",
        retryable: false,
        message: `The file is over the API’s upload cap.${said} ${NOTHING[action]}`,
      };
    case 415:
      return {
        ...base,
        kind: "unsupported",
        retryable: false,
        message: `The API checked the file’s bytes: it isn’t a PDF, PNG, JPEG, TIFF or WebP file. ${NOTHING[action]}`,
      };
    case 400:
    case 411:
    case 422:
      return {
        ...base,
        kind: "invalid",
        retryable: false,
        message: `The API refused the request.${said} ${NOTHING[action]}`,
      };
    case 429:
      return {
        ...base,
        kind: "rate_limited",
        retryable: true,
        retryAfterS,
        message: `Too many changes in a short time${
          retryAfterS !== null ? `: try again in ${retryAfterS} s` : ""
        }. ${NOTHING[action]}`,
      };
    case 503:
      return {
        ...base,
        kind: "unavailable",
        retryable: true,
        retryAfterS,
        message: `The Intake API is up, but its database, object store or write slots are unavailable. ${NOTHING[action]}`,
      };
    default:
      return {
        ...base,
        kind: "failed",
        retryable: status >= 500,
        message: `The Intake API answered ${status}. ${NOTHING[action]}`,
      };
  }
}

function isDocument(value: unknown): value is DocumentSummary {
  if (typeof value !== "object" || value === null) return false;
  const v = value as Record<string, unknown>;
  return (
    typeof v.id === "string" &&
    typeof v.generation === "number" &&
    typeof v.position === "string" &&
    typeof v.status_label === "string"
  );
}

async function send(
  action: Action,
  path: string,
  init: { body: BodyInit; headers: Record<string, string> },
  timeoutMs: number,
): Promise<WriteOutcome> {
  const session = await sessionHeaders(); // outside the try: it may redirect to /sign-in
  let res: Response;
  try {
    res = await fetch(`${config.apiUrl}${path}`, {
      method: "POST",
      cache: "no-store",
      headers: { accept: "application/json", ...init.headers, ...session },
      body: init.body,
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch (cause) {
    const timedOut = cause instanceof DOMException && cause.name === "TimeoutError";
    console.error(`documents API POST ${path} failed: ${String(cause)}`);
    // A lost connection can come after the API committed (a reset on the answer), so neither
    // failure says nothing happened (review of wave 11).
    const unsure =
      action === "upload"
        ? "It may or may not have been stored; retrying sends the same key, so it can’t create a second document."
        : "The change may or may not have been made; the page shows the current state when it reloads.";
    return {
      ok: false,
      failure: timedOut
        ? {
            kind: "timeout",
            status: null,
            retryable: true,
            retryAfterS: null,
            message: `The Intake API didn’t answer within ${timeoutMs / 1000} seconds. ${unsure}`,
          }
        : {
            kind: "unreachable",
            status: null,
            retryable: true,
            retryAfterS: null,
            message: `The Intake API can’t be reached, or the connection dropped. ${unsure}`,
          },
    };
  }
  let json: unknown = null;
  try {
    json = await res.json();
  } catch {
    // an empty or non-JSON body: the status alone decides
  }
  if (res.ok && isDocument(json)) {
    return { ok: true, document: json, replayed: res.headers.get("idempotent-replayed") === "true" };
  }
  if (res.ok) {
    return {
      ok: false,
      failure: {
        kind: "failed",
        status: res.status,
        retryable: false,
        retryAfterS: null,
        message: `The Intake API answered ${res.status} without a document.`,
      },
    };
  }
  if (res.status >= 500) console.error(`documents API POST ${path} answered ${res.status}`);
  return {
    ok: false,
    failure: failureFor(action, res.status, detailOf(json), retryAfterOf(res.headers.get("retry-after"))),
  };
}

/** Run a dead stage again (`POST /documents/<id>/retry`), guarded by the generation shown. */
export async function retryStage(id: string, generation: number): Promise<WriteOutcome> {
  return send(
    "retry",
    `/documents/${id}/retry`,
    { body: JSON.stringify({ generation }), headers: { "content-type": "application/json" } },
    TIMEOUT_MS,
  );
}

/** Start a new generation from `received` (parse again) or `parsed` (extract again). */
export async function reprocessDocument(
  id: string,
  generation: number,
  fromPosition: "received" | "parsed",
): Promise<WriteOutcome> {
  return send(
    "reprocess",
    `/documents/${id}/reprocess`,
    {
      body: JSON.stringify({ from_position: fromPosition, generation }),
      headers: { "content-type": "application/json" },
    },
    TIMEOUT_MS,
  );
}

/** Upload one file (`POST /documents`) with the browser's key for it. */
export async function uploadDocument(file: Blob, filename: string, key: string): Promise<WriteOutcome> {
  const form = new FormData();
  form.append("file", file, filename);
  return send(
    "upload",
    "/documents",
    { body: form, headers: { [IDEMPOTENCY_HEADER]: key } },
    UPLOAD_API_TIMEOUT_MS,
  );
}
