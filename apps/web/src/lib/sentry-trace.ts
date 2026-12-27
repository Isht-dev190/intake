/**
 * Tracing rules for the web app's Sentry setup (S7.2, D24; runbook docs/runbooks/sentry.md),
 * the same as the API's `intake_api.observability`:
 *
 * - off unless `INTAKE_SENTRY_TRACES_SAMPLE_RATE` is above 0 (the default is 0);
 * - the sampler follows no incoming `sampled` flag, so a request can't turn tracing on;
 * - at most `MAX_TRACES_PER_HOUR` traces per page load or server process in a clock hour,
 *   counted as their segment span is sent (the traces running at the cap still finish);
 * - trace headers go only to the Intake API's own origin (the web server's fetches to it), so
 *   the API's spans join the web request's trace. Nothing else gets them: not the browser's
 *   requests, not a third party.
 *
 * Pure functions, no Sentry import: `scripts/sentry.test.mjs` runs them under Node.
 */

// First value, not measured: traces one page load or server process sends in a clock hour.
export const MAX_TRACES_PER_HOUR = 100;

/** The share of page loads and server requests traced, from the built-in env value. */
export function tracesRate(value: string | undefined): number {
  const rate = Number(value === undefined || value.trim() === "" ? "0" : value);
  return Number.isFinite(rate) && rate > 0 && rate <= 1 ? rate : 0;
}

/** At most `limit` items in a clock hour. `take` uses one; `spent` only looks. */
export function hourlyBudget(limit: number) {
  let hour = -1;
  let used = 0;
  const roll = (now: number) => {
    const current = Math.floor(now / 3_600_000);
    if (current !== hour) {
      hour = current;
      used = 0;
    }
  };
  return {
    take(now: number = Date.now()): boolean {
      roll(now);
      if (used >= limit) return false;
      used += 1;
      return true;
    },
    spent(now: number = Date.now()): boolean {
      roll(now);
      return used >= limit;
    },
  };
}

export type HourlyBudget = ReturnType<typeof hourlyBudget>;

/** `rate` for every new trace until the hour's budget is spent, then 0; never the parent's. */
export function tracesSamplerFor(rate: number, budget: HourlyBudget): () => number {
  return () => {
    try {
      return budget.spent() ? 0 : rate;
    } catch {
      // A sampler that throws makes the SDK fall back to the parent's decision: never.
      return 0;
    }
  };
}

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/** Trace headers for requests to the API's origin only (`http://127.0.0.1:8000`, any path). */
export function apiPropagationTargets(apiUrl: string | undefined): RegExp[] {
  if (apiUrl === undefined || apiUrl === "") return [];
  let origin: string;
  try {
    origin = new URL(apiUrl).origin;
  } catch {
    return [];
  }
  if (origin === "null") return [];
  return [new RegExp(`^${escapeRegExp(origin)}(?:[/?#]|$)`, "i")];
}
