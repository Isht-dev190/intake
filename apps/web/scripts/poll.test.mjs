#!/usr/bin/env node
/**
 * Tests for the polling scheduler (src/lib/poll.ts; U3): the interval, the pause while the tab
 * is hidden, back-off on failures, the stop on a settled document and one check at a time. A
 * fake clock and a fake visibility drive it; no browser or API is involved.
 *
 * Usage: node --test scripts/poll.test.mjs (run by `pnpm lint` and `pnpm test`).
 */
import assert from "node:assert/strict";
import { describe, test } from "node:test";

import {
  INBOX_POLL_MS,
  MAX_BACKOFF_FACTOR,
  MAX_WAIT_POLL_MS,
  RESULT_POLL_MS,
  SLOW_POLL_MS,
  UNCHANGED_BEFORE_SLOWING,
  answerDelay,
  backoffDelay,
  startPolling,
} from "../src/lib/poll.ts";

/** A clock that runs timers only when told to, and a page whose visibility the test sets. */
function fakeEnv() {
  const timers = new Map();
  let next = 1;
  let now = 0;
  let hidden = false;
  const listeners = new Set();
  return {
    env: {
      setTimeout(run, ms) {
        const id = next++;
        timers.set(id, { at: now + ms, run });
        return id;
      },
      clearTimeout(id) {
        timers.delete(id);
      },
      hidden: () => hidden,
      onVisibilityChange(listener) {
        listeners.add(listener);
        return () => listeners.delete(listener);
      },
    },
    /** Move the clock forward, running every timer that falls due, and let promises settle. */
    async advance(ms) {
      const until = now + ms;
      for (;;) {
        const due = [...timers.entries()]
          .filter(([, t]) => t.at <= until)
          .sort((a, b) => a[1].at - b[1].at)[0];
        if (due === undefined) break;
        timers.delete(due[0]);
        now = due[1].at;
        due[1].run();
        await flush();
      }
      now = until;
      await flush();
    },
    async setHidden(value) {
      hidden = value;
      for (const listener of [...listeners]) listener();
      await flush();
    },
    now: () => now,
    pending: () => timers.size,
    listeners: () => listeners.size,
  };
}

async function flush() {
  for (let i = 0; i < 5; i++) await Promise.resolve();
}

describe("backoffDelay", () => {
  test("doubles per failure and stops at the cap", () => {
    assert.equal(backoffDelay(RESULT_POLL_MS, 0), RESULT_POLL_MS);
    assert.equal(backoffDelay(RESULT_POLL_MS, 1), 2 * RESULT_POLL_MS);
    assert.equal(backoffDelay(RESULT_POLL_MS, 2), 4 * RESULT_POLL_MS);
    assert.equal(backoffDelay(RESULT_POLL_MS, 30), MAX_BACKOFF_FACTOR * RESULT_POLL_MS);
  });

  test("the maintainer's intervals: 3 s for a result, 15 s for the inbox", () => {
    assert.equal(RESULT_POLL_MS, 3000);
    assert.equal(INBOX_POLL_MS, 15000);
  });
});

describe("startPolling", () => {
  test("checks once per interval, the first one interval after the start", async () => {
    const clock = fakeEnv();
    let ticks = 0;
    const stop = startPolling({
      intervalMs: 3000,
      env: clock.env,
      tick: async () => {
        ticks += 1;
        return "continue";
      },
    });
    await clock.advance(2999);
    assert.equal(ticks, 0);
    await clock.advance(1);
    assert.equal(ticks, 1);
    await clock.advance(9000);
    assert.equal(ticks, 4);
    stop();
  });

  test("a hidden tab schedules nothing; showing it again checks at once", async () => {
    const clock = fakeEnv();
    let ticks = 0;
    const states = [];
    const stop = startPolling({
      intervalMs: 3000,
      env: clock.env,
      onState: (s) => states.push(s.kind),
      tick: async () => {
        ticks += 1;
        return "continue";
      },
    });
    await clock.setHidden(true);
    assert.equal(clock.pending(), 0);
    await clock.advance(60_000);
    assert.equal(ticks, 0, "no check while hidden");
    assert.equal(states.at(-1), "hidden");
    await clock.setHidden(false);
    assert.equal(ticks, 1, "a check as soon as the tab shows");
    assert.equal(states.at(-1), "polling");
    stop();
  });

  test("failures back off, a throw counts as one, and a success resets the wait", async () => {
    const clock = fakeEnv();
    const answers = ["failed", "throw", "continue", "continue"];
    const at = [];
    const states = [];
    startPolling({
      intervalMs: 1000,
      env: clock.env,
      onState: (s) => states.push(s),
      tick: async () => {
        at.push(clock.now());
        const answer = answers.shift() ?? "continue";
        if (answer === "throw") throw new Error("network");
        return answer;
      },
    });
    await clock.advance(10_000);
    // 1 s, then 2 s after the first failure, 4 s after the second, then 1 s again.
    assert.deepEqual(at.slice(0, 4), [1000, 3000, 7000, 8000]);
    assert.deepEqual(
      states.filter((s) => s.kind === "failing").map((s) => [s.failures, s.nextInMs]),
      [
        [1, 2000],
        [2, 4000],
      ],
    );
  });

  test("a settled document stops polling for good and lets go of the page", async () => {
    const clock = fakeEnv();
    let ticks = 0;
    const states = [];
    startPolling({
      intervalMs: 1000,
      env: clock.env,
      onState: (s) => states.push(s.kind),
      tick: async () => {
        ticks += 1;
        return ticks === 2 ? "stop" : "continue";
      },
    });
    await clock.advance(10_000);
    assert.equal(ticks, 2);
    assert.equal(states.at(-1), "stopped");
    assert.equal(clock.pending(), 0);
    assert.equal(clock.listeners(), 0, "the visibility listener is removed");
    await clock.setHidden(true);
    await clock.setHidden(false);
    assert.equal(ticks, 2, "showing the tab again doesn't restart it");
  });

  test("never two checks at once: a slow check delays the next", async () => {
    const clock = fakeEnv();
    let running = 0;
    let most = 0;
    let release;
    let ticks = 0;
    startPolling({
      intervalMs: 1000,
      env: clock.env,
      tick: () => {
        ticks += 1;
        running += 1;
        most = Math.max(most, running);
        return new Promise((resolve) => {
          release = () => {
            running -= 1;
            resolve("continue");
          };
        });
      },
    });
    await clock.advance(1000);
    assert.equal(ticks, 1);
    await clock.advance(10_000); // the check hasn't answered: nothing else starts
    await clock.setHidden(true);
    await clock.setHidden(false); // nor on a visibility change
    assert.equal(ticks, 1);
    release();
    await flush();
    await clock.advance(1000);
    assert.equal(ticks, 2);
    assert.equal(most, 1);
  });

  test("a waiting document is next checked when it resumes, capped (review of wave 11)", async () => {
    // A per-day quota pause: resumes_after is ~24 h away. Before the fix this checked every 3 s.
    const clock = fakeEnv();
    let ticks = 0;
    const states = [];
    const stop = startPolling({
      intervalMs: RESULT_POLL_MS,
      env: clock.env,
      onState: (s) => states.push(s),
      tick: async () => {
        ticks += 1;
        return { changed: false, resumeInMs: 24 * 3600_000 - clock.now() };
      },
    });
    await clock.advance(3600_000); // one hour
    // The first check at 3 s, then one every MAX_WAIT_POLL_MS.
    assert.equal(ticks, 1 + Math.floor((3600_000 - RESULT_POLL_MS) / MAX_WAIT_POLL_MS));
    assert.ok(ticks <= 13, `${ticks} checks in an hour`);
    assert.deepEqual(states.at(-1), { kind: "slowed", nextInMs: MAX_WAIT_POLL_MS });
    stop();
  });

  test("a resume time sooner than the cap is waited for exactly; a change resets to 3 s", async () => {
    const clock = fakeEnv();
    const at = [];
    const answers = [
      { changed: false, resumeInMs: 20_000 },
      { changed: true, resumeInMs: null },
      { changed: false, resumeInMs: null },
    ];
    startPolling({
      intervalMs: RESULT_POLL_MS,
      env: clock.env,
      tick: async () => {
        at.push(clock.now());
        return answers.shift() ?? { changed: false, resumeInMs: null };
      },
    });
    await clock.advance(30_000);
    assert.deepEqual(at.slice(0, 4), [3000, 23_000, 26_000, 29_000]);
  });

  test("unchanged answers slow toward the inbox interval, never past it", async () => {
    const clock = fakeEnv();
    const at = [];
    startPolling({
      intervalMs: RESULT_POLL_MS,
      env: clock.env,
      tick: async () => {
        at.push(clock.now());
        return { changed: false, resumeInMs: null };
      },
    });
    await clock.advance(600_000);
    const gaps = at.slice(1).map((t, i) => t - at[i]);
    assert.ok(gaps.slice(0, UNCHANGED_BEFORE_SLOWING - 1).every((g) => g === RESULT_POLL_MS));
    assert.equal(Math.max(...gaps), SLOW_POLL_MS);
    assert.equal(gaps.at(-1), SLOW_POLL_MS);
  });

  test("answerDelay never goes below the interval, whatever the API sends", () => {
    assert.equal(answerDelay(RESULT_POLL_MS, 0, null), RESULT_POLL_MS);
    assert.equal(answerDelay(RESULT_POLL_MS, 0, 0), RESULT_POLL_MS); // already due
    assert.equal(answerDelay(RESULT_POLL_MS, 0, -5000), RESULT_POLL_MS); // in the past
    assert.equal(answerDelay(RESULT_POLL_MS, 0, Number.NaN), RESULT_POLL_MS);
    assert.equal(answerDelay(RESULT_POLL_MS, 0, Infinity), RESULT_POLL_MS);
    assert.equal(answerDelay(RESULT_POLL_MS, 0, 10 * 86_400_000), MAX_WAIT_POLL_MS);
    assert.equal(answerDelay(RESULT_POLL_MS, 1000, null), SLOW_POLL_MS);
    assert.equal(answerDelay(INBOX_POLL_MS, 1000, null), INBOX_POLL_MS);
  });

  test("stop() ends it: no further check, no timer, no listener", async () => {
    const clock = fakeEnv();
    let ticks = 0;
    const stop = startPolling({
      intervalMs: 1000,
      env: clock.env,
      tick: async () => {
        ticks += 1;
        return "continue";
      },
    });
    stop();
    await clock.advance(10_000);
    assert.equal(ticks, 0);
    assert.equal(clock.pending(), 0);
    assert.equal(clock.listeners(), 0);
  });

  test("hiding the tab aborts the check in flight; it counts as neither answer nor failure (follow-up 313)", async () => {
    const clock = fakeEnv();
    const signals = [];
    const states = [];
    let release = null;
    const stop = startPolling({
      intervalMs: 3000,
      env: clock.env,
      onState: (s) => states.push(s.kind),
      tick: (signal) => {
        signals.push(signal);
        if (signals.length > 1) return Promise.resolve({ changed: false, resumeInMs: null });
        // A check that answers only when aborted, as fetch does.
        return new Promise((_, reject) => {
          release = () => reject(new DOMException("aborted", "AbortError"));
          signal.addEventListener("abort", () => release());
        });
      },
    });
    await clock.advance(3000);
    assert.equal(signals.length, 1);
    assert.equal(signals[0].aborted, false);
    await clock.setHidden(true);
    assert.equal(signals[0].aborted, true, "the check in flight is aborted");
    assert.equal(states.at(-1), "hidden");
    assert.ok(!states.includes("failing"), "an aborted check is not a failure");
    assert.equal(clock.pending(), 0, "nothing scheduled while hidden");
    await clock.setHidden(false);
    assert.equal(signals.length, 2, "showing the tab checks at once");
    assert.equal(states.at(-1), "polling");
    stop();
  });

  test("a tab shown again before the aborted check ended checks once it has", async () => {
    const clock = fakeEnv();
    let calls = 0;
    let reject = null;
    const stop = startPolling({
      intervalMs: 3000,
      env: clock.env,
      tick: (signal) => {
        calls += 1;
        if (calls > 1) return Promise.resolve("continue");
        // Ignores the abort until the test lets it end.
        return new Promise((_, no) => {
          reject = () => no(new Error("late"));
          void signal;
        });
      },
    });
    await clock.advance(3000);
    await clock.setHidden(true);
    await clock.setHidden(false);
    assert.equal(calls, 1, "never two checks at once");
    reject();
    await clock.advance(0); // the aborted check ends and schedules the next at once
    await clock.advance(0); // which runs
    assert.equal(calls, 2);
    stop();
  });

  test("stop() aborts the check in flight", async () => {
    const clock = fakeEnv();
    let seen = null;
    const stop = startPolling({
      intervalMs: 1000,
      env: clock.env,
      tick: (signal) => {
        seen = signal;
        return new Promise(() => {});
      },
    });
    await clock.advance(1000);
    assert.equal(seen.aborted, false);
    stop();
    assert.equal(seen.aborted, true);
  });
});
