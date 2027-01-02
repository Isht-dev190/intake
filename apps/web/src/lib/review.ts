/**
 * Server-side calls to the review-queue API (apps/api/src/intake_api/review.py). Only the
 * review page's Server Actions call these, so the API URL never reaches the browser.
 *
 * Every call returns an outcome instead of throwing: the review screen shows each failure
 * plainly (API down, stale or claimed task, schema error next to the field) and keeps working.
 * Receipt values in a task are untrusted document data; the browser renders them as text.
 */

import { sessionHeaders } from "@/lib/auth";
import { config } from "@/lib/config";
import type { DocumentResult } from "@/lib/api";
import type { AddOn, LineItem } from "@/lib/receipt";

// `superseded`: closed by a reprocess of the document (migration 0010), not by a reviewer.
export type TaskStatus = "open" | "approved" | "rejected" | "superseded";

export type ReviewTask = {
  id: string;
  document_id: string;
  generation: number;
  status: TaskStatus;
  claimed_by: string | null;
  claimed_at: string | null;
  decided_by: string | null;
  decided_at: string | null;
  reason: string | null;
  created_at: string;
  updated_at: string;
  // True once a reviewer changed a field: `receipt` is then the corrected one.
  corrected: boolean;
  // The receipt as the reviewer sees it now: the corrected one, else the extraction's output.
  receipt: Record<string, unknown>;
};

export type ReviewEdit = {
  field_path: string;
  old_value: unknown;
  new_value: unknown;
  editor: string;
  created_at: string;
};

export type TaskDetail = {
  task: ReviewTask;
  // The document's current result; `extraction` is the model's output, never the reviewer's.
  result: DocumentResult;
  edits: ReviewEdit[];
  // An open task whose document was reprocessed since: it can no longer be decided.
  stale: boolean;
};

/** One field change: `total`, `line_items/0/price`, `line_items/0/add_ons/1/price`, or a whole
 * list (`line_items`, `line_items/0/add_ons`). */
export type FieldEdit = { path: string; value: string | null | LineItem[] | AddOn[] };

/** A schema or input problem; `path` is the edit path it belongs to, when known. */
export type FieldProblem = { path: string | null; message: string };

export type ReviewFailure =
  | { kind: "unreachable"; message: string }
  | { kind: "signed_out"; message: string }
  | { kind: "timeout"; message: string }
  | { kind: "unavailable"; message: string }
  | { kind: "not_found"; message: string }
  | { kind: "conflict"; message: string }
  | { kind: "invalid"; message: string; problems: FieldProblem[] }
  | { kind: "failed"; message: string };

export type ReviewOutcome<T> = { ok: true; data: T } | { ok: false; failure: ReviewFailure };

const TIMEOUT_MS = 5000;

function detailText(body: unknown): string | null {
  if (typeof body === "object" && body !== null && "detail" in body) {
    const detail = (body as { detail: unknown }).detail;
    if (typeof detail === "string") return detail;
  }
  return null;
}

const EDIT_PATH = /^[a-z_]+(\/([a-z_]+|[0-9]{1,4}))*$/;

/** 422 details as problems: FastAPI's `[{loc, msg}]` (request or Receipt schema) or a string. */
function problemsOf(body: unknown, edits: readonly FieldEdit[]): FieldProblem[] {
  const detail =
    typeof body === "object" && body !== null && "detail" in body
      ? (body as { detail: unknown }).detail
      : null;
  if (typeof detail === "string") {
    // `total: no such field` names its path; `edits overlap: one per field` names none.
    const head = detail.split(":", 1)[0];
    return [{ path: EDIT_PATH.test(head) && head !== "edits" ? head : null, message: detail }];
  }
  if (!Array.isArray(detail)) return [{ path: null, message: "The API refused the request" }];
  return detail.map((item: unknown) => {
    const entry = typeof item === "object" && item !== null ? (item as Record<string, unknown>) : {};
    const loc = Array.isArray(entry.loc) ? entry.loc.map(String) : [];
    // Pydantic starts a validator's own message with "Value error, ".
    const message =
      typeof entry.msg === "string" ? entry.msg.replace(/^Value error, /, "") : "Invalid value";
    if (loc[0] === "body") {
      // A request field: `["body", "edits", 3, "value"]` belongs to the fourth edit sent.
      if (loc[1] === "edits" && loc[2] !== undefined && edits[Number(loc[2])]) {
        return { path: edits[Number(loc[2])].path, message };
      }
      return { path: loc[1] ?? null, message };
    }
    // A Receipt schema error, located in the receipt: `["line_items", 0, "price"]`.
    return { path: loc.length > 0 ? loc.join("/") : null, message };
  });
}

async function call<T>(
  method: "GET" | "POST",
  path: string,
  body?: unknown,
  edits: readonly FieldEdit[] = [],
): Promise<ReviewOutcome<T>> {
  const session = await sessionHeaders(); // outside the try: it may redirect to /sign-in
  let res: Response;
  try {
    res = await fetch(`${config.apiUrl}${path}`, {
      method,
      cache: "no-store",
      headers: {
        accept: "application/json",
        ...(body ? { "content-type": "application/json" } : {}),
        ...session,
      },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  } catch (cause) {
    const timedOut = cause instanceof DOMException && cause.name === "TimeoutError";
    console.error(`review API ${method} ${path} failed: ${String(cause)}`);
    return {
      ok: false,
      failure: timedOut
        ? {
            kind: "timeout",
            message: `The Intake API didn’t answer within ${TIMEOUT_MS / 1000} seconds.`,
          }
        : { kind: "unreachable", message: `The Intake API can’t be reached at ${config.apiUrl}.` },
    };
  }
  let json: unknown = null;
  try {
    json = await res.json();
  } catch {
    // An empty or non-JSON body: the status alone decides.
  }
  if (res.ok) return { ok: true, data: json as T };
  const text = detailText(json);
  switch (res.status) {
    case 401:
    case 403:
      // The API refused this browser's session (it expired or was revoked): the screen offers
      // Sign in instead of a retry that can't work (follow-up 850).
      return {
        ok: false,
        failure: {
          kind: "signed_out",
          message: "The API refused this browser’s session (it may have expired).",
        },
      };
    case 404:
      return {
        ok: false,
        failure: { kind: "not_found", message: text ?? "The review task doesn’t exist." },
      };
    case 409:
      return {
        ok: false,
        failure: { kind: "conflict", message: text ?? "The task changed since it was shown." },
      };
    case 422:
      return {
        ok: false,
        failure: {
          kind: "invalid",
          message: "The API refused the change; nothing was saved.",
          problems: problemsOf(json, edits),
        },
      };
    case 503:
      return {
        ok: false,
        failure: {
          kind: "unavailable",
          message: "The Intake API is up, but its database is unreachable.",
        },
      };
    default:
      console.error(`review API ${method} ${path} answered ${res.status}`);
      return {
        ok: false,
        failure: { kind: "failed", message: `The Intake API answered ${res.status}.` },
      };
  }
}

// `reviewer`: the self-reported name on the dev tenant; `undefined` when signed in, so the API
// records the account (`user:<id>`) and the field is left out of the request.
export async function claimNext(reviewer: string | undefined) {
  return call<{ task: TaskDetail | null }>("POST", "/review/next", { reviewer });
}

export async function getTask(taskId: string) {
  return call<TaskDetail>("GET", `/review/tasks/${taskId}`);
}

export async function editTask(
  taskId: string,
  generation: number,
  reviewer: string | undefined,
  edits: FieldEdit[],
) {
  return call<TaskDetail>(
    "POST",
    `/review/tasks/${taskId}/edit`,
    { generation, reviewer, edits },
    edits,
  );
}

export async function approveTask(
  taskId: string,
  generation: number,
  reviewer: string | undefined,
) {
  return call<TaskDetail>("POST", `/review/tasks/${taskId}/approve`, { generation, reviewer });
}

export async function rejectTask(
  taskId: string,
  generation: number,
  reviewer: string | undefined,
  reason: string,
) {
  return call<TaskDetail>("POST", `/review/tasks/${taskId}/reject`, {
    generation,
    reviewer,
    reason,
  });
}
