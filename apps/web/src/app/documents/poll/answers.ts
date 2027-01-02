/**
 * The polls' answers on the server (U3), for the poll route (./route.ts): a fingerprint of what
 * the page shows (`../status-word.ts`), so the page reloads itself (router.refresh) only when it
 * changed. Reads go through `lib/api.ts`, which forwards the session. Every argument comes from
 * the browser and is checked here before it reaches the API, which checks it again.
 */

import { ApiError, getResult, listDocumentsWith } from "@/lib/api";
import { documentsParams, parseInboxQuery } from "@/lib/inbox";
import { SEARCH_MAX, type PollAnswer } from "@/lib/poll-request";

import { inboxFingerprint, isSettled, resultFingerprint, resumeInMs } from "../status-word";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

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
  throw error; // a bug: not a poll failure (the route checked the session before calling)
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
