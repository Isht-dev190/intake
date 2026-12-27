"use server";

/**
 * Server Actions for the inbox and the result page: the polls (U3) and the retry and reprocess
 * buttons (U2). Each is a public POST endpoint (Next.js checks its Origin against the Host), so
 * every argument is checked here before it reaches the API, which checks it again. Reads go
 * through `lib/api.ts`, writes through `lib/documents.ts`; both forward the session.
 *
 * A poll answers with a fingerprint of what the page shows (`status-word.ts`); the page reloads
 * itself (router.refresh) only when it changed.
 */

import { ApiError, getResult, listDocumentsWith } from "@/lib/api";
import { reprocessDocument, retryStage, type WriteOutcome } from "@/lib/documents";
import { documentsParams, parseInboxQuery } from "@/lib/inbox";

import { inboxFingerprint, isSettled, resultFingerprint, resumeInMs } from "./status-word";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
/** Longest inbox query string a poll takes (a full page trail is well under it). */
const SEARCH_MAX = 8192;

export type PollAnswer =
  | { ok: true; fingerprint: string; settled: boolean; resumeInMs: number | null }
  | { ok: false; message: string };

function unavailable(error: unknown): PollAnswer {
  if (error instanceof ApiError) {
    return {
      ok: false,
      message:
        error.status === null
          ? "the Intake API can’t be reached"
          : `the Intake API answered ${error.status}`,
    };
  }
  throw error; // a redirect to /sign-in, or a bug: not a poll failure
}

/** The result page's poll: its fingerprint and whether the document has settled. */
export async function pollResult(id: unknown): Promise<PollAnswer> {
  if (typeof id !== "string" || !UUID.test(id)) {
    return { ok: false, message: "not a document ID" };
  }
  try {
    const result = await getResult(id);
    // Gone (or never this tenant's): settled, and the reload shows the not-found page.
    if (result === null) return { ok: true, fingerprint: "missing", settled: true, resumeInMs: null };
    return {
      ok: true,
      fingerprint: resultFingerprint(result),
      settled: isSettled(result.position, result.stage_status),
      // This server's clock, not the browser's: the API's resume time is compared server-side.
      resumeInMs: resumeInMs(result, Date.now()),
    };
  } catch (error) {
    return unavailable(error);
  }
}

/** The inbox's poll, for the page its query string names (filter and cursor). */
export async function pollInbox(search: unknown): Promise<PollAnswer> {
  if (typeof search !== "string" || search.length > SEARCH_MAX) {
    return { ok: false, message: "not an inbox query" };
  }
  // Untrusted: parseInboxQuery drops anything that isn't a known filter value or a cursor.
  const query = parseInboxQuery(Object.fromEntries(new URLSearchParams(search)));
  try {
    const page = await listDocumentsWith(documentsParams(query));
    return {
      ok: true,
      fingerprint: inboxFingerprint(page.items, page.next_before),
      settled: false,
      resumeInMs: null,
    };
  } catch (error) {
    if (error instanceof ApiError && error.status === 422) {
      // A refused cursor: the page says so already, and polling won't change that.
      return { ok: true, fingerprint: "bad-cursor", settled: true, resumeInMs: null };
    }
    return unavailable(error);
  }
}

function badDocument(id: unknown, generation: unknown): boolean {
  return (
    typeof id !== "string" ||
    !UUID.test(id) ||
    typeof generation !== "number" ||
    !Number.isSafeInteger(generation) ||
    generation < 0
  );
}

const REFUSED: WriteOutcome = {
  ok: false,
  failure: {
    kind: "invalid",
    status: null,
    retryable: false,
    retryAfterS: null,
    message: "The page sent a request this server refuses. Nothing was sent.",
  },
};

/** Retry the failed stage at the generation the page shows. */
export async function retryDocument(id: unknown, generation: unknown): Promise<WriteOutcome> {
  if (badDocument(id, generation)) return REFUSED;
  return retryStage(id as string, generation as number);
}

/** Reprocess from `received` (parse again) or `parsed` (extract again). */
export async function reprocessFrom(
  id: unknown,
  generation: unknown,
  fromPosition: unknown,
): Promise<WriteOutcome> {
  if (badDocument(id, generation) || (fromPosition !== "received" && fromPosition !== "parsed")) {
    return REFUSED;
  }
  return reprocessDocument(id as string, generation as number, fromPosition);
}
