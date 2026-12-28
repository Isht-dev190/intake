/**
 * `GET /documents/poll?document=<id>` or `?inbox=<query string>`: the result page's and the
 * inbox's polls (U3). A route handler, not a Server Action (follow-up 294): Next.js runs a
 * page's Server Actions one at a time, so a Retry or Reprocess click waited behind a poll in
 * flight; a fetch to this route runs beside them, and the page aborts it when the tab is hidden.
 *
 * It only reads (lib/api.ts, with the session), and guards itself like the upload route: the
 * poll header and a same-site request (`lib/poll-request.ts` `pollRequestAllowed`), and the
 * proxy's session and Host rule answered as JSON (its redirect to /sign-in means nothing to a
 * script's request; `src/proxy.ts` runs for this path too). Answers are never cached.
 */

import { sessionToken } from "@/lib/auth";
import { isLocalHost, signInRequired } from "@/lib/auth-cookie";
import { pollRequestAllowed, type PollAnswer } from "@/lib/poll-request";

import { pollInbox, pollResult } from "./answers";

function answer(status: number, body: PollAnswer): Response {
  return Response.json(body, {
    status,
    headers: { "cache-control": "no-store", "x-content-type-options": "nosniff" },
  });
}

export async function GET(request: Request): Promise<Response> {
  const headers = request.headers;
  if (!pollRequestAllowed(headers)) {
    return answer(403, { ok: false, message: "checks are answered only for this site’s own pages" });
  }
  const signedIn = (await sessionToken()) !== null;
  if (!signedIn && (signInRequired() || !isLocalHost(headers.get("host")))) {
    return answer(401, { ok: false, message: "the session ended: sign in again to see changes" });
  }
  const params = new URL(request.url).searchParams;
  const document = params.getAll("document");
  const inbox = params.getAll("inbox");
  if (document.length + inbox.length !== 1) {
    return answer(422, { ok: false, message: "ask about one document or one inbox page" });
  }
  return answer(200, document.length === 1 ? await pollResult(document[0]) : await pollInbox(inbox[0]));
}
