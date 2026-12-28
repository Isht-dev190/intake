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
 *   pages show must trace to a registry row (CLAUDE.md §4).
 */
import { spawnSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { flattenSegmentFiles } from "./showcase-segments.mjs";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const PROJECT = join(ROOT, "..", "..", "docs", "PROJECT.md");

function refuse(why) {
  console.error(`build:showcase: ${why}`);
  process.exit(2);
}

/** The run IDs of the results registry: the first cell of each row of PROJECT.md §12. */
function registryRunIds() {
  const text = readFileSync(PROJECT, "utf8").replaceAll("\r\n", "\n");
  const start = text.search(/^## 12\. Results registry/m);
  if (start === -1) refuse(`no results registry (## 12.) in ${PROJECT}`);
  const rest = text.slice(start);
  const end = rest.slice(1).search(/^## /m);
  const section = end === -1 ? rest : rest.slice(0, end + 1);
  const ids = new Set();
  for (const line of section.split("\n")) {
    const cell = /^\| ([a-z0-9][a-z0-9-]{2,99}) \|/.exec(line);
    if (cell) ids.add(cell[1]);
  }
  return ids;
}

/** Refuse a snapshot that can't be built for publishing (see the header). */
function checkPublishable(path, fixtureFlag) {
  let data;
  try {
    data = JSON.parse(readFileSync(path, "utf8"));
  } catch (cause) {
    refuse(`${path} can't be read as JSON (${String(cause)})`);
  }
  if (data.test_fixture === true) {
    if (!fixtureFlag) {
      refuse(
        `${path} is the synthetic test fixture; it is built only by build:showcase:fixture ` +
          "(--fixture), and a fixture build is never deployed",
      );
    }
    return;
  }
  if (fixtureFlag) refuse(`--fixture given, but ${path} is not the test fixture`);
  const registry = data.related_run_ids?.registry;
  if (!Array.isArray(registry) || registry.length === 0) {
    refuse(`${path} names no results-registry run (related_run_ids.registry)`);
  }
  const known = registryRunIds();
  const missing = [data.snapshot_id, ...registry].filter((id) => !known.has(id));
  if (missing.length > 0) {
    refuse(
      `not in the results registry (docs/PROJECT.md §12): ${missing.join(", ")}. ` +
        "Add the snapshot's row (and its runs) to the registry before building.",
    );
  }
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
checkPublishable(snapshot, args.includes("--fixture"));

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
