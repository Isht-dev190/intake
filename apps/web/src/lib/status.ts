/**
 * Words for pipeline state (ADR 0012) and validation results. Every state is shown as a word
 * plus a text symbol, never by colour alone (CLAUDE.md §9). Tone picks a token colour only.
 */

import type { FieldState, Position, RuleStatus, Stage, StageStatus } from "@/lib/api";
import type { TaskStatus } from "@/lib/review";

export type Tone = "ok" | "warn" | "danger" | "muted";
export type Mark = { symbol: string; label: string; tone: Tone };

export const POSITION_LABEL: Record<Position, string> = {
  received: "Received",
  parsed: "Parsed",
  extracted: "Extracted",
  validated: "Validated",
  needs_review: "Needs review",
  accepted: "Accepted",
  rejected: "Rejected",
  delivered: "Delivered",
};

/**
 * A position as symbol + word for the inbox. The symbols fill as a document moves through the
 * pipeline; the end states have their own. The word carries the meaning.
 */
export const POSITION_MARK: Record<Position, Mark> = {
  received: { symbol: "○", label: POSITION_LABEL.received, tone: "muted" },
  parsed: { symbol: "◔", label: POSITION_LABEL.parsed, tone: "muted" },
  extracted: { symbol: "◑", label: POSITION_LABEL.extracted, tone: "muted" },
  validated: { symbol: "◕", label: POSITION_LABEL.validated, tone: "muted" },
  needs_review: { symbol: "!", label: POSITION_LABEL.needs_review, tone: "warn" },
  accepted: { symbol: "✓", label: POSITION_LABEL.accepted, tone: "ok" },
  rejected: { symbol: "✗", label: POSITION_LABEL.rejected, tone: "danger" },
  delivered: { symbol: "↗", label: POSITION_LABEL.delivered, tone: "ok" },
};

export const STAGE_STATUS_MARK: Record<StageStatus, Mark> = {
  ok: { symbol: "✓", label: "OK", tone: "ok" },
  retrying: { symbol: "↻", label: "Retrying", tone: "warn" },
  waiting: { symbol: "…", label: "Waiting", tone: "warn" },
  dead: { symbol: "✗", label: "Failed", tone: "danger" },
};

export const FIELD_MARK: Record<FieldState, Mark> = {
  trusted: { symbol: "✓", label: "Trusted", tone: "ok" },
  untrusted: { symbol: "!", label: "Check", tone: "warn" },
  absent: { symbol: "–", label: "Absent", tone: "muted" },
};

export const NOT_VALIDATED_MARK: Mark = { symbol: "·", label: "Not validated", tone: "muted" };

export const RULE_MARK: Record<RuleStatus, Mark> = {
  pass: { symbol: "✓", label: "Pass", tone: "ok" },
  fail: { symbol: "✗", label: "Fail", tone: "danger" },
  not_applicable: { symbol: "–", label: "Not applicable", tone: "muted" },
};

export const DECISION_MARK: Record<"accepted" | "needs_review", Mark> = {
  accepted: { symbol: "✓", label: "Accepted", tone: "ok" },
  needs_review: { symbol: "!", label: "Needs review", tone: "warn" },
};

/** A field a reviewer changed: the value shown is the reviewer's, not the model's (D36). */
export const EDITED_MARK: Mark = { symbol: "✎", label: "Edited in review", tone: "muted" };

export const TASK_STATUS_MARK: Record<TaskStatus, Mark> = {
  open: { symbol: "!", label: "Open", tone: "warn" },
  approved: { symbol: "✓", label: "Approved", tone: "ok" },
  rejected: { symbol: "✗", label: "Rejected", tone: "danger" },
  // Closed by a reprocess, not decided by a person.
  superseded: { symbol: "⤳", label: "Superseded", tone: "muted" },
};

/**
 * A task status as a mark. The API JSON is cast, not checked, so a status this build doesn't
 * know (a newer API) shows as its own word instead of breaking the page.
 */
export function taskStatusMark(status: string): Mark {
  return (
    (TASK_STATUS_MARK as Record<string, Mark | undefined>)[status] ?? {
      symbol: "?",
      label: status,
      tone: "muted",
    }
  );
}

const STAGE_NAME: Record<Stage, string> = {
  parse: "parse",
  extract: "extraction",
  validate: "validation",
  deliver: "delivery",
};

/** The stage that runs next from a position, if any (stages.TRANSITIONS in the API). */
const NEXT_STAGE: Partial<Record<Position, Stage>> = {
  received: "parse",
  parsed: "extract",
  extracted: "validate",
  accepted: "deliver",
};

/** Why a stage waits, in words, from the deferred run's error class (ADR 0015). */
const WAITING_REASON: Record<string, string> = {
  SpendCapReached: "The per-day model-spend cap is reached",
  // The extract worker's per-run cap (follow-up 58): midnight doesn't reset it.
  RunSpendCapReached: "The extract worker's per-run model-spend cap is reached",
  ProviderUnavailableError: "The model provider's quota or rate limit is reached",
  // The parse stage waits for a parser that is down, recycling or busy (follow-up 122).
  ParserNotReadyError: "The parser is busy or restarting",
};

/** The reason a waiting document waits; the resume time is shown next to it when known. */
export function describeWaitingReason(reason: string | null): string {
  if (reason === null) return "Deferred; the reason is not recorded";
  return WAITING_REASON[reason] ?? `Deferred (${reason})`;
}

/** One sentence on where the document is and what happens next. */
export function describeProgress(
  position: Position,
  stageStatus: StageStatus,
  failedStage: Stage | null,
): string {
  const stage = failedStage ?? NEXT_STAGE[position] ?? null;
  // The API JSON is cast, not checked: a stage this build doesn't know shows as its own word.
  const named = stage
    ? `${(STAGE_NAME as Record<string, string | undefined>)[stage] ?? stage} stage`
    : null;
  // With no stage known (failed_stage null at a position with no next stage) the sentence
  // says "A stage" instead of "The the next stage stage".
  const subject = named ? `The ${named}` : "A stage";
  switch (stageStatus) {
    case "retrying":
      return `${subject} failed and is being retried automatically.`;
    case "waiting":
      return `${subject} is deferred (for example by a spend cap or a provider quota) and runs again later. Nothing is dropped.`;
    case "dead":
      return `${subject} failed on every attempt and has stopped. The document needs a manual retry.`;
    case "ok":
      if (position === "rejected") return "The document was rejected.";
      if (position === "needs_review") return "Validation finished: the document needs review.";
      if (position === "delivered") return "The document was delivered.";
      if (position === "accepted" || position === "validated") return "Validation finished.";
      return `Waiting for the ${named ?? "next stage"}.`;
  }
}
