#!/usr/bin/env node
/**
 * Tests for the page image beside the review form (U4; src/lib/pageImage.ts): the web route's
 * parameters checked before anything reaches the API, the page list read defensively, keyboard
 * zoom and the alt text. They import the real TypeScript module (Node strips the types); no API
 * is involved.
 *
 * Usage: node --test scripts/page-image.test.mjs.
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import {
  IMAGE_CACHE_CONTROL,
  STORED_MAX_PAGES,
  ZOOM_STEPS,
  imageCacheControl,
  pageAlt,
  pageImageHref,
  parseImageRequest,
  parsePageList,
  zoomAfterKey,
  zoomLabel,
} from "../src/lib/pageImage.ts";

const DOC = "0f3c2a4e-1b2c-4d5e-8f90-123456789abc";

describe("imageCacheControl", () => {
  test("an image from an earlier generation's parse is revalidated, as the API says (follow-up 920)", () => {
    assert.equal(imageCacheControl("private, no-cache"), "private, no-cache");
  });

  test("the generation's own parse is kept privately for 5 minutes, only on the API's exact words", () => {
    assert.equal(IMAGE_CACHE_CONTROL, "private, max-age=300");
    assert.equal(imageCacheControl("private, max-age=300"), IMAGE_CACHE_CONTROL);
  });

  test("anything else is revalidated: a missing or unknown header fails toward fresh", () => {
    for (const value of [null, "", "Private, Max-Age=300", "public, max-age=31536000", "no-store"]) {
      assert.equal(imageCacheControl(value), "private, no-cache");
    }
  });
});

describe("parseImageRequest", () => {
  test("a document id, a page and a generation pass; the href round-trips", () => {
    const href = new URL(pageImageHref(DOC, 2, 3), "http://x");
    const [, , , id, page] = href.pathname.split("/");
    assert.deepEqual(parseImageRequest(id, page, href.searchParams.get("generation")), {
      documentId: DOC,
      page: 2,
      generation: 3,
    });
  });

  test("a stored page past a new parse's 25 still passes, up to parse.py STORED_MAX_PAGES (follow-up 362)", () => {
    assert.equal(STORED_MAX_PAGES, 50);
    assert.deepEqual(parseImageRequest(DOC, "30", null), { documentId: DOC, page: 30, generation: null });
    assert.deepEqual(parseImageRequest(DOC, "50", null), { documentId: DOC, page: 50, generation: null });
  });

  test("anything else is refused before the API is asked", () => {
    assert.equal(parseImageRequest("../../healthz", "1", null), null);
    assert.equal(parseImageRequest(DOC, "0", null), null);
    assert.equal(parseImageRequest(DOC, "01", null), null);
    assert.equal(parseImageRequest(DOC, String(STORED_MAX_PAGES + 1), null), null);
    assert.equal(parseImageRequest(DOC, "1", "-1"), null);
    assert.equal(parseImageRequest(DOC, "1", "1&x=y"), null);
    assert.deepEqual(parseImageRequest(DOC.toUpperCase(), "1", null), { documentId: DOC, page: 1, generation: null });
  });
});

describe("parsePageList", () => {
  test("pages in page order, once each; bad entries and sizes dropped", () => {
    const list = parsePageList({
      document_id: DOC,
      generation: 2,
      pages: [
        { page: 2, width: 595, height: 842, content_type: "image/png" },
        { page: 1, width: -1, height: "842" },
        { page: 1, width: 10, height: 10 },
        { page: 0 },
        { page: 1.5 },
        "page",
      ],
    });
    assert.deepEqual(list, {
      generation: 2,
      pages: [
        { page: 1, width: null, height: null },
        { page: 2, width: 595, height: 842 },
      ],
    });
  });

  test("a body that isn't a page list is refused", () => {
    assert.equal(parsePageList({ generation: "2", pages: [] }), null);
    assert.equal(parsePageList({ generation: 2 }), null);
    assert.equal(parsePageList(null), null);
  });
});

describe("zoom", () => {
  test("+ and = zoom in up to the last step, - out to fit, 0 back to fit", () => {
    const last = ZOOM_STEPS.length - 1;
    assert.equal(zoomAfterKey("+", 0), 1);
    assert.equal(zoomAfterKey("=", last), last);
    assert.equal(zoomAfterKey("-", 0), 0);
    assert.equal(zoomAfterKey("-", 2), 1);
    assert.equal(zoomAfterKey("0", last), 0);
    assert.equal(zoomAfterKey("a", 1), null);
  });

  test("the level is said in words", () => {
    assert.equal(zoomLabel(0), "Fit to panel");
    assert.equal(zoomLabel(ZOOM_STEPS.indexOf(2)), "200%");
  });
});

describe("pageAlt", () => {
  test("names the page and the document, not what the page says", () => {
    assert.equal(pageAlt("r.png", 1, 1), "The page of r.png, as stored after parsing: the document under review");
    assert.match(pageAlt("r.pdf", 2, 3), /^Page 2 of 3 of r\.pdf/);
  });
});
