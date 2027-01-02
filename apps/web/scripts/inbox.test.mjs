#!/usr/bin/env node
/**
 * Tests for the inbox's URL state and API query (src/lib/inbox.ts). They import the real
 * TypeScript module (Node strips the types); no API is involved.
 *
 * Usage: node --test scripts/inbox.test.mjs.
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import { PAGE_SIZE, documentsParams, olderHref, parseInboxQuery } from "../src/lib/inbox.ts";

describe("documentsParams", () => {
  test("a view's filter goes to the API, so a page holds that view's documents (follow-up 91)", () => {
    const query = parseInboxQuery({ position: "needs_review", status: "waiting" });
    const params = documentsParams(query);
    assert.equal(params.get("position"), "needs_review");
    assert.equal(params.get("stage_status"), "waiting");
    assert.equal(params.get("limit"), String(PAGE_SIZE));
    assert.equal(params.has("before"), false);
  });

  test("an older page sends its cursor with the filter it was issued under", () => {
    const first = parseInboxQuery({ status: "dead" });
    const href = olderHref(first, "Y3Vyc29y");
    const older = parseInboxQuery(Object.fromEntries(new URL(href, "http://x").searchParams));
    const params = documentsParams(older);
    assert.equal(params.get("before"), "Y3Vyc29y");
    assert.equal(params.get("stage_status"), "dead");
  });

  test("unknown filter values never reach the API", () => {
    const params = documentsParams(parseInboxQuery({ position: "x; drop", status: "nope" }));
    assert.deepEqual([...params.keys()], ["limit"]);
  });
});
