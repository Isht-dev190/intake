import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";

import { flattenSegmentFiles } from "./showcase-segments.mjs";

function tree(files) {
  const root = mkdtempSync(join(tmpdir(), "showcase-segments-"));
  for (const [path, body] of Object.entries(files)) {
    mkdirSync(dirname(join(root, path)), { recursive: true });
    writeFileSync(join(root, path), body);
  }
  return root;
}

test("nested segment files (the Windows export) move to the flat names the router asks for", () => {
  const root = tree({
    "__next._tree.txt": "root tree",
    "__next.__PAGE__.txt": "root page",
    "runs/index.html": "<html>",
    "runs/__next.runs/__PAGE__.txt": "runs page",
    "documents/abc/__next.documents/$d$id/__PAGE__.txt": "doc page",
  });
  try {
    const moves = flattenSegmentFiles(root);
    assert.deepEqual(moves.sort(), [
      ["documents/abc/__next.documents/$d$id/__PAGE__.txt", "documents/abc/__next.documents.$d$id.__PAGE__.txt"],
      ["runs/__next.runs/__PAGE__.txt", "runs/__next.runs.__PAGE__.txt"],
    ]);
    assert.equal(readFileSync(join(root, "runs/__next.runs.__PAGE__.txt"), "utf8"), "runs page");
    assert.equal(
      readFileSync(join(root, "documents/abc/__next.documents.$d$id.__PAGE__.txt"), "utf8"),
      "doc page",
    );
    assert.equal(existsSync(join(root, "runs/__next.runs")), false);
    assert.equal(existsSync(join(root, "documents/abc/__next.documents")), false);
    // Files already flat (and the rest of the site) are left alone.
    assert.equal(readFileSync(join(root, "__next._tree.txt"), "utf8"), "root tree");
    assert.equal(readFileSync(join(root, "runs/index.html"), "utf8"), "<html>");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("an already flat export (Linux) is left as it is", () => {
  const root = tree({ "runs/__next.runs.__PAGE__.txt": "runs page", "runs/index.html": "<html>" });
  try {
    assert.deepEqual(flattenSegmentFiles(root), []);
    assert.equal(readFileSync(join(root, "runs/__next.runs.__PAGE__.txt"), "utf8"), "runs page");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("a flat name that exists already is refused, not overwritten", () => {
  const root = tree({
    "runs/__next.runs/__PAGE__.txt": "nested",
    "runs/__next.runs.__PAGE__.txt": "flat",
  });
  try {
    assert.throws(() => flattenSegmentFiles(root), /exists already/);
    assert.equal(readFileSync(join(root, "runs/__next.runs.__PAGE__.txt"), "utf8"), "flat");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("no out folder is no error", () => {
  assert.deepEqual(flattenSegmentFiles(join(tmpdir(), "showcase-segments-missing-0000")), []);
});
