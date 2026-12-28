#!/usr/bin/env node
/**
 * Tests for the home page's counts (U13; src/lib/overview.ts): GET /overview read defensively,
 * and each inbox view's figure taken from the API's total for exactly that view's filter
 * (src/lib/inbox.ts VIEWS), so a number and the list it links to agree. They import the real
 * TypeScript modules (Node strips the types); no API is involved.
 *
 * Usage: node --test scripts/overview.test.mjs.
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import { VIEWS, viewHref } from "../src/lib/inbox.ts";
import { countFor, parseOverview, reviewQueue } from "../src/lib/overview.ts";

const BODY = {
  tenant_id: "0000000a-0000-4000-8000-00000000000a",
  counted_at: "2026-12-27T10:00:00Z",
  documents: 8,
  by_position: { received: 1, parsed: 2, extracted: 0, validated: 0, needs_review: 3, accepted: 0, rejected: 1, delivered: 1 },
  by_stage_status: { ok: 5, retrying: 1, waiting: 1, dead: 1 },
  status_labels: { "Needs review": 3 },
};

describe("parseOverview", () => {
  test("a body without a document total or a count time is not an overview", () => {
    assert.equal(parseOverview({ ...BODY, documents: undefined }), null);
    assert.equal(parseOverview({ ...BODY, counted_at: 5 }), null);
    assert.equal(parseOverview(null), null);
  });

  test("a count that isn't a non-negative integer is dropped, not shown", () => {
    const overview = parseOverview({ ...BODY, by_position: { needs_review: -1, rejected: 1.5, delivered: "3" } });
    assert.deepEqual(overview?.byPosition, {});
    assert.equal(countFor(overview, { position: "needs_review", status: null }), null);
  });
});

describe("countFor", () => {
  const overview = parseOverview(BODY);

  test("every saved view gets the API's total for its own filter", () => {
    const byView = Object.fromEntries(VIEWS.map((v) => [v.id, countFor(overview, v.filter)]));
    assert.deepEqual(byView, {
      all: 8,
      "needs-review": 3,
      waiting: 1,
      retrying: 1,
      failed: 1,
      rejected: 1,
      delivered: 1,
    });
  });

  test("each figure links to the inbox view that lists what it counts", () => {
    const failed = VIEWS.find((v) => v.id === "failed");
    assert.equal(viewHref(failed.filter), "/documents?status=dead");
    const review = VIEWS.find((v) => v.id === "needs-review");
    assert.equal(viewHref(review.filter), "/documents?position=needs_review");
  });

  test("a filter on both a position and a status isn't answerable from these totals", () => {
    assert.equal(countFor(overview, { position: "parsed", status: "waiting" }), null);
  });
});

describe("review queue counts (follow-up 340)", () => {
  const withTasks = (review_tasks, by_position = BODY.by_position) =>
    parseOverview({ ...BODY, by_position, review_tasks });

  test("the task counts are read beside the documents at Needs review", () => {
    const overview = withTasks({ open: 3, free: 2 });
    assert.deepEqual(overview.reviewTasks, { open: 3, free: 2 });
    assert.deepEqual(reviewQueue(overview), { kind: "free", open: 3, free: 2, untasked: 0 });
  });

  test("an older API without them, or counts that can't be true, show no task figure (negative)", () => {
    for (const bad of [undefined, null, [], { open: 2 }, { open: -1, free: 0 }, { open: 1, free: 2 }, { open: "3", free: 1 }, { open: 1.5, free: 1 }]) {
      const overview = withTasks(bad);
      assert.equal(overview.reviewTasks, null, JSON.stringify(bad));
      assert.deepEqual(reviewQueue(overview), { kind: "unknown" });
    }
  });

  test("no open task, every task claimed, and documents no task covers are told apart", () => {
    assert.deepEqual(reviewQueue(withTasks({ open: 0, free: 0 })), { kind: "empty", untasked: 3 });
    assert.deepEqual(reviewQueue(withTasks({ open: 2, free: 0 })), { kind: "claimed", open: 2, untasked: 1 });
    // More tasks than documents at Needs review can't leave a negative remainder.
    assert.deepEqual(
      reviewQueue(withTasks({ open: 4, free: 4 }, { needs_review: 1 })),
      { kind: "free", open: 4, free: 4, untasked: 0 },
    );
  });
});
