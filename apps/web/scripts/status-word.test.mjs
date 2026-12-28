#!/usr/bin/env node
/**
 * Tests for the inbox's status word, stage detail, source and settled state
 * (src/app/documents/status-word.ts; U3, U6, U7). They import the real TypeScript module (Node
 * strips the types); no API is involved.
 *
 * Usage: node --test scripts/status-word.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import {
  inboxFingerprint,
  isSettled,
  resultFingerprint,
  resumeInMs,
  sourceLabel,
  stageDetail,
  statusWordMark,
  stopReason,
  wasParsed,
} from "../src/app/documents/status-word.ts";

// documents.py `_LABELS` and `status_label`: every word the API can send.
const API_WORDS = [
  "Received",
  "Processing",
  "Needs review",
  "Accepted",
  "Rejected",
  "Delivered",
  "Retrying",
  "Waiting",
  "Failed",
];

describe("statusWordMark (U6)", () => {
  test("every word the API sends has its own symbol and keeps its word", () => {
    for (const word of API_WORDS) {
      const mark = statusWordMark(word);
      assert.equal(mark.label, word);
      assert.notEqual(mark.symbol, "?", word);
    }
  });

  test("a failing stage reads as a word and a symbol, not a colour alone", () => {
    assert.deepEqual(statusWordMark("Failed"), { symbol: "✗", label: "Failed", tone: "danger" });
    assert.notEqual(statusWordMark("Waiting").symbol, statusWordMark("Retrying").symbol);
  });

  test("an unknown word, or a prototype key, shows as itself with ?", () => {
    assert.deepEqual(statusWordMark("Archived"), { symbol: "?", label: "Archived", tone: "muted" });
    assert.deepEqual(statusWordMark("constructor"), {
      symbol: "?",
      label: "constructor",
      tone: "muted",
    });
  });
});

describe("sourceLabel (U7)", () => {
  test("every source in migration 0001's CHECK has a word", () => {
    assert.deepEqual(
      ["upload", "api", "email", "drive", "dataset"].map(sourceLabel),
      ["Upload", "API", "Email", "Drive", "Dataset"],
    );
  });

  test("an unknown source shows as the API sent it, never a prototype member", () => {
    assert.equal(sourceLabel("imap"), "imap");
    assert.equal(sourceLabel("toString"), "toString");
  });
});

describe("stageDetail (U6)", () => {
  test("names the failed stage when a stage is dead, retrying or waiting", () => {
    assert.equal(
      stageDetail({ position: "received", stage_status: "dead", failed_stage: "parse" }),
      "Parse failed on every attempt; needs a manual retry",
    );
    assert.equal(
      stageDetail({ position: "parsed", stage_status: "retrying", failed_stage: "extract" }),
      "Extraction failed and is being retried",
    );
    assert.equal(
      stageDetail({ position: "parsed", stage_status: "waiting", failed_stage: null }),
      "Extraction is deferred and runs again later",
    );
  });

  test("an ok document names its next stage, or why none runs", () => {
    assert.equal(
      stageDetail({ position: "accepted", stage_status: "ok", failed_stage: null }),
      "Queued for delivery",
    );
    assert.equal(
      stageDetail({ position: "needs_review", stage_status: "ok", failed_stage: null }),
      "Validated; waiting for a reviewer",
    );
    assert.equal(
      stageDetail({ position: "delivered", stage_status: "ok", failed_stage: null }),
      "Delivered; no stage runs",
    );
  });
});

describe("isSettled (U3: when polling stops)", () => {
  test("final positions, a dead stage and review stop the poll", () => {
    assert.equal(isSettled("delivered", "ok"), true);
    assert.equal(isSettled("rejected", "ok"), true);
    assert.equal(isSettled("needs_review", "ok"), true);
    assert.equal(isSettled("parsed", "dead"), true);
  });

  test("anything that still moves on its own keeps polling", () => {
    for (const position of ["received", "parsed", "extracted", "validated", "accepted"]) {
      assert.equal(isSettled(position, "ok"), false, position);
    }
    assert.equal(isSettled("received", "retrying"), false);
    assert.equal(isSettled("parsed", "waiting"), false);
    assert.equal(isSettled("delivered", "waiting"), false);
  });
});

describe("wasParsed (reprocess from parsed)", () => {
  test("only a received document has no parse output", () => {
    assert.equal(wasParsed("received"), false);
    assert.equal(wasParsed("parsed"), true);
    assert.equal(wasParsed("rejected"), true);
  });
});

describe("fingerprints", () => {
  const result = {
    document_id: "d",
    filename: "r.png",
    generation: 1,
    position: "parsed",
    stage_status: "ok",
    failed_stage: null,
    waiting_reason: null,
    waiting_since: null,
    resumes_after: null,
    extraction: null,
    validation: null,
  };

  test("a result's fingerprint changes with what the page shows", () => {
    const base = resultFingerprint(result);
    assert.equal(resultFingerprint({ ...result }), base);
    assert.notEqual(resultFingerprint({ ...result, position: "extracted" }), base);
    assert.notEqual(resultFingerprint({ ...result, generation: 2 }), base);
    assert.notEqual(resultFingerprint({ ...result, extraction: { id: "x" } }), base);
  });

  test("an inbox page's fingerprint changes with a row's update or a new row", () => {
    const row = { id: "a", updated_at: "2026-12-27T00:00:00Z", status_label: "Received" };
    const base = inboxFingerprint([row], null);
    assert.equal(inboxFingerprint([{ ...row }], null), base);
    assert.notEqual(inboxFingerprint([{ ...row, updated_at: "2026-12-27T00:00:01Z" }], null), base);
    assert.notEqual(inboxFingerprint([row, { ...row, id: "b" }], null), base);
    assert.notEqual(inboxFingerprint([row], "cursor"), base);
  });
});

describe("resumeInMs (review of wave 11)", () => {
  const NOW = Date.parse("2026-12-27T12:00:00Z");
  test("a waiting document resumes at resumes_after", () => {
    assert.equal(
      resumeInMs({ stage_status: "waiting", resumes_after: "2026-12-28T00:00:00Z" }, NOW),
      12 * 3600_000,
    );
    assert.equal(resumeInMs({ stage_status: "waiting", resumes_after: "2026-12-27T11:00:00Z" }, NOW), 0);
  });
  test("anything else, or an unreadable time, gives none", () => {
    assert.equal(resumeInMs({ stage_status: "retrying", resumes_after: "2026-12-28T00:00:00Z" }, NOW), null);
    assert.equal(resumeInMs({ stage_status: "waiting", resumes_after: null }, NOW), null);
    assert.equal(resumeInMs({ stage_status: "waiting", resumes_after: "tomorrow" }, NOW), null);
  });
});

describe("stopReason (follow-up 296: the page says why it stopped checking)", () => {
  const POSITIONS = ["received", "parsed", "extracted", "validated", "needs_review", "accepted", "rejected", "delivered"];
  const STATUSES = ["ok", "retrying", "waiting", "dead"];

  test("every settled state has its own reason, and each says how to check again", () => {
    const reasons = new Map();
    for (const position of POSITIONS) {
      for (const status of STATUSES) {
        if (!isSettled(position, status)) continue;
        const reason = stopReason(position, status);
        assert.match(reason, /stopped checking/);
        assert.match(reason, /reload|Reload|Retry/);
        reasons.set(status === "dead" ? "dead" : position, reason);
      }
    }
    assert.deepEqual([...reasons.keys()].sort(), ["dead", "delivered", "needs_review", "rejected"]);
    assert.equal(new Set(reasons.values()).size, 4);
  });

  test("a document waiting for review says a decision elsewhere shows only after a reload", () => {
    assert.match(stopReason("needs_review", "ok"), /another tab shows after a reload/);
  });
});
