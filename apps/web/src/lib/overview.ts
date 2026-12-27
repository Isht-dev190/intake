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
};

/** A filter as lib/inbox.ts `Filter` has it (repeated here: no value imports). */
export type CountFilter = { position: Position | null; status: StageStatus | null };

function count(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : null;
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
  };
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
