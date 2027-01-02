#!/usr/bin/env node
/**
 * Tests for the showcase's dataset credit (src/lib/attribution.ts, follow-up 124): shown for a
 * recorded CORD snapshot, never for the synthetic fixture, and worded as docs/evals/dataset.md
 * says. Imports the real TypeScript module (Node strips the types).
 *
 * Usage: node --test scripts/attribution.test.mjs.
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { describe, test } from "node:test";
import { fileURLToPath } from "node:url";

import {
  CORD_ATTRIBUTION,
  CORD_LICENCE_URL,
  SHOWCASE_CHANGES,
  datasetAttribution,
} from "../src/lib/attribution.ts";

const REPO = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
const FIXTURE = JSON.parse(
  readFileSync(join(REPO, "apps", "web", "fixtures", "showcase-test-snapshot.json"), "utf8"),
);
const CORD_PATTERN = "cord-v2-(train|dev|validation|test)-[0-9]{4}\\.(png|jpg)";

/** The quoted lines of dataset.md as one string, quote marks and backticks dropped. */
function quotedText() {
  const md = readFileSync(join(REPO, "docs", "evals", "dataset.md"), "utf8");
  return md
    .split("\n")
    .filter((line) => line.trimStart().startsWith("> "))
    .map((line) => line.trimStart().slice(2).trim())
    .join(" ")
    .replaceAll("`", "");
}

describe("datasetAttribution", () => {
  test("a recorded CORD snapshot credits the dataset", () => {
    const credit = datasetAttribution({
      test_fixture: false,
      dataset: { ...FIXTURE.dataset, filename_pattern: CORD_PATTERN },
    });
    assert.deepEqual(credit, {
      text: CORD_ATTRIBUTION,
      licenceUrl: CORD_LICENCE_URL,
      changes: SHOWCASE_CHANGES,
    });
  });

  test("the synthetic fixture credits nobody", () => {
    assert.equal(FIXTURE.test_fixture, true);
    assert.equal(datasetAttribution(FIXTURE), null);
  });

  test("the wording is docs/evals/dataset.md's", () => {
    const quoted = quotedText();
    assert.ok(quoted.includes(`${CORD_ATTRIBUTION} (${CORD_LICENCE_URL}).`), "attribution drifted");
    assert.ok(quoted.includes(SHOWCASE_CHANGES), "showcase Changes line drifted");
  });
});
