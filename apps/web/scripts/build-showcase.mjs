#!/usr/bin/env node
/**
 * Build the static showcase (S8.1; ADR 0003) into out/ from a recorded snapshot.
 *
 *   pnpm build:showcase -- --snapshot path/to/snapshot.json   (or INTAKE_RECORDED_SNAPSHOT=...)
 *   pnpm build:showcase:fixture                               (the committed test fixture)
 *
 * It sets INTAKE_RECORDED_SNAPSHOT to the snapshot's absolute path and runs `next build`;
 * next.config.ts then builds the `*.showcase.tsx` routes with `output: "export"`. Without a
 * snapshot it stops: the normal `pnpm build` is the app, not the showcase.
 *
 * Before building it refuses (docs/showcase.md):
 * - the synthetic test fixture (`test_fixture: true`) unless `--fixture` is passed, which only
 *   `build:showcase:fixture` does: a fixture build is for testing, never for deploying;
 * - a recorded snapshot whose `snapshot_id`, or any of whose `related_run_ids.registry`, is not a
 *   row of the results registry (docs/PROJECT.md §12): every duration, latency and cost the
 *   pages show must trace to a registry row (CLAUDE.md §4);
 * - a recorded snapshot whose registry row doesn't name the file's own sha256, or names another
 *   ("Snapshot sha256 `<hex>`", the hash export_recorded.py wrote; follow-up 127), or whose
 *   `<snapshot>.sha256` beside it no longer matches: a snapshot edited after export is not built.
 * The checks are `scripts/showcase-check.mjs` (tested in `scripts/showcase-check.test.mjs`).
 */
import { spawnSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { snapshotProblem } from "./showcase-check.mjs";
import { flattenSegmentFiles } from "./showcase-segments.mjs";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const PROJECT = join(ROOT, "..", "..", "docs", "PROJECT.md");

function refuse(why) {
  console.error(`build:showcase: ${why}`);
  process.exit(2);
}

function snapshotArg(argv) {
  const i = argv.indexOf("--snapshot");
  if (i !== -1) return argv[i + 1];
  return process.env.INTAKE_RECORDED_SNAPSHOT;
}

const args = process.argv.slice(2);
const given = snapshotArg(args);
if (given === undefined || given === "") {
  console.error(
    "build:showcase needs a recorded snapshot: --snapshot <file> or INTAKE_RECORDED_SNAPSHOT.\n" +
      "Export one with scripts/export_recorded.py (docs/showcase.md).",
  );
  process.exit(2);
}
const snapshot = resolve(given);
if (!existsSync(snapshot)) {
  console.error(`build:showcase: no snapshot at ${snapshot}`);
  process.exit(2);
}
const sidecar = `${snapshot}.sha256`; // written by export_recorded.py beside the snapshot
const problem = snapshotProblem({
  bytes: readFileSync(snapshot),
  fixtureFlag: args.includes("--fixture"),
  projectText: readFileSync(PROJECT, "utf8"),
  sidecarText: existsSync(sidecar) ? readFileSync(sidecar, "utf8") : null,
  path: snapshot,
});
if (problem !== null) refuse(problem);

const next = createRequire(import.meta.url).resolve("next/dist/bin/next");
const result = spawnSync(process.execPath, [next, "build"], {
  cwd: ROOT,
  stdio: "inherit",
  env: { ...process.env, INTAKE_RECORDED_SNAPSHOT: snapshot },
});
if (result.error) throw result.error;
if (result.status === 0) {
  // Windows only in practice: Next.js writes the segment prefetch files nested (see
  // showcase-segments.mjs); a static host then answers 404 to every prefetch.
  const moves = flattenSegmentFiles(join(ROOT, "out"));
  if (moves.length > 0) console.log(`build:showcase: flattened ${moves.length} segment files in out/`);
}
process.exit(result.status ?? 1);
