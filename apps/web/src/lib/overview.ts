/**
 * The home page's counts (U13): GET /overview (apps/api/src/intake_api/overview.py) read
 * defensively, and the count behind each inbox view. No value imports, so Node's test runner
 * loads this file as it is (scripts/overview.test.mjs).
 *
 * Every figure is a count of the tenant's rows that Postgres returned; nothing here estimates
 * one. A view filters by a position or a stage status (lib/inbox.ts VIEWS), and its figure is
 * the API's total for exactly that filter, so the number and the list it links to agree.
 */

import type { Position, StageStatus } from "@/lib/api";

export type Overview = {
  countedAt: string;
  documents: number;
  byPosition: Partial<Record<Position, number>>;
  byStageStatus: Partial<Record<StageStatus, number>>;
  /**
   * The review queue's own count (overview.py `review_tasks`, follow-up 303): `open` is every
   * task the queue offers, `free` those fetch-next would hand out now (unclaimed, or the claim
   * lapsed). Null when the API doesn't send it (an older API) or sends something else.
   */
  reviewTasks: { open: number; free: number } | null;
};

/** A filter as lib/inbox.ts `Filter` has it (repeated here: no value imports). */
export type CountFilter = { position: Position | null; status: StageStatus | null };

function count(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : null;
}

function taskCounts(value: unknown): Overview["reviewTasks"] {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return null;
  const v = value as Record<string, unknown>;
  const open = count(v.open);
  const free = count(v.free);
  // Free tasks are a subset of the open ones: an answer saying otherwise isn't shown.
  if (open === null || free === null || free > open) return null;
  return { open, free };
}

function counts(value: unknown): Record<string, number> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return {};
  const out: Record<string, number> = {};
  for (const [key, raw] of Object.entries(value as Record<string, unknown>)) {
    const n = count(raw);
    if (n !== null) out[key] = n;
  }
  return out;
}

/** A GET /overview body, or null when it isn't one (no document total or no count time). */
export function parseOverview(body: unknown): Overview | null {
  if (typeof body !== "object" || body === null) return null;
  const b = body as Record<string, unknown>;
  const documents = count(b.documents);
  if (documents === null || typeof b.counted_at !== "string") return null;
  return {
    countedAt: b.counted_at,
    documents,
    byPosition: counts(b.by_position),
    byStageStatus: counts(b.by_stage_status),
    reviewTasks: taskCounts(b.review_tasks),
  };
}

/**
 * What the home page says about the review queue, beside the documents at Needs review:
 * - `unknown`: the API sent no task counts (an older API), so only the document count shows;
 * - `empty`: no task is open;
 * - `claimed`: every open task is held by a reviewer now (a claim lapses after 15 minutes);
 * - `free`: `free` of the `open` tasks can be claimed now.
 * `untasked` counts the documents at Needs review that no offered task covers (moved there
 * with no live task, or at another generation than their task's); never negative.
 */
export type ReviewQueue =
  | { kind: "unknown" }
  | { kind: "empty"; untasked: number }
  | { kind: "claimed"; open: number; untasked: number }
  | { kind: "free"; open: number; free: number; untasked: number };

export function reviewQueue(overview: Overview): ReviewQueue {
  const tasks = overview.reviewTasks;
  if (tasks === null) return { kind: "unknown" };
  const untasked = Math.max(0, (overview.byPosition.needs_review ?? 0) - tasks.open);
  if (tasks.open === 0) return { kind: "empty", untasked };
  if (tasks.free === 0) return { kind: "claimed", open: tasks.open, untasked };
  return { kind: "free", open: tasks.open, free: tasks.free, untasked };
}

/**
 * The number of documents a filter matches, or null when the answer doesn't say. Only the
 * filters the views use are answerable: none (every document), a position, or a stage status.
 * Both at once would need the API's cross count, which it doesn't send.
 */
export function countFor(overview: Overview, filter: CountFilter): number | null {
  if (filter.position !== null && filter.status !== null) return null;
  if (filter.position !== null) return overview.byPosition[filter.position] ?? null;
  if (filter.status !== null) return overview.byStageStatus[filter.status] ?? null;
  return overview.documents;
}
