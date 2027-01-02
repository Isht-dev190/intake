/**
 * The runs dashboard (S4.6): server-side reads of GET /runs/stages, /runs/summary and
 * /runs/models (apps/api/src/intake_api/runs.py) and of GET /runs/evals, the published eval
 * results (apps/api/src/intake_api/eval_results.py), its URL state, and words for run outcomes.
 *
 * Every figure the page shows comes from these responses, which Postgres computes from the
 * tenant's rows. Nothing here makes up or rounds a number into a claim: durations and costs are
 * formatted for reading only. Filenames are untrusted document data, rendered as text.
 */

import { ApiError, get, type Stage } from "@/lib/api";
import type { Mark } from "@/lib/status";

// -- API shapes (runs.py) ------------------------------------------------------------------

export type StageOutcome =
  | "running"
  | "succeeded"
  | "retrying"
  | "dead"
  | "superseded"
  | "duplicate"
  | "deferred";
export type ModelOutcome = "valid" | "invalid" | "error" | "refused";

export type StageRun = {
  id: string;
  document_id: string;
  filename: string;
  generation: number;
  stage: Stage;
  attempt: number;
  outcome: StageOutcome;
  error_class: string | null;
  started_at: string;
  finished_at: string | null;
  duration_ms: number | null;
};

export type StageRunPage = { items: StageRun[]; next_before: string | null };

export type OutcomeCount = { stage: Stage; outcome: StageOutcome; count: number };
export type StageDuration = { stage: Stage; runs: number; p50_ms: number; p95_ms: number };
export type ModelTotals = {
  provider: string;
  model_requested: string;
  calls: number;
  valid: number;
  input_tokens: number | null;
  output_tokens: number | null;
  // A decimal string (numeric(12, 6)); shown as given, never parsed into a float.
  cost_usd: string;
  latency_runs: number;
  p50_latency_ms: number | null;
  p95_latency_ms: number | null;
};

export type RunSummary = {
  window_hours: number;
  window_start: string;
  window_end: string;
  counts: OutcomeCount[];
  durations: StageDuration[];
  models: ModelTotals[];
  // Added to the API by S2.3 (runs.py `RunSummary.providers`); an older API has no such field,
  // so it is read defensively (app/runs/evals.ts `providerStatuses`), never trusted as typed.
  providers?: unknown;
};

export type ModelCall = {
  id: string;
  document_id: string;
  generation: number;
  stage_run_id: string | null;
  provider: string;
  model_requested: string;
  model_served: string | null;
  model_digest: string | null;
  input_mode: string;
  thinking: boolean;
  prompt_hash: string;
  schema_version: string;
  pipeline_version: string;
  max_output_tokens: number | null;
  finish_reason: string | null;
  input_truncated: boolean;
  outcome: ModelOutcome;
  repair_attempts: number;
  error_class: string | null;
  input_tokens: number | null;
  output_tokens: number | null;
  latency_ms: number | null;
  cost_usd: string;
  created_at: string;
};

export type ModelCallPage = { items: ModelCall[]; next_before: string | null };

/**
 * One published eval result (GET /runs/evals; eval_results.py `EvalResultOut`): a run record's
 * summary copied into the database by `python -m intake_evals publish` after the harness
 * re-scored the record and found its results unchanged (or marked `historical`, for a retired
 * version, not re-scored). Every number is the record's own; nothing here computes one.
 */
export type Fraction = { num: number; den: number; value: number };
/** intake_evals.metrics `mean_and_spread`: the mean, best minus worst, and the two ends. */
export type RateSpread = { mean: Fraction; spread: Fraction; best: number; worst: number };
export type RepeatRate = { repeat: number; field_accuracy: Fraction | null };
export type EvalResult = {
  id: string;
  run_id: string;
  record_sha256: string;
  run_date: string;
  purpose: string;
  split: string;
  config_name: string;
  provider: string;
  model_requested: string | null;
  model_digest_requested: string | null;
  models_served: string[];
  input_mode: string;
  thinking: boolean;
  prompt_sha256: string | null;
  parser_version: string | null;
  pipeline_sha: string;
  working_tree_dirty: boolean;
  metric_version: string;
  normalisation_version: string;
  schema_version: string;
  schema_sha256: string;
  dataset: string;
  dataset_revision: string | null;
  overlay_version: string | null;
  labels_audited: boolean;
  sample_count: number;
  repeats: number;
  field_accuracy: RateSpread | null;
  fully_correct: RateSpread | null;
  field_accuracy_per_repeat: RepeatRate[];
  failed_calls: number;
  historical: boolean;
  published_at: string;
  // Set together when the result was withdrawn (migration 0025, `python -m intake_evals
  // unpublish`): when, and the reason given. The API lists withdrawn rows only when asked
  // (`include_withdrawn=true`); app/runs/evals.ts `withdrawal` reads the pair.
  withdrawn_at: string | null;
  withdrawn_reason: string | null;
};

export type EvalResultPage = { items: EvalResult[]; next_before: string | null };

// -- reads ---------------------------------------------------------------------------------

// lib/api.ts `get`, where a 404 is an error too: every runs route exists (follow-up 97).
async function required<T>(path: string): Promise<T> {
  const body = await get<T>(path);
  if (body === null) throw new ApiError(`Intake API answered 404 for ${path}`, 404);
  return body;
}

export const STAGE_PAGE_SIZE = 50;
export const MODEL_PAGE_SIZE = 25;
export const EVAL_PAGE_SIZE = 10;

export function listStageRuns(query: RunsQuery): Promise<StageRunPage> {
  const params = new URLSearchParams({ limit: String(STAGE_PAGE_SIZE) });
  if (query.stage) params.set("stage", query.stage);
  if (query.outcome) params.set("outcome", query.outcome);
  if (query.stages.before) params.set("before", query.stages.before);
  return required<StageRunPage>(`/runs/stages?${params}`);
}

export function getRunSummary(query: RunsQuery): Promise<RunSummary> {
  return required<RunSummary>(`/runs/summary?hours=${query.hours}`);
}

export function listModelCalls(query: RunsQuery): Promise<ModelCallPage> {
  const params = new URLSearchParams({ limit: String(MODEL_PAGE_SIZE) });
  if (query.models.before) params.set("before", query.models.before);
  return required<ModelCallPage>(`/runs/models?${params}`);
}

export function listEvalResults(query: RunsQuery): Promise<EvalResultPage> {
  const params = new URLSearchParams({ limit: String(EVAL_PAGE_SIZE) });
  if (query.evals.before) params.set("before", query.evals.before);
  // Withdrawn results are left out unless the reader asked to see them (follow-up 204).
  if (query.withdrawn) params.set("include_withdrawn", "true");
  return required<EvalResultPage>(`/runs/evals?${params}`);
}

// -- URL state -----------------------------------------------------------------------------

export const STAGES: readonly Stage[] = ["parse", "extract", "validate", "deliver"];
export const STAGE_OUTCOMES: readonly StageOutcome[] = [
  "running",
  "succeeded",
  "retrying",
  "deferred",
  "dead",
  "superseded",
  "duplicate",
];

/** The summary windows offered (runs.py allows 1 to 2160 hours). */
export const WINDOWS: readonly { hours: number; label: string }[] = [
  { hours: 1, label: "Last hour" },
  { hours: 24, label: "Last 24 hours" },
  { hours: 24 * 7, label: "Last 7 days" },
  { hours: 24 * 30, label: "Last 30 days" },
  { hours: 24 * 90, label: "Last 90 days" },
];
const DEFAULT_HOURS = 24;

/** How many earlier cursors a Newer link remembers; older pages are reached via Newest. */
const TRAIL_MAX = 30;
/** The first page has no cursor; the trail names it with a word no cursor can be. */
const FIRST_PAGE = "first";
// runs.py `_encode_cursor`: base64url without padding of `{iso timestamp}_{uuid}`.
const CURSOR = /^[A-Za-z0-9_-]{1,200}$/;

/** A keyset position: this page's cursor (null on the newest) and the cursors before it. */
export type Paging = { before: string | null; trail: string[] };

export type RunsQuery = {
  hours: number;
  stage: Stage | null;
  outcome: StageOutcome | null;
  stages: Paging;
  models: Paging;
  evals: Paging;
  // Also list withdrawn eval results, each marked withdrawn with its reason (`withdrawn=1`).
  withdrawn: boolean;
};

type Params = Record<string, string | string[] | undefined>;

function one(params: Params, key: string): string | null {
  const value = params[key];
  return typeof value === "string" && value !== "" ? value : null;
}

function member<T extends string>(values: readonly T[], value: string | null): T | null {
  return value !== null && (values as readonly string[]).includes(value) ? (value as T) : null;
}

function paging(params: Params, beforeKey: string, trailKey: string): Paging {
  const before = one(params, beforeKey);
  if (before === null || !CURSOR.test(before)) return { before: null, trail: [] };
  const trail = (one(params, trailKey) ?? "")
    .split(".")
    .filter((c) => c === FIRST_PAGE || CURSOR.test(c))
    .slice(-TRAIL_MAX);
  return { before, trail };
}

/** Query params are untrusted input: anything unknown is dropped, never passed to the API. */
export function parseRunsQuery(params: Params): RunsQuery {
  const hours = Number(one(params, "hours"));
  return {
    hours: WINDOWS.some((w) => w.hours === hours) ? hours : DEFAULT_HOURS,
    stage: member(STAGES, one(params, "stage")),
    outcome: member(STAGE_OUTCOMES, one(params, "outcome")),
    stages: paging(params, "before", "trail"),
    models: paging(params, "mbefore", "mtrail"),
    evals: paging(params, "ebefore", "etrail"),
    withdrawn: one(params, "withdrawn") === "1",
  };
}

export function isFiltered(query: RunsQuery): boolean {
  return query.stage !== null || query.outcome !== null;
}

function href(query: RunsQuery): string {
  const params = new URLSearchParams();
  if (query.hours !== DEFAULT_HOURS) params.set("hours", String(query.hours));
  if (query.stage) params.set("stage", query.stage);
  if (query.outcome) params.set("outcome", query.outcome);
  if (query.withdrawn) params.set("withdrawn", "1");
  for (const [paging, before, trail] of [
    [query.stages, "before", "trail"],
    [query.models, "mbefore", "mtrail"],
    [query.evals, "ebefore", "etrail"],
  ] as const) {
    if (paging.before) {
      params.set(before, paging.before);
      if (paging.trail.length > 0) params.set(trail, paging.trail.slice(-TRAIL_MAX).join("."));
    }
  }
  const search = params.toString();
  return search === "" ? "/runs" : `/runs?${search}`;
}

const NEWEST: Paging = { before: null, trail: [] };

/** The same view with other filters: the run tables go back to their newest page; the eval
 * results, which no filter applies to, keep theirs. */
export function filterHref(
  query: RunsQuery,
  change: Partial<Pick<RunsQuery, "hours" | "stage" | "outcome">>,
): string {
  return href({ ...query, ...change, stages: NEWEST, models: NEWEST });
}

export type Table = "stages" | "models" | "evals";

/** The newest page of one table; the other keeps its page. */
export function newestHref(query: RunsQuery, table: Table): string {
  return href({ ...query, [table]: NEWEST });
}

/** The next (older) page of one table: this page's cursor joins its trail. */
export function olderHref(query: RunsQuery, table: Table, nextBefore: string): string {
  const paging = query[table];
  return href({
    ...query,
    [table]: { before: nextBefore, trail: [...paging.trail, paging.before ?? FIRST_PAGE] },
  });
}

/** The view with withdrawn eval results shown or hidden. The eval results go back to their
 * newest page; the run tables keep theirs. The keyset cursor (run date and id) would still be a
 * valid position in the other list, but the page boundaries and the trail behind the Newer link
 * were built from this one: the switched view would start mid-list, at a page no link of its own
 * leads to. */
export function withdrawnHref(query: RunsQuery, show: boolean): string {
  return href({ ...query, withdrawn: show, evals: NEWEST });
}

/** The previous (newer) page of one table, or null on its newest page or past the trail. */
export function newerHref(query: RunsQuery, table: Table): string | null {
  const paging = query[table];
  if (paging.before === null) return null;
  const previous = paging.trail.at(-1);
  if (previous === undefined) return null;
  return href({
    ...query,
    [table]: {
      before: previous === FIRST_PAGE ? null : previous,
      trail: paging.trail.slice(0, -1),
    },
  });
}

// -- words and formats ---------------------------------------------------------------------

export const STAGE_OUTCOME_MARK: Record<StageOutcome, Mark> = {
  running: { symbol: "▸", label: "Running", tone: "muted" },
  succeeded: { symbol: "✓", label: "Succeeded", tone: "ok" },
  retrying: { symbol: "↻", label: "Retried", tone: "warn" },
  deferred: { symbol: "…", label: "Deferred", tone: "warn" },
  dead: { symbol: "✗", label: "Failed", tone: "danger" },
  // Replaced by a reprocess, or a second delivery of a job already done: not failures.
  superseded: { symbol: "⤳", label: "Superseded", tone: "muted" },
  duplicate: { symbol: "=", label: "Duplicate", tone: "muted" },
};

export const MODEL_OUTCOME_MARK: Record<ModelOutcome, Mark> = {
  valid: { symbol: "✓", label: "Valid", tone: "ok" },
  invalid: { symbol: "!", label: "Invalid output", tone: "warn" },
  error: { symbol: "✗", label: "Error", tone: "danger" },
  refused: { symbol: "⊘", label: "Refused", tone: "danger" },
};

/** An outcome as a mark; an outcome this build doesn't know shows as its own word. */
export function outcomeMark(marks: Record<string, Mark>, outcome: string): Mark {
  return marks[outcome] ?? { symbol: "?", label: outcome, tone: "muted" };
}

const INTEGER = new Intl.NumberFormat("en-GB");
const DECIMAL = new Intl.NumberFormat("en-GB", { maximumSignificantDigits: 3 });
const PERCENT = new Intl.NumberFormat("en-GB", {
  style: "percent",
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
});

export function formatCount(n: number | null): string {
  return n === null ? "–" : INTEGER.format(n);
}

/** Milliseconds for reading: under a second in ms, else seconds to 3 significant digits. */
export function formatMs(ms: number | null): string {
  if (ms === null) return "–";
  if (ms < 1000) return `${DECIMAL.format(ms)} ms`;
  return `${DECIMAL.format(ms / 1000)} s`;
}

/** The API's decimal string as dollars, unchanged. */
export function formatUsd(cost: string): string {
  return `$${cost}`;
}

export function formatRate(rate: number): string {
  return PERCENT.format(rate);
}

export function windowLabel(hours: number): string {
  return WINDOWS.find((w) => w.hours === hours)?.label ?? `Last ${hours} hours`;
}

/** The first characters of a hash, as git shortens commit hashes. */
export function shortHash(hash: string): string {
  return hash.slice(0, 12);
}

/** Below this many runs, percentile_cont puts p95 between the two slowest (0.95 * (n - 1) >= n - 2). */
export const FEW_RUNS = 20;
