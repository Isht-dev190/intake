#!/usr/bin/env node
/**
 * Tests for the review page's layout cache (follow-up 542; src/lib/layout-cache.ts): the ETag
 * held per document and generation is sent again, a 304 shows the held layout, a refusal drops
 * it (a document the caller can't see is never shown from the cache), and the cache stays small.
 * They import the real TypeScript module (Node strips the types); the Server Action is a fake.
 *
 * Usage: node --test scripts/layout-cache.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import { LAYOUT_ETAG, LayoutCache, layoutEtag, loadLayout } from "../src/lib/layout-cache.ts";

const DOC = "0000000a-0000-4000-8000-00000000000a";
const OTHER = "0000000b-0000-4000-8000-00000000000b";
const SHA = "a".repeat(64);
const ETAG = `"layout-v1-2-${SHA}"`;
const LAYOUT = { generation: 2, pages: [{ page: 1, width: 10, height: 10, lines: [] }] };

/** A fake Server Action: answers in order, recording the ETag each request sent. */
function fakeAsk(...answers) {
  const sent = [];
  const ask = async (etag) => {
    sent.push(etag);
    const next = answers.shift();
    assert.ok(next !== undefined, "asked more often than expected");
    return next;
  };
  return { ask, sent };
}

describe("layoutEtag", () => {
  test("accepts the API's layout ETag only", () => {
    assert.equal(layoutEtag(ETAG), ETAG);
    assert.equal(layoutEtag(`"layout-v2-17-${SHA}"`), `"layout-v2-17-${SHA}"`);
    // layout-v2 names the parse's generation too (follow-up 920: 1 after "extract again").
    assert.equal(layoutEtag(`"layout-v2-2-1-${SHA}"`), `"layout-v2-2-1-${SHA}"`);
    for (const bad of [
      `"layout-v2-2-1-1-${SHA}"`, // one generation too many
      null,
      undefined,
      7,
      `layout-v1-2-${SHA}`, // unquoted
      `W/"layout-v1-2-${SHA}"`, // weak
      `"${SHA}"`, // a page image's ETag
      `"layout-v1-2-${SHA}", "x"`, // a list
      `"layout-v1-2-${"A".repeat(64)}"`,
      `"layout-v1-2-${SHA}"\r\nx: y`,
    ]) {
      assert.equal(layoutEtag(bad), null, String(bad));
    }
    assert.ok(LAYOUT_ETAG.test(ETAG));
  });
});

describe("loadLayout", () => {
  test("the first ask sends no ETag; the next sends the one held and a 304 shows the layout", async () => {
    const cache = new LayoutCache();
    const first = fakeAsk({ ok: true, data: LAYOUT, etag: ETAG });
    assert.deepEqual(await loadLayout(cache, DOC, 2, first.ask), { ok: true, data: LAYOUT });
    assert.deepEqual(first.sent, [null]);

    const again = fakeAsk({ ok: true, notModified: true });
    assert.deepEqual(await loadLayout(cache, DOC, 2, again.ask), { ok: true, data: LAYOUT });
    assert.deepEqual(again.sent, [ETAG]);
  });

  test("keys by document and generation", async () => {
    const cache = new LayoutCache();
    await loadLayout(cache, DOC, 2, fakeAsk({ ok: true, data: LAYOUT, etag: ETAG }).ask);
    for (const [doc, generation] of [
      [DOC, 3],
      [OTHER, 2],
    ]) {
      const other = fakeAsk({ ok: false, absent: true, message: "no layout" });
      await loadLayout(cache, doc, generation, other.ask);
      assert.deepEqual(other.sent, [null]);
    }
    // The document ID's case doesn't make a second entry.
    const upper = fakeAsk({ ok: true, notModified: true });
    await loadLayout(cache, DOC.toUpperCase(), 2, upper.ask);
    assert.deepEqual(upper.sent, [ETAG]);
  });

  test("a new layout replaces the held one", async () => {
    const cache = new LayoutCache();
    await loadLayout(cache, DOC, 2, fakeAsk({ ok: true, data: LAYOUT, etag: ETAG }).ask);
    const newer = { generation: 2, pages: [] };
    const etag2 = `"layout-v2-2-${SHA}"`;
    assert.deepEqual(
      await loadLayout(cache, DOC, 2, fakeAsk({ ok: true, data: newer, etag: etag2 }).ask),
      { ok: true, data: newer },
    );
    const next = fakeAsk({ ok: true, notModified: true });
    assert.deepEqual(await loadLayout(cache, DOC, 2, next.ask), { ok: true, data: newer });
    assert.deepEqual(next.sent, [etag2]);
  });

  test("a refusal drops the held layout and is never answered from the cache", async () => {
    const cache = new LayoutCache();
    await loadLayout(cache, DOC, 2, fakeAsk({ ok: true, data: LAYOUT, etag: ETAG }).ask);
    // Another session in this tab, whose tenant lacks the document: the API answers 404.
    const refused = { ok: false, absent: true, message: "The Intake API serves no layout for this document." };
    assert.deepEqual(await loadLayout(cache, DOC, 2, fakeAsk(refused).ask), refused);
    assert.equal(cache.get(DOC, 2), undefined);
    const after = fakeAsk({ ok: false, absent: false, message: "The Intake API didn’t answer." });
    const out = await loadLayout(cache, DOC, 2, after.ask);
    assert.equal(out.ok, false);
    assert.deepEqual(after.sent, [null]);
  });

  test("a layout without a usable ETag is shown but not held", async () => {
    const cache = new LayoutCache();
    const out = await loadLayout(cache, DOC, 2, fakeAsk({ ok: true, data: LAYOUT, etag: "\"x\"" }).ask);
    assert.deepEqual(out, { ok: true, data: LAYOUT });
    assert.equal(cache.size, 0);
  });

  test("a 304 for a layout no longer held asks once more without an ETag", async () => {
    const cache = new LayoutCache();
    const asked = fakeAsk({ ok: true, notModified: true }, { ok: true, data: LAYOUT, etag: ETAG });
    assert.deepEqual(await loadLayout(cache, DOC, 2, asked.ask), { ok: true, data: LAYOUT });
    assert.deepEqual(asked.sent, [null, null]);
    // Two 304s with nothing held: refused, nothing shown.
    const empty = new LayoutCache();
    const twice = fakeAsk({ ok: true, notModified: true }, { ok: true, notModified: true });
    const out = await loadLayout(empty, DOC, 2, twice.ask);
    assert.equal(out.ok, false);
  });

  test("holds a bounded number of layouts, the least recently used going first", async () => {
    const cache = new LayoutCache(2);
    for (const generation of [1, 2, 3]) {
      const etag = `"layout-v1-${generation}-${SHA}"`;
      await loadLayout(cache, DOC, generation, fakeAsk({ ok: true, data: LAYOUT, etag }).ask);
      if (generation === 2) cache.get(DOC, 1); // generation 1 used again: 2 is now the oldest
    }
    assert.equal(cache.size, 2);
    assert.ok(cache.get(DOC, 1));
    assert.equal(cache.get(DOC, 2), undefined);
    assert.ok(cache.get(DOC, 3));
  });
});
