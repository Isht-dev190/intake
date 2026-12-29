/**
 * The showcase's data layer (S8.1; ADR 0003): a recorded snapshot written by
 * scripts/export_recorded.py, read once at build time from the file `INTAKE_RECORDED_SNAPSHOT`
 * names. The static export calls no API; every page shows what the snapshot recorded.
 *
 * The exporter checks the full schema before it writes (`validate_snapshot`); this checks the
 * envelope and the structure the pages index, so a wrong or stale file fails the build with a
 * plain message instead of rendering half a site. Values inside are untrusted document data:
 * pages render them as text only.
 *
 * Server-side only (it reads the file system): import it from showcase route files, never from a
 * client component.
 */

import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import type { DocumentResult, DocumentSummary } from "@/lib/api";
import type { ModelCall, RunSummary, StageRun } from "@/lib/runs";
import { isWorkingTree, type SnapshotSource } from "@/lib/snapshot-tree";

export const SNAPSHOT_SCHEMA = "intake-recorded-snapshot";
export const SNAPSHOT_VERSION = 3;

/** A document as exported: the API's, without the rejected reason and the public-sample flag. */
export type SnapshotDocument = Omit<DocumentSummary, "rejected_reason" | "is_public_sample">;

/** A delivery-log entry as exported: no delivery, endpoint or event id, and never a URL. */
export type SnapshotDelivery = {
  generation: number;
  event_type: string;
  status: "pending" | "delivered" | "failed" | "dead";
  attempts: number;
  last_status_code: number | null;
  last_error_class: string | null;
  created_at: string;
  last_attempt_at: string | null;
  delivered_at: string | null;
};

/**
 * A review task as exported (follow-up 125): its status and field edits, never who claimed,
 * decided or edited it, nor a rejection's reason. Edit values are untrusted document data.
 */
export type SnapshotReviewEdit = {
  field_path: string;
  old_value: unknown;
  new_value: unknown;
  created_at: string;
};

export type SnapshotReviewTask = {
  id: string;
  document_id: string;
  generation: number;
  status: string;
  decided_at: string | null;
  created_at: string;
  updated_at: string;
  corrected: boolean;
  edits: SnapshotReviewEdit[];
};

export type Snapshot = {
  schema: typeof SNAPSHOT_SCHEMA;
  schema_version: typeof SNAPSHOT_VERSION;
  /** The snapshot's results-registry row (PROJECT.md §12); `showcase-test-fixture` for the fixture. */
  snapshot_id: string;
  generator: { name: string; version: string };
  source: SnapshotSource;
  /** What every document was checked against: each one is a file of the fetched dataset. */
  dataset: { filename_pattern: string; manifest_files: number; manifest_sha256: string };
  exported_at: string;
  /** A hand-written fixture for testing the build: synthetic, never results. */
  test_fixture: boolean;
  data_notice: string;
  related_run_ids: { registry: string[]; stage_runs: string[]; model_calls: string[] };
  documents: SnapshotDocument[];
  results: Record<string, DocumentResult>;
  deliveries: Record<string, SnapshotDelivery[]>;
  runs: { summary: RunSummary; stages: StageRun[]; models: ModelCall[] };
  review: { exported: boolean; reason: string; tasks: SnapshotReviewTask[] };
  stripped: {
    rejected_reasons_dropped: number;
    dropped_fields: Record<string, string[]>;
  };
};

export const SNAPSHOT_ENV = "INTAKE_RECORDED_SNAPSHOT";

function fail(path: string, why: string): never {
  throw new Error(`Recorded snapshot ${path}: ${why}. Export one with scripts/export_recorded.py.`);
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** The envelope and the indexed structure; throws with the first problem found. */
export function checkSnapshot(raw: unknown, path: string): Snapshot {
  if (!isObject(raw)) fail(path, "not a JSON object");
  if (raw.schema !== SNAPSHOT_SCHEMA) fail(path, `schema is not "${SNAPSHOT_SCHEMA}"`);
  if (raw.schema_version !== SNAPSHOT_VERSION) {
    fail(path, `schema_version ${String(raw.schema_version)} is not ${SNAPSHOT_VERSION}`);
  }
  const source = raw.source;
  if (!isObject(source) || typeof source.commit !== "string" || typeof source.tree_dirty !== "boolean") {
    fail(path, "source must name the commit and whether the tree was dirty");
  }
  if ("working_tree" in source && !isWorkingTree(source.working_tree)) {
    fail(path, "source.working_tree must hold the booleans verified and dirty");
  }
  if (typeof raw.exported_at !== "string" || Number.isNaN(Date.parse(raw.exported_at))) {
    fail(path, "exported_at is not a timestamp");
  }
  if (typeof raw.test_fixture !== "boolean") fail(path, "test_fixture is not a boolean");
  if (typeof raw.snapshot_id !== "string" || raw.snapshot_id === "") {
    fail(path, "snapshot_id is missing");
  }
  if (!isObject(raw.dataset)) fail(path, "dataset is missing");
  if (!Array.isArray(raw.documents)) fail(path, "documents is not a list");
  if (raw.documents.length === 0) {
    fail(path, "it has no documents, so there is nothing to show (and no page to export)");
  }
  const results = raw.results;
  const deliveries = raw.deliveries;
  if (!isObject(results) || !isObject(deliveries)) fail(path, "results or deliveries missing");
  for (const doc of raw.documents) {
    if (!isObject(doc) || typeof doc.id !== "string") fail(path, "a document has no id");
    const result = results[doc.id];
    if (!isObject(result) || result.document_id !== doc.id) {
      fail(path, `document ${doc.id} has no result`);
    }
    if (!Array.isArray(deliveries[doc.id])) fail(path, `document ${doc.id} has no delivery log`);
  }
  const runs = raw.runs;
  if (
    !isObject(runs) ||
    !isObject(runs.summary) ||
    !Array.isArray(runs.stages) ||
    !Array.isArray(runs.models)
  ) {
    fail(path, "runs must have a summary, stages and models");
  }
  if (!isObject(raw.review) || !isObject(raw.related_run_ids) || !isObject(raw.stripped)) {
    fail(path, "review, related_run_ids or stripped missing");
  }
  if (!Array.isArray(raw.review.tasks)) fail(path, "review.tasks is not a list");
  return raw as unknown as Snapshot;
}

let cached: Snapshot | null = null;

/** The snapshot this build was made from (read and checked once per build worker). */
export function snapshot(): Snapshot {
  if (cached !== null) return cached;
  const given = process.env[SNAPSHOT_ENV];
  if (given === undefined || given === "") {
    throw new Error(`${SNAPSHOT_ENV} is not set: build the showcase with pnpm build:showcase.`);
  }
  const path = resolve(given);
  let raw: unknown;
  try {
    raw = JSON.parse(readFileSync(path, "utf8"));
  } catch (cause) {
    fail(path, `can't be read as JSON (${String(cause)})`);
  }
  cached = checkSnapshot(raw, path);
  return cached;
}

/** The snapshot's documents, newest first (as the API lists them). */
export function snapshotDocuments(): SnapshotDocument[] {
  return [...snapshot().documents].sort(
    (a, b) => Date.parse(b.created_at) - Date.parse(a.created_at) || b.id.localeCompare(a.id),
  );
}

export function snapshotResult(id: string): DocumentResult | null {
  return snapshot().results[id] ?? null;
}

export function snapshotDeliveries(id: string): SnapshotDelivery[] {
  return snapshot().deliveries[id] ?? [];
}

/** The commit as git shortens it, or the word the exporter wrote when it had none. */
export function shortCommit(commit: string): string {
  return /^[0-9a-f]{7,40}$/.test(commit) ? commit.slice(0, 12) : commit;
}
