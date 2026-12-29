#!/usr/bin/env node
/**
 * Tests for the showcase banner's dirty-tree reading (src/lib/snapshot-tree.ts; follow-up 840).
 * They import the real TypeScript module (Node strips the types).
 *
 * Usage: node --test scripts/snapshot-tree.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import { isWorkingTree, sourceTreeDirty } from "../src/lib/snapshot-tree.ts";

describe("sourceTreeDirty", () => {
  test("an untracked recorder file alone is not a dirty tree", () => {
    const source = { commit: "1014266", tree_dirty: true, working_tree: { verified: true, dirty: false } };
    assert.equal(sourceTreeDirty(source), false);
  });

  test("a tracked change is dirty", () => {
    const source = { commit: "1014266", tree_dirty: true, working_tree: { verified: true, dirty: true } };
    assert.equal(sourceTreeDirty(source), true);
  });

  test("an older snapshot without working_tree keeps tree_dirty", () => {
    assert.equal(sourceTreeDirty({ commit: "a", tree_dirty: true }), true);
    assert.equal(sourceTreeDirty({ commit: "a", tree_dirty: false }), false);
  });

  test("an unverified working_tree falls back to tree_dirty", () => {
    const source = { commit: "a", tree_dirty: true, working_tree: { verified: false, dirty: false } };
    assert.equal(sourceTreeDirty(source), true);
  });
});

describe("isWorkingTree", () => {
  test("both booleans pass", () => {
    assert.equal(isWorkingTree({ verified: true, dirty: false, untracked_count: 1 }), true);
  });

  test("a missing or mistyped field is refused", () => {
    assert.equal(isWorkingTree({ verified: true }), false);
    assert.equal(isWorkingTree({ verified: "yes", dirty: false }), false);
    assert.equal(isWorkingTree(null), false);
    assert.equal(isWorkingTree([true, false]), false);
  });
});
