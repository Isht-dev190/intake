/**
 * Flagged fields first in the review form (U5, D16): Check, then Absent, then Trusted, then
 * fields with no verdict. Within a group the schema's order is kept (the sort is stable). No
 * value imports, so Node's test runner loads this file as it is (scripts/review-order.test.mjs).
 */

import type { FieldState } from "@/lib/api";

const RANK: Record<FieldState, number> = { untrusted: 0, absent: 1, trusted: 2 };
const NO_VERDICT = 3;

function rank(state: string | undefined): number {
  // Own keys only: `in` would also match "constructor" or "toString" (a function, so NaN).
  return state !== undefined && Object.hasOwn(RANK, state) ? RANK[state as FieldState] : NO_VERDICT;
}

/** The fields in review order; `stateOf` gives a field's verdict state, if it has one. */
export function flaggedFirst<T>(fields: readonly T[], stateOf: (field: T) => string | undefined): T[] {
  return fields
    .map((field, index) => ({ field, index, rank: rank(stateOf(field)) }))
    .sort((a, b) => a.rank - b.rank || a.index - b.index)
    .map((entry) => entry.field);
}
