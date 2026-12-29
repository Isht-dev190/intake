#!/usr/bin/env node
/**
 * Tests for the document page's wait sentences (src/lib/wait-text.ts; follow-up 58). They import
 * the real TypeScript module (Node strips the types); no API is involved. The field values are
 * shaped as `results.py` sends them (`waiting_limit` is a pydantic `timedelta`, "P7D").
 *
 * Usage: node --test scripts/wait-text.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import {
  RUN_SPEND_CAP,
  describeResume,
  describeWaitStreak,
  durationWords,
} from "../src/lib/wait-text.ts";

/** A sentence as the page reads it, with each timestamp as `<iso>`. */
function read(pieces) {
  return pieces.map((p) => (typeof p === "string" ? p : `<${p.at}>`)).join("");
}

const SINCE = "2026-12-20T10:00:00Z";
const STOPS = "2026-12-27T10:00:00Z";
/** A fixed clock, as `describeResume` takes one (the page passes `Date.now`). */
const clockAt = (iso) => () => Date.parse(iso);
/** Before every resume time it is used with. */
const BEFORE_RESUME = clockAt("2026-12-29T12:00:00Z");

describe("durationWords", () => {
  test("reads the durations pydantic sends for a timedelta", () => {
    assert.equal(durationWords("P7D"), "7 days");
    assert.equal(durationWords("P1D"), "1 day");
    assert.equal(durationWords("P1DT12H"), "1 day 12 hours");
    assert.equal(durationWords("PT1M30.5S"), "1 minute 30.5 seconds");
    assert.equal(durationWords("P2W"), "2 weeks");
    assert.equal(durationWords("P0D"), "no time");
  });

  test("refuses what is not a fixed-length duration, or not one at all", () => {
    for (const bad of [
      "P",
      "PT",
      "P1DT",
      "P1M",
      "P1Y",
      "7 days",
      "",
      "-P7D",
      "P7D ",
      null,
      undefined,
    ]) {
      assert.equal(durationWords(bad), null, String(bad));
    }
  });
});

describe("describeResume", () => {
  test("a known resume time is named as the earliest, with no copied jitter bound", () => {
    const text = read(describeResume({ resumes_after: "2026-12-30T00:00:00Z" }, BEFORE_RESUME));
    assert.equal(text, "Resumes no earlier than <2026-12-30T00:00:00Z>.");
    assert.doesNotMatch(text, /15 minutes/);
  });

  test("a resume time already past is said to be due, not 'no earlier than'", () => {
    for (const now of [clockAt("2026-12-30T00:00:00Z"), clockAt("2026-12-30T06:00:00Z")]) {
      assert.equal(
        read(describeResume({ resumes_after: "2026-12-30T00:00:00Z" }, now)),
        "Due since <2026-12-30T00:00:00Z>; runs when a worker picks it up.",
      );
    }
  });

  test("a recorded snapshot (no clock) never says due", () => {
    assert.equal(
      read(describeResume({ resumes_after: "2000-01-01T00:00:00Z" }, null)),
      "Resumes no earlier than <2000-01-01T00:00:00Z>.",
    );
  });

  test("no resume time (a quota's Retry-After is not stored) falls back to the provider's", () => {
    for (const resumes_after of [null, undefined, "not a time"]) {
      for (const now of [null, BEFORE_RESUME]) {
        assert.equal(
          read(describeResume({ resumes_after }, now)),
          "Resumes on its own after the provider's retry time.",
        );
      }
    }
  });
});

describe("describeResume for the per-run cap (follow-up 58)", () => {
  const MIDNIGHT = "2026-12-30T00:00:00Z";

  test("the class matches the API's", () => {
    assert.equal(RUN_SPEND_CAP, "RunSpendCapReached");
  });

  test("names the next try but says midnight doesn't reset the cap", () => {
    const text = read(
      describeResume({ resumes_after: MIDNIGHT, waiting_reason: RUN_SPEND_CAP }, BEFORE_RESUME),
    );
    assert.equal(
      text,
      `Tries again no earlier than <${MIDNIGHT}>, but midnight doesn't reset the extract` +
        " worker's per-run model-spend cap: that try runs only if the worker has restarted since.",
    );
    assert.doesNotMatch(text, /^Resumes/);
  });

  test("a try already due says it waits again unless the worker restarted", () => {
    assert.match(
      read(
        describeResume(
          { resumes_after: MIDNIGHT, waiting_reason: RUN_SPEND_CAP },
          clockAt("2026-12-30T06:00:00Z"),
        ),
      ),
      /^Due since <2026-12-30T00:00:00Z>; midnight doesn't reset .* waits again unless/,
    );
  });

  test("with no time (the inbox, or an older API) it waits for a restart, not the provider", () => {
    for (const resumes_after of [null, undefined]) {
      const text = read(describeResume({ resumes_after, waiting_reason: RUN_SPEND_CAP }, null));
      assert.match(text, /^Waits until the extract worker restarts/);
      assert.doesNotMatch(text, /provider/);
    }
  });

  test("negative: the per-day cap and other reasons keep their words", () => {
    for (const waiting_reason of ["SpendCapReached", null, undefined, "ProviderUnavailableError"]) {
      assert.equal(
        read(describeResume({ resumes_after: MIDNIGHT, waiting_reason }, BEFORE_RESUME)),
        `Resumes no earlier than <${MIDNIGHT}>.`,
      );
    }
  });
});

describe("describeWaitStreak", () => {
  test("names the streak start, the limit from waiting_limit and when waiting stops", () => {
    const text = read(
      describeWaitStreak({
        resumes_after: "2026-12-21T00:00:00Z",
        waiting_streak_since: SINCE,
        waiting_limit: "P7D",
        stops_waiting_after: STOPS,
      }),
    );
    assert.equal(
      text,
      `Waiting since <${SINCE}>; a stage may keep waiting for 7 days, so if a try after` +
        ` <${STOPS}> is deferred again, it stops and needs a manual retry.`,
    );
  });

  test("the limit's words follow the API's value, not a constant in the page", () => {
    const text = read(
      describeWaitStreak({
        resumes_after: null,
        waiting_streak_since: SINCE,
        waiting_limit: "P1DT12H",
        stops_waiting_after: "2026-12-21T22:00:00Z",
      }),
    );
    assert.match(text, /may keep waiting for 1 day 12 hours,/);
  });

  // The limit is checked only when a try asks to wait again (stages.py `_defer`); a try after it
  // that runs (a spend cap's at midnight, when the day's total resets) is not cut short.
  test("a next try at or after the limit stops it only if it is deferred again", () => {
    for (const resumes_after of [STOPS, "2026-12-28T00:00:00Z"]) {
      const text = read(
        describeWaitStreak({
          resumes_after,
          waiting_streak_since: SINCE,
          waiting_limit: "P7D",
          stops_waiting_after: STOPS,
        }),
      );
      assert.equal(
        text,
        `Waiting since <${SINCE}>; a stage may keep waiting for 7 days, so its next try, after` +
          ` <${resumes_after}>, comes after the limit (<${STOPS}>): if it is deferred again then,` +
          " it stops and needs a manual retry.",
      );
      assert.doesNotMatch(text, /and stops it|will need a manual retry/);
    }
  });

  test("an unreadable limit drops its words but keeps the times", () => {
    const text = read(
      describeWaitStreak({
        resumes_after: null,
        waiting_streak_since: SINCE,
        waiting_limit: "P1M",
        stops_waiting_after: STOPS,
      }),
    );
    assert.equal(
      text,
      `Waiting since <${SINCE}>; if a try after <${STOPS}> is deferred again, it stops and needs` +
        " a manual retry.",
    );
  });

  test("no streak fields (a showcase snapshot or an older API) gives no sentence", () => {
    assert.equal(describeWaitStreak({ resumes_after: null }), null);
    assert.equal(
      describeWaitStreak({
        resumes_after: null,
        waiting_streak_since: SINCE,
        waiting_limit: "P7D",
        stops_waiting_after: null,
      }),
      null,
    );
    assert.equal(
      describeWaitStreak({
        resumes_after: null,
        waiting_streak_since: "garbage",
        waiting_limit: "P7D",
        stops_waiting_after: STOPS,
      }),
      null,
    );
  });
});
