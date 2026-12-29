/**
 * The document page's words for a waiting stage (follow-up 58), built only from what the result
 * read sends: `resumes_after`, `waiting_streak_since`, `waiting_limit` and `stops_waiting_after`
 * (`apps/api/src/intake_api/results.py`). Pure, so the sentences are unit-tested
 * (`scripts/wait-text.test.mjs`); the page renders each `{ at }` piece as a `<Timestamp>`.
 *
 * The API sends no bound on the jitter after a spend cap's midnight, so the page names only the
 * earliest time and does not repeat a copy of the server's constant. A per-run cap
 * (`RunSpendCapReached`, follow-up 58) is tried again at the same midnight, but midnight doesn't
 * reset it, so its words say so instead of promising a resume.
 */

import type { DocumentResult } from "@/lib/api";

/** A sentence in pieces: plain text, or a timestamp the page formats. */
export type WaitPiece = string | { at: string };

type WaitFields = Pick<
  DocumentResult,
  "resumes_after" | "waiting_streak_since" | "waiting_limit" | "stops_waiting_after"
>;

/** extract.py's per-run cap class (providers.RunSpendCapReached), the deferral's reason. */
export const RUN_SPEND_CAP = "RunSpendCapReached";

const RUN_CAP_RESET = "midnight doesn't reset the extract worker's per-run model-spend cap";

const UNITS: ReadonlyArray<[string, string]> = [
  ["W", "week"],
  ["D", "day"],
  ["H", "hour"],
  ["M", "minute"],
  ["S", "second"],
];

/**
 * An ISO 8601 duration as the API sends a `timedelta` ("P7D", "P1DT12H", "PT1M30.5S") in words,
 * or null when it is not one this reads (years and months are not fixed lengths and are refused).
 */
export function durationWords(iso: string | null | undefined): string | null {
  if (typeof iso !== "string") return null;
  const match = /^P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$/.exec(
    iso,
  );
  if (match === null || iso === "P" || iso.endsWith("T")) return null;
  const parts: string[] = [];
  UNITS.forEach(([, unit], i) => {
    const raw = match[i + 1];
    if (raw === undefined) return;
    const n = Number(raw);
    if (n === 0) return;
    parts.push(`${raw} ${unit}${n === 1 ? "" : "s"}`);
  });
  return parts.length === 0 ? "no time" : parts.join(" ");
}

function time(iso: string | null | undefined): number | null {
  if (typeof iso !== "string") return null;
  const ms = Date.parse(iso);
  return Number.isNaN(ms) ? null : ms;
}

/**
 * When the stage runs again: the earliest time when the API knows it, else the provider's. A
 * resume time already past at `now` (workers stopped or backlogged) is said to be due, so a late
 * stage is not hidden behind "no earlier than" a time gone by. `clock` null (a recorded snapshot,
 * read at some later date) never compares; the page passes `Date.now` itself, uncalled.
 */
export function describeResume(
  result: Pick<WaitFields, "resumes_after"> & { waiting_reason?: string | null },
  clock: (() => number) | null,
): WaitPiece[] {
  const resume = time(result.resumes_after);
  if (result.waiting_reason === RUN_SPEND_CAP) return describeRunCap(result, resume, clock);
  if (resume === null) {
    return ["Resumes on its own after the provider's retry time."];
  }
  const at = { at: result.resumes_after as string };
  if (clock !== null && resume <= clock()) {
    return ["Due since ", at, "; runs when a worker picks it up."];
  }
  return ["Resumes no earlier than ", at, "."];
}

/** The per-run cap: the next try's time when known, and that it passes only after a restart. */
function describeRunCap(
  result: Pick<WaitFields, "resumes_after">,
  resume: number | null,
  clock: (() => number) | null,
): WaitPiece[] {
  if (resume === null) {
    return [`Waits until the extract worker restarts: ${RUN_CAP_RESET}.`];
  }
  const at = { at: result.resumes_after as string };
  if (clock !== null && resume <= clock()) {
    return [
      "Due since ",
      at,
      `; ${RUN_CAP_RESET}, so that try waits again unless the worker has restarted since.`,
    ];
  }
  return [
    "Tries again no earlier than ",
    at,
    `, but ${RUN_CAP_RESET}: that try runs only if the worker has restarted since.`,
  ];
}

/**
 * How long the stage may keep waiting and what happens after, or null when the API didn't send
 * the streak (a showcase snapshot, or an older API).
 *
 * The limit is checked only when a try asks to wait again (`stages.StageRunner._defer` raises
 * `DeferralLimitReached` on a new deferral; `queue.py`: a stage that might run at its next resume
 * is not cut short). So a try after the limit is not said to stop the stage: it stops it only if
 * that try is deferred again. A spend cap's try at UTC midnight, when the day's total resets,
 * usually runs.
 */
export function describeWaitStreak(result: WaitFields): WaitPiece[] | null {
  const since = result.waiting_streak_since;
  const stops = result.stops_waiting_after;
  if (time(since) === null || time(stops) === null) return null;
  const limit = durationWords(result.waiting_limit);
  const pieces: WaitPiece[] = ["Waiting since ", { at: since as string }];
  pieces.push(limit === null ? "; " : `; a stage may keep waiting for ${limit}, so `);
  const resume = time(result.resumes_after);
  if (resume !== null && resume >= (time(stops) as number)) {
    pieces.push(
      "its next try, after ",
      { at: result.resumes_after as string },
      ", comes after the limit (",
      { at: stops as string },
      "): if it is deferred again then, it stops and needs a manual retry.",
    );
  } else {
    pieces.push(
      "if a try after ",
      { at: stops as string },
      " is deferred again, it stops and needs a manual retry.",
    );
  }
  return pieces;
}
