/**
 * Server-side calls to the Google Drive intake API (apps/api/src/intake_api/drive.py; S6.2,
 * ADR 0024). Only this route's page and Server Actions call these, with the browser's session
 * forwarded as a bearer token, so the API URL and the token stay server-side.
 *
 * Connecting is the exception: the browser opens the API's own connect route (`connect_url`)
 * itself, never through this server, because the connect route sets a one-use binding cookie
 * that Google's redirect back to the API's callback must carry, and a cookie lands only in the
 * browser that received the response.
 */

import { connection } from "next/server";

import { ApiError } from "@/lib/api";
import { sessionHeaders } from "@/lib/auth";
import { config } from "@/lib/config";

export type ConnectionStatus = "active" | "reconnect_needed" | "failed" | "disconnected";
export type RevokeStatus = "pending" | "revoked" | "failed" | "superseded" | "skipped_shared";

/** Mirrors drive.py `ConnectionOut`. */
export type DriveConnection = {
  id: string;
  status: ConnectionStatus;
  scope: string;
  folder_id: string | null;
  next_poll_at: string;
  last_polled_at: string | null;
  last_success_at: string | null;
  consecutive_failures: number;
  last_error_class: string | null;
  documents_created: number;
  created_at: string;
  disconnected_at: string | null;
  revoke_status: RevokeStatus | null;
};

/** Mirrors drive.py `DriveStatus`. */
export type DriveStatus = {
  configured: boolean;
  scope: string;
  connect_url: string | null;
  connection: DriveConnection | null;
  files_refused: number | null;
  action: string | null;
};

export type DriveOutcome = { ok: true; status: DriveStatus | null } | { ok: false; message: string };

const BASE = "/integrations/google-drive";
const TIMEOUT_MS = 5000;

/** The connection's status; throws ApiError (shown by error.tsx) when the API can't answer. */
export async function getDriveStatus(): Promise<DriveStatus> {
  await connection();
  const session = await sessionHeaders(); // outside the try: it may redirect to /sign-in
  let res: Response;
  try {
    res = await fetch(`${config.apiUrl}${BASE}`, {
      cache: "no-store",
      headers: { accept: "application/json", ...session },
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  } catch (cause) {
    throw new ApiError(`Intake API unreachable at ${config.apiUrl} (${String(cause)})`, null);
  }
  if (res.status === 404) {
    throw new ApiError("This Intake API has no Google Drive routes", 404);
  }
  if (!res.ok) throw new ApiError(`Intake API answered ${res.status} for ${BASE}`, res.status);
  return (await res.json()) as DriveStatus;
}

function detailText(body: unknown): string | null {
  if (typeof body === "object" && body !== null && "detail" in body) {
    const detail = (body as { detail: unknown }).detail;
    if (typeof detail === "string") return detail;
  }
  return null;
}

const UNCHANGED = "Nothing was changed.";

async function change(
  method: "PUT" | "POST" | "DELETE",
  path: string,
  body?: unknown,
): Promise<DriveOutcome> {
  const session = await sessionHeaders(); // outside the try: it may redirect to /sign-in
  let res: Response;
  try {
    res = await fetch(`${config.apiUrl}${BASE}${path}`, {
      method,
      cache: "no-store",
      headers: {
        accept: "application/json",
        ...(body === undefined ? {} : { "content-type": "application/json" }),
        ...session,
      },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  } catch (cause) {
    const timedOut = cause instanceof DOMException && cause.name === "TimeoutError";
    console.error(`drive API ${method} ${path} failed: ${String(cause)}`);
    return {
      ok: false,
      message: timedOut
        ? `The Intake API didn’t answer within ${TIMEOUT_MS / 1000} seconds; reload to see whether the change landed.`
        : `The Intake API can’t be reached. ${UNCHANGED}`,
    };
  }
  let json: unknown = null;
  try {
    json = await res.json();
  } catch {
    // 204, or a body that isn't JSON: the status alone decides.
  }
  if (res.ok) return { ok: true, status: (json as DriveStatus | null) ?? null };
  const detail = detailText(json);
  switch (res.status) {
    case 404:
      return { ok: false, message: "There is no Google Drive connection now. Reload the page." };
    case 409:
      return { ok: false, message: detail ?? "The connection changed; reload the page." };
    case 422:
      return { ok: false, message: `The API refused the value. ${UNCHANGED}` };
    case 429:
      return { ok: false, message: detail ?? "Too many changes at once; wait, then try again." };
    case 503:
      return {
        ok: false,
        message: `The Intake API is up, but its database is unreachable. ${UNCHANGED}`,
      };
    default:
      console.error(`drive API ${method} ${path} answered ${res.status}`);
      return { ok: false, message: `The Intake API answered ${res.status}. ${UNCHANGED}` };
  }
}

export async function chooseFolder(folderId: string): Promise<DriveOutcome> {
  return change("PUT", "/folder", { folder_id: folderId });
}

export async function retryDrive(): Promise<DriveOutcome> {
  return change("POST", "/retry");
}

export async function disconnectDrive(): Promise<DriveOutcome> {
  return change("DELETE", "");
}
