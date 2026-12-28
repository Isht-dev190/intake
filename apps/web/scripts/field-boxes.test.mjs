#!/usr/bin/env node
/**
 * Tests for the field outlines on the review page image (U4, follow-up 299;
 * src/lib/field-boxes.ts): the layout read defensively, the match of a value against a line
 * (validate's grounding rule, `rules.grounded`, mirrored), and a line's box as percentages of its
 * page. They import the real TypeScript module (Node strips the types); no API is involved.
 *
 * Usage: node --test scripts/field-boxes.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import {
  MAX_BOXES,
  MAX_LINE_CHARS,
  boxesByPage,
  groundedIn,
  groundingBoxes,
  normText,
  parseLayout,
} from "../src/lib/field-boxes.ts";

// A receipt page in points (A4-ish), as parse stores it: lines with x0, y0, x1, y1, top-left.
const LAYOUT = {
  generation: 2,
  pages: [
    {
      page: 1,
      width: 200,
      height: 400,
      lines: [
        { text: "NASI GORENG   14.50", bbox: [10, 40, 190, 60] },
        { text: "TOTAL 4.50", bbox: [10, 300, 110, 320] },
        { text: "CASH 4.50", bbox: [10, 330, 100, 350], hidden: ["white_text"], visible_text: "CASH" },
      ],
    },
    { page: 2, width: 100, height: 100, lines: [{ text: "Total: 4.50", bbox: [0, 0, 50, 10] }] },
  ],
};

describe("groundedIn (rules.grounded, mirrored)", () => {
  test("a whole token run, case and spacing ignored", () => {
    assert.equal(groundedIn("4.50", normText("TOTAL 4.50")), true);
    assert.equal(groundedIn("nasi  goreng", normText("NASI GORENG 14.50")), true);
  });

  test("never inside a longer number or word (negative)", () => {
    assert.equal(groundedIn("4.50", normText("14.50")), false);
    assert.equal(groundedIn("1", normText("12")), false);
    assert.equal(groundedIn("13", normText("13.42")), false);
    assert.equal(groundedIn("tot", normText("TOTAL")), false);
    assert.equal(groundedIn("", normText("TOTAL")), false);
    assert.equal(groundedIn("\u200b", normText("TOTAL")), false);
  });

  test("invisible characters are out and NFKC applies, as plain_text and _norm do", () => {
    assert.equal(normText("TO\u200bTAL\u00a0\uff14.50"), "total 4.50");
    assert.equal(normText("NASI\nGORENG"), "nasi goreng");
    assert.equal(groundedIn("4.50", normText("TOTAL \u202e4.50")), true);
  });

  test("regular-expression characters in a value are matched literally", () => {
    assert.equal(groundedIn("(1.00)", normText("DISC (1.00)")), true);
    assert.equal(groundedIn("1+1", normText("1x1")), false);
    assert.equal(groundedIn("a/b", normText("A/B 2")), true);
  });
});

describe("parseLayout", () => {
  test("keeps pages in order once each, and the usable lines", () => {
    const layout = parseLayout({
      pages: [
        LAYOUT.pages[1],
        LAYOUT.pages[0],
        { ...LAYOUT.pages[0] },
        { page: 3, width: 0, height: 10, lines: [] },
        { page: 4, width: 10, height: 10 },
        { page: 0, width: 10, height: 10, lines: [] },
        "page",
      ],
    });
    assert.deepEqual(layout.pages.map((p) => p.page), [1, 2]);
    assert.equal(layout.generation, null);
    assert.equal(layout.pages[0].lines.length, 3);
  });

  test("drops lines without text or a box, and anything not a layout (negative)", () => {
    const layout = parseLayout({
      generation: 1,
      pages: [
        {
          page: 1,
          width: 10,
          height: 10,
          lines: [
            { text: 5, bbox: [0, 0, 1, 1] },
            { text: "a", bbox: [0, 0, 1] },
            { text: "a", bbox: [0, 0, "1", 1] },
            { text: "a", bbox: [5, 0, 1, 1] },
            { text: "a", bbox: [0, 0, Infinity, 1] },
            { text: "a", bbox: [0, 0, 1, 1], hidden: ["clipped"] },
            { text: "x".repeat(MAX_LINE_CHARS + 10), bbox: [0, 0, 1, 1] },
          ],
        },
      ],
    });
    assert.equal(layout.pages[0].lines.length, 1);
    assert.equal(layout.pages[0].lines[0].text.length, MAX_LINE_CHARS);
    assert.equal(parseLayout(null), null);
    assert.equal(parseLayout({ pages: "x" }), null);
  });
});

const round = (n) => Math.round(n * 1000) / 1000;

describe("groundingBoxes", () => {
  const layout = parseLayout(LAYOUT);

  test("outlines every visible line holding the value, as percentages of its page", () => {
    const boxes = groundingBoxes(layout, "4.50");
    assert.deepEqual(
      boxes.map((b) => [b.page, b.line, ...[b.left, b.top, b.width, b.height].map(round)]),
      [
        [1, 2, 5, 75, 50, 5],
        [2, 1, 0, 0, 50, 10],
      ],
    );
    const { here, elsewhere } = boxesByPage(boxes, 1);
    assert.equal(here.length, 1);
    assert.deepEqual([...elsewhere], [[2, 1]]);
  });

  test("a line's hidden text is never outlined, only what a person can see (negative)", () => {
    // "CASH 4.50" holds 4.50 only in its hidden part: no box on line 3.
    assert.ok(!groundingBoxes(layout, "4.50").some((b) => b.page === 1 && b.line === 3));
    assert.deepEqual(groundingBoxes(layout, "cash").map((b) => b.line), [3]);
  });

  test("no box for a value not printed, not found, or off the page", () => {
    assert.deepEqual(groundingBoxes(layout, null), []);
    assert.deepEqual(groundingBoxes(layout, "  "), []);
    assert.deepEqual(groundingBoxes(layout, "99.99"), []);
    const off = parseLayout({ pages: [{ page: 1, width: 10, height: 10, lines: [{ text: "x", bbox: [20, 20, 30, 30] }] }] });
    assert.deepEqual(groundingBoxes(off, "x"), []);
    const partly = parseLayout({ pages: [{ page: 1, width: 10, height: 10, lines: [{ text: "x", bbox: [-5, 5, 5, 15] }] }] });
    assert.deepEqual(groundingBoxes(partly, "x").map((b) => [b.left, b.top, b.width, b.height]), [[0, 50, 50, 50]]);
  });

  test("at most MAX_BOXES outlines for one value", () => {
    const many = parseLayout({
      pages: [{ page: 1, width: 10, height: 1000, lines: Array.from({ length: 50 }, (_, i) => ({ text: "1.00", bbox: [0, i, 1, i + 1] })) }],
    });
    assert.equal(groundingBoxes(many, "1.00").length, MAX_BOXES);
  });
});
