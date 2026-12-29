/**
 * Words and formats for the /runs accuracy panel and the provider status line. No value imports,
 * so Node's test runner loads this file as it is (scripts/eval-results.test.mjs).
 *
 * Every number shown comes from an API response, copied there from a recorded run: rates are
 * formatted for reading next to their exact fraction, never recomputed or rounded into a claim.
 * Status is a symbol plus a word (CLAUDE.md §9), never colour alone.
 */

import type { EvalResult, Fraction } from "@/lib/runs";
import type { Mark } from "@/lib/status";

const PERCENT = new Intl.NumberFormat("en-GB", {
  style: "percent",
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
});

/** A rate the record states as a float (best, worst, `value`), as a percentage for reading. */
export function percent(value: number): string {
  return PERCENT.format(value);
}

/** The exact value the record stores, as `num/den`. */
export function fractionText(f: Fraction): string {
  return `${f.num}/${f.den}`;
}

export const LABELS_AUDITED: Mark = { symbol: "✓", label: "Labels audited", tone: "ok" };
export const LABELS_UNAUDITED: Mark = { symbol: "!", label: "Labels unaudited", tone: "warn" };
export const DIRTY_TREE: Mark = {
  symbol: "!",
  label: "Run from a dirty working tree",
  tone: "warn",
};
export const CLEAN_TREE: Mark = { symbol: "✓", label: "Run from a clean tree", tone: "muted" };
export const HISTORICAL: Mark = {
  symbol: "⧖",
  label: "Historical: a retired version, not re-scored by current code",
  tone: "warn",
};
export const RESCORED: Mark = {
  symbol: "✓",
  label: "Re-scored on publish, results unchanged",
  tone: "muted",
};
export const SELECTION_ONLY: Mark = {
  symbol: "i",
  label: "Selection only (dev split), not a published test result",
  tone: "muted",
};

export const WITHDRAWN: Mark = {
  symbol: "⊘",
  label: "Withdrawn: no longer a current result",
  tone: "danger",
};

type WithdrawalFields = Partial<Pick<EvalResult, "withdrawn_at" | "withdrawn_reason">>;

/** When and why a result was withdrawn, or null when it stands. */
export type Withdrawal = { at: string | null; reason: string | null };

/**
 * A result's withdrawal (migration 0025), read defensively, failing safe: the database sets the
 * two fields together, but any value in either one other than null or undefined counts as
 * withdrawn (an empty string or a value of the wrong type too), so an odd reply never shows a
 * withdrawn result as current. Only a non-empty string is shown as the time or the reason.
 */
export function withdrawal(result: WithdrawalFields): Withdrawal | null {
  const absent = (value: unknown) => value === null || value === undefined;
  if (absent(result.withdrawn_at) && absent(result.withdrawn_reason)) return null;
  return { at: text(result.withdrawn_at), reason: text(result.withdrawn_reason) };
}

/** The flags a result carries, in reading order: withdrawn (first, when it is), labels, tree,
 * re-score, purpose. */
export function resultMarks(
  result: Pick<EvalResult, "labels_audited" | "working_tree_dirty" | "historical" | "split"> & WithdrawalFields,
): Mark[] {
  const marks = [
    ...(withdrawal(result) === null ? [] : [WITHDRAWN]),
    result.labels_audited ? LABELS_AUDITED : LABELS_UNAUDITED,
    result.working_tree_dirty ? DIRTY_TREE : CLEAN_TREE,
    result.historical ? HISTORICAL : RESCORED,
  ];
  if (result.split === "dev") marks.push(SELECTION_ONLY);
  return marks;
}

/** Whether the list includes withdrawn results; `toggleHref` switches it (null: no live API,
 * as on the showcase build, so no switch). */
export type WithdrawnView = { shown: boolean; toggleHref: string | null };

/** The empty list's heading: an older page, or none at all with withdrawn shown or hidden. */
export function emptyAccuracyTitle(olderPage: boolean, withdrawnShown: boolean): string {
  if (olderPage) return withdrawnShown ? "No older eval result, withdrawn or not" : "No older eval result";
  return withdrawnShown ? "No eval result published yet, withdrawn or not" : "No eval result published yet";
}

/** The switch's words: what following it does, said as an action. */
export function withdrawnToggleLabel(shown: boolean): string {
  return shown ? "Hide withdrawn results" : "Show withdrawn results";
}

// -- provider status (S2.3's `providers` on GET /runs/summary) -----------------------------

export type ProviderStatus = {
  provider: string;
  // "paused", "probing", "pause_ended", or null when the API gives no state.
  state: string | null;
  pausedUntil: string | null;
  reason: string | null;
};

function text(value: unknown): string | null {
  return typeof value === "string" && value !== "" ? value : null;
}

/**
 * The `providers` field of a run summary, or null when the API has none (an API from before
 * S2.3) or it is not a list. Entries without a provider name are dropped; `name` is accepted
 * for `provider`. Nothing here trusts the response's shape.
 */
export function providerStatuses(summary: unknown): ProviderStatus[] | null {
  if (typeof summary !== "object" || summary === null || !("providers" in summary)) return null;
  const list = (summary as { providers: unknown }).providers;
  if (!Array.isArray(list)) return null;
  const out: ProviderStatus[] = [];
  for (const entry of list as unknown[]) {
    if (typeof entry !== "object" || entry === null) continue;
    const e = entry as Record<string, unknown>;
    const provider = text(e.provider) ?? text(e.name);
    if (provider === null) continue;
    out.push({
      provider,
      state: text(e.state),
      pausedUntil: text(e.paused_until),
      reason: text(e.reason),
    });
  }
  return out;
}

/** One provider's state as a mark (the time, when there is one, is shown beside it). */
export function providerMark(status: ProviderStatus): Mark {
  switch (status.state) {
    case "probing":
      return { symbol: "↻", label: `${status.provider}: pause over, one call is testing it`, tone: "warn" };
    case "pause_ended":
      return { symbol: "…", label: `${status.provider}: pause over, the next call tests it`, tone: "muted" };
    case "paused":
    case null:
      return { symbol: "⏸", label: `${status.provider}: paused`, tone: "warn" };
    default:
      return { symbol: "?", label: `${status.provider}: ${status.state}`, tone: "muted" };
  }
}
