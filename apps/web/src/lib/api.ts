/**
 * Server-side reads from the Intake API. Every read is uncached (`no-store`) and waits for a
 * real request (`connection()`), so nothing is fetched at build time.
 *
 * Shapes mirror apps/api/src/intake_api/documents.py (DocumentOut, DocumentPage) and
 * results.py (ResultOut). Extracted values are untrusted document data: callers render them
 * as text only.
 */

import { unstable_rethrow } from "next/navigation";
import { connection } from "next/server";

import { sessionHeaders } from "@/lib/auth";
import { config } from "@/lib/config";
import { UPLOAD_MAX_BYTES, uploadCapFrom } from "@/lib/upload";

export type Position =
  | "received"
  | "parsed"
  | "extracted"
  | "validated"
  | "needs_review"
  | "accepted"
  | "rejected"
  | "delivered";
export type StageStatus = "ok" | "retrying" | "waiting" | "dead";
export type Stage = "parse" | "extract" | "validate" | "deliver";

export type DocumentSummary = {
  id: string;
  source: string;
  filename: string;
  content_type: string;
  size_bytes: number;
  sha256: string;
  position: Position;
  stage_status: StageStatus;
  failed_stage: Stage | null;
  generation: number;
  rejected_reason: string | null;
  is_public_sample: boolean;
  created_at: string;
  updated_at: string;
  status_label: string;
  // Only while stage_status is "waiting": the error class of the stage's latest deferred run,
  // when it was deferred, and the earliest resume time when known (a spend cap; ADR 0015).
  waiting_reason: string | null;
  waiting_since: string | null;
  resumes_after: string | null;
};

export type DocumentPage = { items: DocumentSummary[]; next_before: string | null };

export type FieldState = "trusted" | "untrusted" | "absent";
export type RuleStatus = "pass" | "fail" | "not_applicable";

export type RuleResult = { rule: string; status: RuleStatus; fields: string[]; detail: string };

export type Verdict = {
  version: string;
  decision: "accepted" | "needs_review";
  fields: Record<string, FieldState>;
  rules: RuleResult[];
};

export type Extraction = {
  id: string;
  provider: string;
  model_served: string | null;
  input_mode: string;
  // The mode asked for; "hybrid" beside an input_mode of "text" means the parse stored no page
  // image. Null or absent when not recorded (older rows, showcase snapshots).
  input_mode_requested?: string | null;
  repair_attempts: number;
  created_at: string;
  // Receipt JSON (packages/schemas/src/intake_schemas/receipt.py), read defensively.
  output: Record<string, unknown>;
};

export type Validation = {
  decision: "accepted" | "needs_review";
  rules_version: string;
  created_at: string;
  verdict: Verdict;
};

export type DocumentResult = {
  document_id: string;
  filename: string;
  generation: number;
  position: Position;
  stage_status: StageStatus;
  failed_stage: Stage | null;
  // Only while stage_status is "waiting": the error class of the stage's latest deferred run,
  // when it was deferred, and the earliest resume time when known (a spend cap; ADR 0015).
  waiting_reason: string | null;
  waiting_since: string | null;
  resumes_after: string | null;
  // While waiting: when the current streak of deferrals began (the limit counts from it), the
  // limit (ISO 8601 duration) and the time after which the stage's next try stops it (dead).
  // Absent in showcase snapshots: the exporter's allowlist doesn't carry them.
  waiting_streak_since?: string | null;
  waiting_limit?: string;
  stops_waiting_after?: string | null;
  extraction: Extraction | null;
  validation: Validation | null;
};

/** The API could not be reached, or answered with something other than success or 404. */
export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number | null,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

const TIMEOUT_MS = 5000;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/**
 * One uncached GET after a real request, with a 5 s timeout and the session's headers: the body,
 * null on 404, and ApiError for anything else. Shared by the other API clients (lib/runs.ts).
 */
export async function get<T>(path: string): Promise<T | null> {
  await connection();
  const session = await sessionHeaders(); // outside the try: it may redirect to /sign-in
  let res: Response;
  try {
    res = await fetch(`${config.apiUrl}${path}`, {
      cache: "no-store",
      headers: { accept: "application/json", ...session },
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  } catch (cause) {
    throw new ApiError(`Intake API unreachable at ${config.apiUrl} (${String(cause)})`, null);
  }
  if (res.status === 404) return null;
  if (!res.ok) {
    throw new ApiError(`Intake API answered ${res.status} for ${path}`, res.status);
  }
  return (await res.json()) as T;
}

/** One keyset page, newest first; `limit` is 1..200 (documents.py list_documents). */
export async function listDocuments(before?: string, limit = 50): Promise<DocumentPage> {
  const params = new URLSearchParams({ limit: String(limit) });
  if (before) params.set("before", before);
  return listDocumentsWith(params);
}

/**
 * One page for a query built by the caller (the inbox's `documentsParams`: cursor, limit,
 * `position`, `stage_status`). The API filters before it cuts the page.
 */
export async function listDocumentsWith(params: URLSearchParams): Promise<DocumentPage> {
  const page = await get<DocumentPage>(`/documents?${params}`);
  if (page === null) throw new ApiError("Intake API has no /documents route", 404);
  return page;
}

/**
 * The largest file this API takes (`GET /whoami`'s `upload_max_bytes`, follow-up 333), for the
 * inbox's check and the upload route's bound. When the API can't say, for any reason (unreachable,
 * an error status, a body that times out, is cut off or isn't JSON, an older API without the
 * field), it is the API's default, so the inbox keeps working and the API still refuses anything
 * over its own cap. Only Next.js's own control-flow errors go on (`unstable_rethrow`): the
 * redirect to /sign-in from `sessionHeaders`, and a prerender's dynamic-render signal.
 */
export async function getUploadCap(): Promise<number> {
  try {
    return uploadCapFrom(await get<unknown>("/whoami"));
  } catch (error) {
    unstable_rethrow(error);
    return UPLOAD_MAX_BYTES;
  }
}

/** The document's result, or null when there is no such document (or the id isn't one). */
export async function getResult(id: string): Promise<DocumentResult | null> {
  if (!UUID.test(id)) return null;
  return get<DocumentResult>(`/documents/${id}/result`);
}
