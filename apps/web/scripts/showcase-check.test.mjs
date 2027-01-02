#!/usr/bin/env node
/**
 * Tests for the showcase build's refusals (scripts/showcase-check.mjs; follow-ups 127, 128):
 * the fixture flag, registry rows for the snapshot and its runs, and the snapshot file's own
 * sha256 named in its registry row. Pure: no build runs.
 *
 * Usage: node --test scripts/showcase-check.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { describe, test } from "node:test";

import { registryRows, snapshotProblem, snapshotSha256 } from "./showcase-check.mjs";

const encode = (value) => new TextEncoder().encode(JSON.stringify(value));
const RECORDED = {
  snapshot_id: "showcase-20261229-000000",
  related_run_ids: { registry: ["eval-20261227-161641-598-2228"] },
  documents: [{ filename: "cord-v2-dev-0000.png" }],
};

function project(rowNote) {
  return [
    "# Project",
    "",
    "## 12. Results registry",
    "",
    "| Run ID | Date | Purpose |",
    "|---|---|---|",
    "| eval-20261227-161641-598-2228 | 2026-12-27 | dev |",
    `| showcase-20261229-000000 | 2026-12-29 | showcase snapshot. ${rowNote} |`,
    "",
    "## 13. Next",
    "| showcase-20261229-999999 | outside the registry |",
  ].join("\n");
}

describe("registryRows", () => {
  test("reads the first cell of each §12 row, and nothing past the next section", () => {
    const rows = registryRows(project("x"));
    assert.deepEqual([...rows.keys()], ["eval-20261227-161641-598-2228", "showcase-20261229-000000"]);
  });
  test("no §12: null (negative)", () => {
    assert.equal(registryRows("# Project\n\n## 11. Other\n"), null);
  });
});

describe("snapshotProblem", () => {
  test("a recorded snapshot whose row names its sha256 is built", () => {
    const bytes = encode(RECORDED);
    const text = project(`Snapshot sha256 \`${snapshotSha256(bytes)}\`.`);
    assert.equal(snapshotProblem({ bytes, fixtureFlag: false, projectText: text }), null);
  });

  test("a snapshot edited after export is refused, never printing the file's hash (negative)", () => {
    const exported = encode(RECORDED);
    const text = project(`Snapshot sha256 \`${snapshotSha256(exported)}\`.`);
    const edited = encode({ ...RECORDED, documents: [...RECORDED.documents, { filename: "extra.png" }] });
    const problem = snapshotProblem({ bytes: edited, fixtureFlag: false, projectText: text });
    assert.match(problem, /is not the snapshot its registry row records/);
    assert.ok(problem.includes(snapshotSha256(exported)), "the row's hash is named");
    assert.ok(!problem.includes(snapshotSha256(edited)), "the file's is not: rows come from the export");
  });

  test("the export's .sha256 beside the file is checked too (negative)", () => {
    const exported = encode(RECORDED);
    const hash = snapshotSha256(exported);
    const text = project(`Snapshot sha256 \`${hash}\`.`);
    const sidecarText = `${hash}  recorded.json\n`;
    assert.equal(snapshotProblem({ bytes: exported, fixtureFlag: false, projectText: text, sidecarText }), null);
    const edited = encode({ ...RECORDED, snapshot_id: RECORDED.snapshot_id, note: "edited" });
    assert.match(
      snapshotProblem({ bytes: edited, fixtureFlag: false, projectText: text, sidecarText }),
      /changed after export/,
    );
  });

  test("the sidecar format is the exporter's", () => {
    const py = readFileSync(new URL("../../../scripts/export_recorded.py", import.meta.url), "utf8");
    assert.ok(py.includes('sidecar_path(path).write_bytes(f"{digest}  {path.name}\\n".encode())'));
    assert.ok(py.includes('return path.with_name(path.name + ".sha256")'));
  });

  test("a row naming no sha256, or two, is refused and points at the export (negative)", () => {
    const bytes = encode(RECORDED);
    const hash = snapshotSha256(bytes);
    for (const note of ["Dataset manifest sha256 `" + "e".repeat(64) + "`.", `Snapshot sha256 \`${hash}\`; Snapshot sha256 \`${"0".repeat(64)}\``]) {
      const problem = snapshotProblem({ bytes, fixtureFlag: false, projectText: project(note) });
      assert.match(problem, /must name the snapshot's sha256 once/, note);
      assert.match(problem, /export_recorded\.py printed and wrote in <snapshot>\.sha256/);
      assert.ok(!problem.includes(hash), "the build never prints the file's hash");
    }
  });

  test("the registry checks still come first (negative)", () => {
    const bytes = encode({ ...RECORDED, related_run_ids: { registry: [] } });
    assert.match(
      snapshotProblem({ bytes, fixtureFlag: false, projectText: project("") }),
      /names no results-registry run/,
    );
    const unknown = encode({ ...RECORDED, snapshot_id: "showcase-20261229-999999" });
    assert.match(
      snapshotProblem({ bytes: unknown, fixtureFlag: false, projectText: project("") }),
      /not in the results registry \(docs\/PROJECT.md §12\): showcase-20261229-999999\./,
    );
  });

  test("the fixture builds only with --fixture, and --fixture only with the fixture (negative)", () => {
    const fixture = encode({ ...RECORDED, test_fixture: true });
    assert.equal(snapshotProblem({ bytes: fixture, fixtureFlag: true, projectText: "" }), null);
    assert.match(
      snapshotProblem({ bytes: fixture, fixtureFlag: false, projectText: "" }),
      /synthetic test fixture/,
    );
    assert.match(
      snapshotProblem({ bytes: encode(RECORDED), fixtureFlag: true, projectText: project("") }),
      /is not the test fixture/,
    );
  });

  test("bytes that aren't JSON are refused (negative)", () => {
    const problem = snapshotProblem({
      bytes: new Uint8Array([0x7b, 0xff]),
      fixtureFlag: false,
      projectText: project(""),
    });
    assert.match(problem, /can't be read as JSON/);
  });
});
