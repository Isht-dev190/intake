/**
 * Polling for live pages (D17: polling now; U3, maintainer decision of 2026-12-27): the result
 * page every 3 s until its document settles, the inbox every 15 s, both paused while the tab is
 * hidden and slower after a failed check. A document that is waiting (deferred until
 * `resumes_after`, up to a day for a per-day quota) is next checked when it resumes, at most
 * `MAX_WAIT_POLL_MS` away; one whose answers stop changing (a stage retrying, a waiting one
 * with no resume time) slows toward `SLOW_POLL_MS` (review of wave 11).
 *
 * The scheduler is plain code with its timers and the page's visibility passed in, so
 * `scripts/poll.test.mjs` drives it with a fake clock; `documents/auto-refresh.tsx` gives it the
 * browser's. One check at a time: the next is scheduled only after the last has answered.
 *
 * Each check gets an AbortSignal: hiding the tab or stopping the poller aborts the check in
 * flight (follow-up 313), and an aborted check is neither an answer nor a failure. When the tab
 * shows again a check runs at once.
 *
 * When polling stops (follow-up 296): the result page stops for good once its document has
 * settled (`documents/status-word.ts` `isSettled`: delivered, rejected, at Needs review, or a
 * stage dead) and says why (`stopReason`); a retry, a reprocess or a reload starts it again. The
 * inbox never settles, except on a refused cursor. Every open tab polls on its own; a hidden tab
 * sends nothing.
 */

export const RESULT_POLL_MS = 3000;
export const INBOX_POLL_MS = 15000;

/** After failed checks the wait doubles, up to this many times the interval (a first value). */
export const MAX_BACKOFF_FACTOR = 8;

/** Unchanged answers in a row before the wait starts to grow (a first value: 30 s at 3 s). */
export const UNCHANGED_BEFORE_SLOWING = 10;
/** Longest wait between checks of a document whose answers don't change: the inbox's. */
export const SLOW_POLL_MS = INBOX_POLL_MS;
/**
 * Longest wait for a waiting document's resume time (a first value): a resume, a reprocess or a
 * review in another tab still shows within it, without a deferred tab checking every 3 s all day.
 */
export const MAX_WAIT_POLL_MS = 5 * 60_000;

/**
 * The wait after an answer: the interval; after `UNCHANGED_BEFORE_SLOWING` unchanged answers in a
 * row, doubled per further one up to `SLOW_POLL_MS`; and, when the answer says the document
 * resumes in `resumeInMs`, no sooner than that, capped at `MAX_WAIT_POLL_MS`. Never below the
 * interval.
 */
export function answerDelay(intervalMs: number, unchanged: number, resumeInMs: number | null): number {
  let delay = intervalMs;
  if (unchanged >= UNCHANGED_BEFORE_SLOWING) {
    const doublings = Math.min(unchanged - UNCHANGED_BEFORE_SLOWING + 1, 16);
    delay = Math.max(intervalMs, Math.min(intervalMs * 2 ** doublings, SLOW_POLL_MS));
  }
  if (resumeInMs !== null && Number.isFinite(resumeInMs)) {
    delay = Math.max(delay, Math.min(resumeInMs, MAX_WAIT_POLL_MS));
  }
  return delay;
}

/** The wait before the next check: the interval, doubled per consecutive failure, capped. */
export function backoffDelay(intervalMs: number, failures: number): number {
  if (failures <= 0) return intervalMs;
  return intervalMs * Math.min(2 ** failures, MAX_BACKOFF_FACTOR);
}

/**
 * What a check found: keep going, stop for good (a settled document), or a failed check. The
 * object form says whether the answer changed and, for a waiting document, how long until it
 * resumes (`answerDelay`); plain "continue" always waits one interval.
 */
export type TickOutcome =
  | "continue"
  | "stop"
  | "failed"
  | { changed: boolean; resumeInMs: number | null };

export type PollState =
  | { kind: "polling" }
  /** Answered, and the next check is further away than the interval (`answerDelay`). */
  | { kind: "slowed"; nextInMs: number }
  | { kind: "hidden" }
  | { kind: "failing"; failures: number; nextInMs: number }
  | { kind: "stopped" };

export type PollEnv = {
  setTimeout(run: () => void, ms: number): unknown;
  clearTimeout(handle: unknown): void;
  /** Whether the page is hidden now (`document.visibilityState === "hidden"`). */
  hidden(): boolean;
  /** Calls `listener` on every visibility change; returns the unsubscribe. */
  onVisibilityChange(listener: () => void): () => void;
};

export type PollOptions = {
  intervalMs: number;
  /**
   * One check. A throw counts as a failed check, unless `signal` was aborted (the tab was
   * hidden or the poller stopped): that check is dropped, not counted.
   */
  tick: (signal: AbortSignal) => Promise<TickOutcome>;
  env: PollEnv;
  onState?: (state: PollState) => void;
};

/**
 * Start polling: the first check one interval from now (the page was just rendered), then one
 * interval after each answer. While the page is hidden nothing is scheduled; when it shows
 * again a check runs at once. Returns the function that stops it.
 */
export function startPolling({ intervalMs, tick, env, onState }: PollOptions): () => void {
  let stopped = false;
  let running = false;
  let failures = 0;
  let unchanged = 0;
  let timer: unknown = null;
  let inFlight: AbortController | null = null;

  const report = (state: PollState) => onState?.(state);
  const clear = () => {
    if (timer !== null) env.clearTimeout(timer);
    timer = null;
  };
  const schedule = (ms: number) => {
    clear();
    if (stopped) return;
    if (env.hidden()) {
      report({ kind: "hidden" });
      return;
    }
    timer = env.setTimeout(() => {
      timer = null;
      void run();
    }, ms);
  };

  const run = async () => {
    if (stopped || running) return;
    if (env.hidden()) {
      report({ kind: "hidden" });
      return;
    }
    running = true;
    const controller = new AbortController();
    inFlight = controller;
    let outcome: TickOutcome;
    try {
      outcome = await tick(controller.signal);
    } catch {
      outcome = "failed";
    }
    running = false;
    inFlight = null;
    if (stopped) return;
    if (controller.signal.aborted) {
      // Cut short by the tab hiding: not a failure. If it showed again meanwhile, check now.
      if (env.hidden()) report({ kind: "hidden" });
      else schedule(0);
      return;
    }
    if (outcome === "stop") {
      stop();
      report({ kind: "stopped" });
      return;
    }
    if (outcome === "failed") {
      failures += 1;
      const delay = backoffDelay(intervalMs, failures);
      report({ kind: "failing", failures, nextInMs: delay });
      schedule(delay);
      return;
    }
    failures = 0;
    let delay = intervalMs;
    if (typeof outcome === "object") {
      unchanged = outcome.changed ? 0 : unchanged + 1;
      delay = answerDelay(intervalMs, unchanged, outcome.resumeInMs);
    }
    report(delay > intervalMs ? { kind: "slowed", nextInMs: delay } : { kind: "polling" });
    schedule(delay);
  };

  const unsubscribe = env.onVisibilityChange(() => {
    if (stopped) return;
    if (env.hidden()) {
      clear();
      inFlight?.abort();
      report({ kind: "hidden" });
    } else if (!running && timer === null) {
      void run(); // catch up at once: the page may be minutes old
    }
  });

  function stop() {
    stopped = true;
    clear();
    inFlight?.abort();
    unsubscribe();
  }

  report(env.hidden() ? { kind: "hidden" } : { kind: "polling" });
  schedule(intervalMs);
  return stop;
}
