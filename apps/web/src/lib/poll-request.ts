/**
 * The live pages' polls (U3) as plain GETs to this web server's route handler
 * (`app/documents/poll/route.ts`), not Server Actions (follow-up 294): Next.js runs a page's
 * Server Actions one at a time, so a Retry or Reprocess click used to wait behind a poll in
 * flight. A route-handler fetch runs beside them, and the page can abort it (lib/poll.ts aborts
 * the check in flight when the tab is hidden or the poller stops).
 *
 * The route reads with the session cookie, so it guards itself the way the upload route does:
 * the request must carry `x-intake-poll: 1` (a custom header, so a cross-site page can't send it
 * without a CORS preflight this server never grants) and, when the browser says, come from this
 * site (`Sec-Fetch-Site: same-origin`). It only reads; no write goes through it.
 *
 * No value imports, so Node's test runner loads this file as it is (scripts/poll-request.test.mjs).
 */

export const POLL_PATH = "/documents/poll";
export const POLL_HEADER = "x-intake-poll";
/** Longest a check waits for this server (the API read behind it times out at 5 s). */
export const CHECK_TIMEOUT_MS = 10_000;
/** Longest inbox query string a poll takes (a full page trail is well under it). */
export const SEARCH_MAX = 8192;

/** What a poll asks about: one document's result, or the inbox page its query string names. */
export type PollTarget = { document: string } | { inbox: string };

export type PollAnswer =
  | { ok: true; fingerprint: string; settled: boolean; resumeInMs: number | null }
  | { ok: false; message: string };

/** The poll route's URL for a target (same origin, so a path). */
export function pollHref(target: PollTarget): string {
  const params = new URLSearchParams(
    "document" in target ? { document: target.document } : { inbox: target.inbox },
  );
  return `${POLL_PATH}?${params}`;
}

/**
 * Whether a request to the poll route may be answered: it carries the poll header, and the
 * browser didn't mark it as coming from another site. A request without `Sec-Fetch-Site` (an
 * older browser) still needs the header, which no cross-site page can add without a preflight.
 */
export function pollRequestAllowed(headers: Headers): boolean {
  if (headers.get(POLL_HEADER) !== "1") return false;
  const site = headers.get("sec-fetch-site");
  return site === null || site === "same-origin";
}

/** The poll route's answer, or null when the body isn't one. */
export function parsePollAnswer(body: unknown): PollAnswer | null {
  if (typeof body !== "object" || body === null) return null;
  const b = body as Record<string, unknown>;
  if (b.ok === false) {
    return typeof b.message === "string" ? { ok: false, message: b.message } : null;
  }
  if (b.ok !== true || typeof b.fingerprint !== "string" || typeof b.settled !== "boolean") {
    return null;
  }
  const resume = b.resumeInMs;
  if (resume !== null && (typeof resume !== "number" || !Number.isFinite(resume) || resume < 0)) {
    return null;
  }
  return { ok: true, fingerprint: b.fingerprint, settled: b.settled, resumeInMs: resume };
}

/**
 * One check from the browser. A failure is an answer (`ok: false`, in words); only an abort by
 * the caller (`signal`) throws, so lib/poll.ts can tell a check the page cut short from a failed
 * one. Redirects are not followed: the proxy's redirect to /sign-in means the session ended.
 */
export async function askServer(target: PollTarget, signal: AbortSignal): Promise<PollAnswer> {
  let res: Response;
  try {
    res = await fetch(pollHref(target), {
      cache: "no-store",
      credentials: "same-origin",
      redirect: "manual",
      headers: { accept: "application/json", [POLL_HEADER]: "1" },
      signal: AbortSignal.any([signal, AbortSignal.timeout(CHECK_TIMEOUT_MS)]),
    });
  } catch (cause) {
    if (signal.aborted) throw cause;
    const timedOut = cause instanceof DOMException && cause.name === "TimeoutError";
    return {
      ok: false,
      message: timedOut
        ? `this web server didn’t answer within ${CHECK_TIMEOUT_MS / 1000} seconds`
        : "this web server can’t be reached",
    };
  }
  if (res.type === "opaqueredirect" || (res.status >= 300 && res.status < 400)) {
    return { ok: false, message: "the session ended: sign in again to see changes" };
  }
  let body: unknown = null;
  try {
    body = await res.json();
  } catch {
    // Not JSON (the proxy's plain-text 403, say): the status alone is told.
  }
  return parsePollAnswer(body) ?? { ok: false, message: `this web server answered ${res.status}` };
}
