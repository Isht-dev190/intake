"use server";

/**
 * Server Actions for the inbox and the result page: the retry and reprocess buttons (U2). Each
 * is a public POST endpoint (Next.js checks its Origin against the Host), so every argument is
 * checked here before it reaches the API, which checks it again. Writes go through
 * `lib/documents.ts`, which forwards the session.
 *
 * The polls are not Server Actions (follow-up 294): Next.js runs a page's actions one at a time,
 * so a click here would wait behind a poll in flight. They are GETs to `./poll/route.ts`.
 */

import { reprocessDocument, retryStage, type WriteOutcome } from "@/lib/documents";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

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
