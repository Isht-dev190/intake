#!/usr/bin/env node
/**
 * Tests for the words the web app gives pipeline states (src/lib/status.ts). They import the
 * real TypeScript module (Node strips the types); no API is involved.
 *
 * Usage: node --test scripts/status.test.mjs.
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import { describeWaitingReason, taskStatusMark } from "../src/lib/status.ts";

describe("describeWaitingReason", () => {
  test("a parse waiting for the parser has words of its own (follow-up 122)", () => {
    assert.equal(describeWaitingReason("ParserNotReadyError"), "The parser is busy or restarting");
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
