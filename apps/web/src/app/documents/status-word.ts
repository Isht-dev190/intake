/**
 * The inbox's words for a document (U6, U7; maintainer decisions of 2026-12-27): the single
 * status word the API computes (`status_label`, ADR 0012) as a mark, the stage as detail, the
 * source as a word, and when a document has settled, so the pages stop polling (U3).
 *
 * Pure functions with type-only imports, so `scripts/status-word.test.mjs` imports this file
 * as it is. Every state is a word plus a text symbol, never colour alone (CLAUDE.md §9).
 */

import type { DocumentResult, DocumentSummary, Position, Stage, StageStatus } from "@/lib/api";
import type { Mark } from "@/lib/status";

/**
 * `documents.status_label` in the API: a failing stage outranks the position. The symbols
 * match the position and stage marks of `lib/status.ts`; the word carries the meaning.
 */
const STATUS_WORD_MARK: Readonly<Record<string, Mark>> = {
  Received: { symbol: "○", label: "Received", tone: "muted" },
  Processing: { symbol: "◑", label: "Processing", tone: "muted" },
  "Needs review": { symbol: "!", label: "Needs review", tone: "warn" },
  Accepted: { symbol: "✓", label: "Accepted", tone: "ok" },
  Rejected: { symbol: "✗", label: "Rejected", tone: "danger" },
  Delivered: { symbol: "↗", label: "Delivered", tone: "ok" },
  Retrying: { symbol: "↻", label: "Retrying", tone: "warn" },
  Waiting: { symbol: "…", label: "Waiting", tone: "warn" },
  Failed: { symbol: "✗", label: "Failed", tone: "danger" },
};

/** Every status word this build knows, in the API's order (the /design page shows them all). */
export const STATUS_WORD_MARKS: readonly Mark[] = Object.values(STATUS_WORD_MARK);

/**
 * The status word as a mark. The API JSON is cast, not checked: a word this build doesn't know
 * (a newer API) shows as itself with "?", and only the table's own keys count (never
 * `constructor` and the like from the object's prototype).
 */
export function statusWordMark(label: string): Mark {
  return Object.hasOwn(STATUS_WORD_MARK, label)
    ? STATUS_WORD_MARK[label]
    : { symbol: "?", label, tone: "muted" };
}

/** `documents.source` (migration 0001's CHECK): where the document came in. */
const SOURCE_LABEL: Readonly<Record<string, string>> = {
  upload: "Upload",
  api: "API",
  email: "Email",
  drive: "Drive",
  dataset: "Dataset",
};

/** The source as a word; an unknown one shows as the API sent it. */
export function sourceLabel(source: string): string {
  return Object.hasOwn(SOURCE_LABEL, source) ? SOURCE_LABEL[source] : source;
}

const STAGE_WORD: Record<Stage, string> = {
  parse: "Parse",
  extract: "Extraction",
  validate: "Validation",
  deliver: "Delivery",
};

/** The stage that runs next from a position (stages.TRANSITIONS in the API). */
const NEXT_STAGE: Partial<Record<Position, Stage>> = {
  received: "parse",
  parsed: "extract",
  extracted: "validate",
  accepted: "deliver",
};

type StageFields = Pick<DocumentSummary, "position" | "stage_status" | "failed_stage">;

/** The stage a document is at, in a few words: the detail behind the status word. */
export function stageDetail(doc: StageFields): string {
  const stage = doc.failed_stage ?? NEXT_STAGE[doc.position] ?? null;
  const word = stage ? (STAGE_WORD[stage] ?? stage) : "The next stage";
  switch (doc.stage_status) {
    case "dead":
      return `${word} failed on every attempt; needs a manual retry`;
    case "retrying":
      return `${word} failed and is being retried`;
    case "waiting":
      return `${word} is deferred and runs again later`;
    default:
      break;
  }
  switch (doc.position) {
    case "needs_review":
      return "Validated; waiting for a reviewer";
    case "validated":
      return "Validated";
    case "rejected":
      return "Rejected; no stage runs";
    case "delivered":
      return "Delivered; no stage runs";
    default:
      return stage ? `Queued for ${word.toLowerCase()}` : "No stage queued";
  }
}

/**
 * Whether the document has stopped moving on its own, so polling stops (U3). Delivered and
 * rejected are final; a dead stage waits for a manual retry; a document in review waits for a
 * person. Everything else (queued, retrying, waiting on a cap or quota) still changes by itself.
 */
export function isSettled(position: Position, stageStatus: StageStatus): boolean {
  if (stageStatus === "dead") return true;
  if (stageStatus !== "ok") return false;
  return position === "delivered" || position === "rejected" || position === "needs_review";
}

/**
 * Why the result page no longer checks for changes, in words (follow-up 296), for a document
 * `isSettled` calls settled. A decision made elsewhere (on /review, in another tab, by the API)
 * shows only after a reload or an action on this page, which starts the checks again.
 */
export function stopReason(position: Position, stageStatus: StageStatus): string {
  if (stageStatus === "dead") {
    return "A stage failed on every attempt, so nothing changes until someone retries or reprocesses it: this page stopped checking for changes. Retry or reprocess here, or reload to check again.";
  }
  switch (position) {
    case "needs_review":
      return "The document waits for a reviewer, so this page stopped checking for changes: an approval or rejection made on the review screen or in another tab shows after a reload.";
    case "delivered":
      return "Delivered: no stage runs any more, so this page stopped checking for changes. Reload to check again.";
    case "rejected":
      return "Rejected: no stage runs any more, so this page stopped checking for changes. Reload to check again.";
    default:
      return "This page stopped checking for changes. Reload to check again.";
  }
}

/**
 * How long until a waiting document's stage runs again (`resumes_after`), in ms from `nowMs`;
 * null unless the stage is waiting with a readable resume time. The poll waits that long, capped
 * (lib/poll.ts `answerDelay`), instead of asking every 3 s through a day-long quota pause.
 */
export function resumeInMs(
  result: Pick<DocumentResult, "stage_status" | "resumes_after">,
  nowMs: number,
): number | null {
  if (result.stage_status !== "waiting" || typeof result.resumes_after !== "string") return null;
  const at = Date.parse(result.resumes_after);
  return Number.isFinite(at) ? Math.max(0, at - nowMs) : null;
}

/** Whether the document has a parse output to extract from (reprocess `from_position=parsed`). */
export function wasParsed(position: Position): boolean {
  return position !== "received";
}

/**
 * What the result page shows that can change on its own: a poll compares this and reloads the
 * page only when it differs.
 */
export function resultFingerprint(result: DocumentResult): string {
  return JSON.stringify([
    result.generation,
    result.position,
    result.stage_status,
    result.failed_stage,
    result.waiting_since,
    result.extraction?.id ?? null,
    result.validation?.created_at ?? null,
  ]);
}

/** The same for one inbox page: its rows, their last change and status, and the next cursor. */
export function inboxFingerprint(
  items: readonly Pick<DocumentSummary, "id" | "updated_at" | "status_label">[],
  nextBefore: string | null,
): string {
  return JSON.stringify([items.map((d) => [d.id, d.updated_at, d.status_label]), nextBefore]);
}
