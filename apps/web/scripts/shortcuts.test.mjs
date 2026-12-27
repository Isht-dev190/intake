#!/usr/bin/env node
/**
 * Tests for the "?" keyboard help's list (src/lib/shortcuts.ts; follow-up 295): every site-wide
 * "g" sequence the palette runs is listed (U11: `g u` is shown in the ? help), the review
 * page's zoom keys match `zoomAfterKey`, and the list has no duplicate or empty entry. The
 * dialog itself (focus, Escape, keys not leaking to the page) needs a browser: not run here.
 *
 * Usage: node --test scripts/shortcuts.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { describe, test } from "node:test";
import { fileURLToPath } from "node:url";

import { zoomAfterKey } from "../src/lib/pageImage.ts";
import { GO_TO, HELP_KEY, SHORTCUT_GROUPS } from "../src/lib/shortcuts.ts";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const listed = (groupId) =>
  SHORTCUT_GROUPS.find((g) => g.id === groupId).shortcuts.flatMap((s) => [
    s.keys.join(" "),
    ...(s.alternative ? [s.alternative.join(" ")] : []),
  ]);

describe("keyboard help", () => {
  test("lists every g sequence, g u among them, and the ? key itself", () => {
    const global = listed("global");
    assert.ok(Object.keys(GO_TO).length >= 3);
    for (const key of Object.keys(GO_TO)) assert.ok(global.includes(`g ${key}`), `g ${key}`);
    assert.ok(global.includes("g u"));
    assert.ok(global.includes(HELP_KEY));
    assert.ok(global.includes("Ctrl K"));
  });

  test("the palette takes its g sequences from the same list, not its own copy", () => {
    const palette = readFileSync(join(ROOT, "src/components/command-palette.tsx"), "utf8");
    assert.match(palette, /import \{[^}]*\bGO_TO\b[^}]*\} from "@\/lib\/shortcuts"/);
    assert.doesNotMatch(palette, /const GO_TO\b/);
  });

  test("the review zoom keys are the ones zoomAfterKey acts on", () => {
    const review = listed("review");
    for (const key of ["+", "=", "-", "_", "0"]) {
      assert.notEqual(zoomAfterKey(key, 1), null, key);
      assert.ok(review.includes(key), key);
    }
    // Negative: a key the viewer ignores isn't offered as a zoom key.
    assert.equal(zoomAfterKey("z", 1), null);
    assert.ok(!review.includes("z"));
  });

  test("every entry has keys and words, and no group lists the same keys twice", () => {
    for (const group of SHORTCUT_GROUPS) {
      const seen = new Set();
      for (const s of group.shortcuts) {
        assert.ok(s.keys.length > 0 && s.keys.every((k) => k.length > 0), group.id);
        assert.ok(s.what.trim().length > 0, group.id);
        const id = s.keys.join(" ");
        assert.ok(!seen.has(id), `${group.id}: ${id} twice`);
        seen.add(id);
      }
    }
  });
});
