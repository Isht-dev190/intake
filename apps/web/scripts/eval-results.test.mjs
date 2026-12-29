#!/usr/bin/env node
/**
 * Tests for the /runs accuracy panel's words and the provider status line
 * (src/app/runs/evals.ts). They import the real TypeScript module (Node strips the types); no
 * API is involved. The values below are hand-written test inputs, not results.
 *
 * Usage: node --test scripts/eval-results.test.mjs.
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import {
  CLEAN_TREE,
  DIRTY_TREE,
  HISTORICAL,
  LABELS_AUDITED,
  LABELS_UNAUDITED,
  RESCORED,
  SELECTION_ONLY,
  WITHDRAWN,
  emptyAccuracyTitle,
  fractionText,
  providerMark,
  providerStatuses,
  resultMarks,
  withdrawal,
  withdrawnToggleLabel,
} from "../src/app/runs/evals.ts";

describe("resultMarks", () => {
  test("an unaudited, dirty, historical dev result says each of those in words", () => {
    const marks = resultMarks({
      labels_audited: false,
      working_tree_dirty: true,
      historical: true,
      split: "dev",
    });
    assert.deepEqual(marks, [LABELS_UNAUDITED, DIRTY_TREE, HISTORICAL, SELECTION_ONLY]);
    for (const mark of marks) assert.ok(mark.symbol !== "" && mark.label !== "");
  });

  test("an audited, clean, re-scored test result carries no selection-only mark", () => {
    const marks = resultMarks({
      labels_audited: true,
      working_tree_dirty: false,
      historical: false,
      split: "test",
    });
    assert.deepEqual(marks, [LABELS_AUDITED, CLEAN_TREE, RESCORED]);
  });
});

describe("withdrawn results (follow-up 204)", () => {
  const standing = {
    labels_audited: false,
    working_tree_dirty: false,
    historical: false,
    split: "test",
    withdrawn_at: null,
    withdrawn_reason: null,
  };

  test("a standing result has no withdrawal and no withdrawn mark", () => {
    assert.equal(withdrawal(standing), null);
    assert.ok(!resultMarks(standing).includes(WITHDRAWN));
    // A result from an API that sends no withdrawal fields at all stands too.
    assert.equal(withdrawal({}), null);
  });

  test("a withdrawn result says so first, in words, with when and why", () => {
    const result = { ...standing, withdrawn_at: "2026-12-30T09:00:00Z", withdrawn_reason: "made-up test reason" };
    assert.deepEqual(withdrawal(result), { at: "2026-12-30T09:00:00Z", reason: "made-up test reason" });
    const marks = resultMarks(result);
    assert.equal(marks[0], WITHDRAWN);
    assert.match(WITHDRAWN.label, /^Withdrawn/);
    assert.ok(WITHDRAWN.symbol !== "");
    assert.deepEqual(marks.slice(1), resultMarks(standing));
  });

  test("half a pair still counts as withdrawn, never as current (negative)", () => {
    assert.deepEqual(withdrawal({ withdrawn_at: "2026-12-30T09:00:00Z", withdrawn_reason: null }), {
      at: "2026-12-30T09:00:00Z",
      reason: null,
    });
    assert.deepEqual(withdrawal({ withdrawn_at: null, withdrawn_reason: "made-up test reason" }), {
      at: null,
      reason: "made-up test reason",
    });
  });

  test("an empty string or a value of the wrong type still counts as withdrawn (negative)", () => {
    // Fails safe: only null or undefined in both fields means the result stands.
    assert.deepEqual(withdrawal({ withdrawn_at: "", withdrawn_reason: "" }), { at: null, reason: null });
    assert.deepEqual(withdrawal({ withdrawn_at: 0, withdrawn_reason: false }), { at: null, reason: null });
    assert.deepEqual(withdrawal({ withdrawn_at: undefined, withdrawn_reason: "" }), { at: null, reason: null });
    assert.equal(resultMarks({ ...standing, withdrawn_at: 0 })[0], WITHDRAWN);
    assert.equal(withdrawal({ withdrawn_at: null, withdrawn_reason: undefined }), null);
  });

  test("the empty list's heading says whether withdrawn results were included", () => {
    assert.equal(emptyAccuracyTitle(false, false), "No eval result published yet");
    assert.equal(emptyAccuracyTitle(false, true), "No eval result published yet, withdrawn or not");
    assert.equal(emptyAccuracyTitle(true, false), "No older eval result");
    assert.equal(emptyAccuracyTitle(true, true), "No older eval result, withdrawn or not");
  });

  test("the switch names what it does", () => {
    assert.equal(withdrawnToggleLabel(false), "Show withdrawn results");
    assert.equal(withdrawnToggleLabel(true), "Hide withdrawn results");
  });
});

describe("fractionText", () => {
  test("shows the stored fraction exactly", () => {
    assert.equal(fractionText({ num: 7, den: 9, value: 0.7777 }), "7/9");
  });
});

describe("providerStatuses", () => {
  test("an API without the field shows no provider line", () => {
    assert.equal(providerStatuses({ counts: [] }), null);
    assert.equal(providerStatuses(null), null);
    assert.equal(providerStatuses({ providers: "paused" }), null);
  });

  test("an empty list means no provider is paused", () => {
    assert.deepEqual(providerStatuses({ providers: [] }), []);
  });

  test("entries are read defensively: `name` stands in for `provider`, junk is dropped", () => {
    const statuses = providerStatuses({
      providers: [
        { provider: "p1", state: "paused", paused_until: "2026-12-27T10:00:00Z", reason: "E 503" },
        { name: "p2", paused_until: "2026-12-27T11:00:00Z" },
        { state: "paused" },
        "p3",
        null,
      ],
    });
    assert.deepEqual(statuses, [
      { provider: "p1", state: "paused", pausedUntil: "2026-12-27T10:00:00Z", reason: "E 503" },
      { provider: "p2", state: null, pausedUntil: "2026-12-27T11:00:00Z", reason: null },
    ]);
  });
});

describe("providerMark", () => {
  test("each state has a word; an unknown state shows as its own word", () => {
    const base = { provider: "p1", pausedUntil: null, reason: null };
    assert.match(providerMark({ ...base, state: "paused" }).label, /paused/);
    assert.match(providerMark({ ...base, state: null }).label, /paused/);
    assert.match(providerMark({ ...base, state: "probing" }).label, /testing/);
    assert.match(providerMark({ ...base, state: "pause_ended" }).label, /next call/);
    assert.deepEqual(providerMark({ ...base, state: "later" }), {
      symbol: "?",
      label: "p1: later",
      tone: "muted",
    });
  });
});
