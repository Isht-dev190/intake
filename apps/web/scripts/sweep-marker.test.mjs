#!/usr/bin/env node
/**
 * Tests for the stage-run list's sweep marker (src/app/runs/sweep-marker.ts; follow-up 282): a
 * `dead` run with error class `SweptDead` is the sweeper's mark, not an attempt, and the table
 * shows neither its attempt number nor its duration as one. No API is involved.
 *
 * Usage: node --test scripts/sweep-marker.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { describe, test } from "node:test";

import { SWEPT_DEAD, isSweepMarker } from "../src/app/runs/sweep-marker.ts";

describe("isSweepMarker (follow-up 282)", () => {
  test("a dead run the sweep inserted is a marker", () => {
    assert.equal(isSweepMarker({ outcome: "dead", error_class: "SweptDead" }), true);
  });
  test("a run that died itself, or any other outcome, is an attempt (negative)", () => {
    assert.equal(isSweepMarker({ outcome: "dead", error_class: "WorkerLost" }), false);
    assert.equal(isSweepMarker({ outcome: "dead", error_class: null }), false);
    assert.equal(isSweepMarker({ outcome: "succeeded", error_class: "SweptDead" }), false);
    assert.equal(isSweepMarker({ outcome: "dead", error_class: "sweptdead" }), false);
  });
  test("the class is the one the sweeper writes", () => {
    const py = readFileSync(new URL("../../api/src/intake_api/maintenance.py", import.meta.url), "utf8");
    assert.ok(py.includes(`class ${SWEPT_DEAD}(Exception):`));
    assert.ok(py.includes(`error_class=${SWEPT_DEAD}.__name__,`));
  });
  test("the stage-run table shows a marker's attempt and duration as the sweep's", () => {
    const table = readFileSync(new URL("../src/app/runs/tables.tsx", import.meta.url), "utf8");
    assert.match(table, /const marker = isSweepMarker\(run\);/);
    assert.match(table, /\{marker \? <span className="font-sans text-muted">sweep mark<\/span> : run\.attempt\}/);
    assert.match(table, /\{marker \? \(\s*<span className="font-sans text-muted">not timed<\/span>/);
  });
});
