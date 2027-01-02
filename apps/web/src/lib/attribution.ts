/**
 * Dataset credit for the showcase (follow-up 124). CORD v2 is CC BY 4.0: every page that shows
 * its receipts credits it. The wording is docs/evals/dataset.md's "Licence and attribution"
 * text; its showcase line replaces the "Changes" clause, because the showcase shows Intake's
 * outputs, not CORD's labels. scripts/attribution.test.mjs checks the text against that file.
 */

import type { Snapshot } from "@/lib/snapshot";

export const CORD_LICENCE_URL = "https://creativecommons.org/licenses/by/4.0/";

export const CORD_ATTRIBUTION =
  "Receipt images and labels from CORD v2 (naver-clova-ix/cord-v2, revision 7f0115a) by NAVER Clova AI: " +
  'S. Park, S. Shin, B. Lee, J. Lee, J. Surh, M. Seo, H. Lee, "CORD: A Consolidated Receipt Dataset for Post-OCR ' +
  'Parsing", Document Intelligence Workshop at NeurIPS 2019. Licensed under CC BY 4.0';

export const SHOWCASE_CHANGES =
  "Changes: the fields, checks and outcomes shown are Intake's own outputs from these receipts, not CORD's labels.";

// scripts/export_recorded.py DEFAULT_DATASET_ID: every document of a recorded snapshot is a CORD
// v2 file, checked by sha256 and filename (ADR 0023).
const CORD_PATTERN_PREFIX = "cord-v2-";

/**
 * The credit a snapshot's pages carry, or null: a synthetic test fixture shows no CORD data, so
 * it credits nobody.
 */
export function datasetAttribution(
  snapshot: Pick<Snapshot, "test_fixture" | "dataset">,
): { text: string; licenceUrl: string; changes: string } | null {
  if (snapshot.test_fixture) return null;
  if (!snapshot.dataset.filename_pattern.startsWith(CORD_PATTERN_PREFIX)) return null;
  return { text: CORD_ATTRIBUTION, licenceUrl: CORD_LICENCE_URL, changes: SHOWCASE_CHANGES };
}
