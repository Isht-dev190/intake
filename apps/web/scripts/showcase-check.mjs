/**
 * The checks `build:showcase` runs on a snapshot before `next build` (docs/showcase.md), as pure
 * functions over the snapshot's bytes and the text of docs/PROJECT.md, so
 * `scripts/showcase-check.test.mjs` drives them without building. Each returns the reason to
 * refuse, or null.
 *
 * Follow-up 127: a recorded snapshot's registry row must name the snapshot file's own sha256
 * ("Snapshot sha256 `<64 hex>`"), as `scripts/export_recorded.py` wrote it in
 * `<snapshot>.sha256` and printed it when it wrote the file. The build compares the row's hash
 * (and the sidecar's, when the file has one) with the bytes it is given, so a snapshot edited
 * after export (a document added, a filename changed) is refused instead of built as written.
 * The build never prints the file's hash: the row's must come from the export, not the build.
 */
import { createHash } from "node:crypto";

/** The results registry's rows (PROJECT.md §12), by run ID (the first cell); null without §12. */
export function registryRows(projectText) {
  const text = projectText.replaceAll("\r\n", "\n");
  const start = text.search(/^## 12\. Results registry/m);
  if (start === -1) return null;
  const rest = text.slice(start);
  const end = rest.slice(1).search(/^## /m);
  const section = end === -1 ? rest : rest.slice(0, end + 1);
  const rows = new Map();
  for (const line of section.split("\n")) {
    const cell = /^\| ([a-z0-9][a-z0-9-]{2,99}) \|/.exec(line);
    if (cell) rows.set(cell[1], line);
  }
  return rows;
}

const ROW_HASH = /Snapshot sha256 `([0-9a-f]{64})`/g;

/** The sha256 (lower-case hex) of a snapshot file's bytes, as its registry row must name it. */
export function snapshotSha256(bytes) {
  return createHash("sha256").update(bytes).digest("hex");
}

/**
 * Why the snapshot (its file's bytes) can't be built for publishing, or null when it can:
 * the synthetic fixture without `--fixture` (or `--fixture` with anything else), a recorded
 * snapshot whose ID or registry runs are not §12 rows, or whose row doesn't name exactly one
 * sha256 equal to the file's.
 */
export function snapshotProblem({
  bytes,
  fixtureFlag,
  projectText,
  sidecarText = null,
  path = "the snapshot",
}) {
  let data;
  try {
    data = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
  } catch (cause) {
    return `${path} can't be read as JSON (${String(cause)})`;
  }
  if (typeof data !== "object" || data === null) return `${path} is not a snapshot object`;
  if (data.test_fixture === true) {
    if (!fixtureFlag) {
      return (
        `${path} is the synthetic test fixture; it is built only by build:showcase:fixture ` +
        "(--fixture), and a fixture build is never deployed"
      );
    }
    return null;
  }
  if (fixtureFlag) return `--fixture given, but ${path} is not the test fixture`;
  const registry = data.related_run_ids?.registry;
  if (!Array.isArray(registry) || registry.length === 0) {
    return `${path} names no results-registry run (related_run_ids.registry)`;
  }
  const rows = registryRows(projectText);
  if (rows === null) return "no results registry (## 12.) in docs/PROJECT.md";
  const missing = [data.snapshot_id, ...registry].filter((id) => !rows.has(id));
  if (missing.length > 0) {
    return (
      `not in the results registry (docs/PROJECT.md §12): ${missing.join(", ")}. ` +
      "Add the snapshot's row (and its runs) to the registry before building."
    );
  }
  const actual = snapshotSha256(bytes);
  if (sidecarText !== null) {
    const written = sidecarText.trim().split(/\s+/)[0] ?? "";
    if (written !== actual) {
      return `${path} changed after export: its bytes don't match the sha256 in its .sha256 file`;
    }
  }
  const named = [...rows.get(data.snapshot_id).matchAll(ROW_HASH)].map((m) => m[1]);
  if (named.length !== 1) {
    return (
      `the registry row of ${data.snapshot_id} must name the snapshot's sha256 once, as ` +
      `"Snapshot sha256 \`<hex>\`" with the hash export_recorded.py printed and wrote in ` +
      `<snapshot>.sha256 (the row names ${named.length})`
    );
  }
  if (named[0] !== actual) {
    return (
      `${path} is not the snapshot its registry row records (the row of ${data.snapshot_id} ` +
      `names ${named[0]}). Export it again, or build the file the row names.`
    );
  }
  return null;
}
