#!/usr/bin/env node
/**
 * Tests for the words the web app gives pipeline states (src/lib/status.ts). They import the
 * real TypeScript module (Node strips the types); no API is involved.
 *
 * Usage: node --test scripts/status.test.mjs.
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import { describeProgress, describeWaitingReason, taskStatusMark } from "../src/lib/status.ts";

describe("describeWaitingReason", () => {
  test("a parse waiting for the parser has words of its own (follow-up 122)", () => {
    assert.equal(describeWaitingReason("ParserNotReadyError"), "The parser is busy or restarting");
  });

  test("the per-run and per-day spend caps have words of their own (follow-up 58)", () => {
    assert.equal(
      describeWaitingReason("RunSpendCapReached"),
      "The extract worker's per-run model-spend cap is reached",
    );
    assert.equal(describeWaitingReason("SpendCapReached"), "The per-day model-spend cap is reached");
  });

  test("a reason this build doesn't know shows its class, and no reason says so", () => {
    assert.equal(describeWaitingReason("SomethingNew"), "Deferred (SomethingNew)");
    assert.equal(describeWaitingReason(null), "Deferred; the reason is not recorded");
  });
});

describe("taskStatusMark", () => {
  test("an unknown status shows as its own word", () => {
    assert.deepEqual(taskStatusMark("later"), { symbol: "?", label: "later", tone: "muted" });
  });
});

describe("describeProgress (follow-up 49)", () => {
  test("a failing stage is named: the failed one first, else the next from the position", () => {
    assert.equal(
      describeProgress("parsed", "retrying", null),
      "The extraction stage failed and is being retried automatically.",
    );
    assert.equal(
      describeProgress("received", "dead", "parse"),
      "The parse stage failed on every attempt and has stopped. The document needs a manual retry.",
    );
    // failed_stage wins over the position's next stage.
    assert.match(describeProgress("received", "dead", "validate"), /^The validation stage /);
    assert.match(describeProgress("accepted", "retrying", null), /^The delivery stage /);
  });

  test("a waiting stage says it runs again and nothing is dropped", () => {
    assert.equal(
      describeProgress("parsed", "waiting", "extract"),
      "The extraction stage is deferred (for example by a spend cap or a provider quota) and runs" +
        " again later. Nothing is dropped.",
    );
  });

  test("an ok document in flight waits for its next stage", () => {
    assert.equal(describeProgress("received", "ok", null), "Waiting for the parse stage.");
    assert.equal(describeProgress("parsed", "ok", null), "Waiting for the extraction stage.");
    assert.equal(describeProgress("extracted", "ok", null), "Waiting for the validation stage.");
  });

  test("an ok document at an end or decision point says where it ended", () => {
    assert.equal(describeProgress("rejected", "ok", null), "The document was rejected.");
    assert.equal(
      describeProgress("needs_review", "ok", null),
      "Validation finished: the document needs review.",
    );
    assert.equal(describeProgress("delivered", "ok", null), "The document was delivered.");
    assert.equal(describeProgress("accepted", "ok", null), "Validation finished.");
    assert.equal(describeProgress("validated", "ok", null), "Validation finished.");
  });

  test("no stage known never reads 'The the next stage stage'", () => {
    assert.equal(
      describeProgress("needs_review", "retrying", null),
      "A stage failed and is being retried automatically.",
    );
    assert.match(describeProgress("delivered", "dead", null), /^A stage failed on every attempt/);
    assert.equal(describeProgress("unknown", "ok", null), "Waiting for the next stage.");
  });

  test("a stage this build doesn't know shows as its own word", () => {
    assert.match(describeProgress("parsed", "dead", "ocr"), /^The ocr stage failed/);
  });
});
