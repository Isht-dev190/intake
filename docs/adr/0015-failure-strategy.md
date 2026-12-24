# 0015 Failure strategy: contain every failure at its stage

Status: accepted (2026-12-21). Amended the same day after review: no transaction across a network call, Postgres
timeouts, which errors are transient, and client retries turned off. Amended again after the second review: waiting
for the parser to report ready is not an attempt. Later round: the idempotency key includes the document's generation
(ADR 0012), and `dead` is a stage status, not a document state. Amended 2026-12-24: a spend cap or a provider quota
defers the document instead of failing it (section at the end).

## Context
- **CLAUDE.md §2 edge 2 and §6:**
  - one bad document or provider never takes the app down;
  - anything calling a model or a third party runs through the durable queue, with timeouts, retries with backoff
    and jitter, idempotency keys and dead-letter handling;
  - the UI reads state from the database only.
- **Patterns and their sources** (`docs/research/2026-12-19-intake-architecture-options.md` §3):
  - timeouts everywhere;
  - retries at one layer only (AWS: 3 retries at each of 5 layers gives 243x the load);
  - retry budgets;
  - bulkheads;
  - a pause instead of a circuit breaker (Microsoft: message-driven systems with DLQs often need no breaker);
  - poison-message handling;
  - alerting on queue age, not just queue length;
  - graceful degradation;
  - shallow liveness and deep readiness checks.
- **Queue:** Procrastinate provides retry strategies without jitter (ADR 0011).

## Options
1. **Do nothing / simplest:** fail fast, with retries done by hand from the UI.
2. Retries and dead letter only; add the rest after the first outage.
3. A circuit-breaker library around each provider, plus retries.
4. Delegate to a workflow engine (Hatchet, Temporal).
5. **The full containment set below.**

## Decision
Option 5, built across S2 in the roadmap's order.

**2.1: timeouts and retries**
- **Timeouts:** every Ollama, Gemini, parser, object-store and webhook call has one, and so does Postgres
  (`statement_timeout` and `idle_in_transaction_session_timeout` on every app role). The first values are guesses,
  labelled as such, and are replaced by measured latency percentiles once 1.5 and 2.1 have data.
- **One retry layer:** only the queue retries, using Procrastinate's exponential wait plus full jitter that we add.
  Built-in client and SDK retries are turned off (for example, the default retries in AWS-style S3 clients). Waiting
  for the parser to report ready does not count as an attempt (ADR 0010).
- **Transient vs permanent:** timeouts, 5xx, 408 and 429 are transient (Gemini's free tier signals rate limits with
  429; general knowledge, checked in 1.5). Other 4xx errors are permanent and not retried. Schema-invalid model output
  gets at most one repair attempt inside the same job attempt, counted in the run record; if that also fails, the error
  is permanent.

**2.2: idempotency**
- Every stage is safe to run twice: keyed by document, generation, stage and artefact version (ADR 0012).

**2.3: containment**
- **No transaction across a network call:** a job never holds a database transaction open while it calls a model, the
  parser, the object store or a webhook (ADR 0009). Slow providers then hold worker slots, not database connections,
  so the API's pool is unaffected.
- **Bulkheads:** one queue and worker pool per stage (ADR 0012).
- **Provider pause:**
  - after N consecutive failures, a provider gets `paused_until`, and its jobs wait without burning attempts;
  - a probe un-pauses it;
  - the Gemini route stays restricted to public samples (ADR 0004).
- **Poison documents:** after max attempts the stage status goes `dead` (the position is unchanged; ADR 0012), a Sentry issue is raised, and the UI offers
  "retry".
- **Queue-age alerts:** per stage, on the age of the oldest job.
- **Health checks:**
  - `/healthz/live` checks only that the process responds;
  - `/healthz/ready` checks Postgres only;
  - Ollama is reported as "degraded", never "unhealthy".

**2.4: drills**
- A fault-injection script kills a worker, stops Ollama, points a webhook at an endpoint returning 500, and holds model
  responses for 90 s with many extract jobs in flight while checking that the API still answers.
- Each drill becomes a postmortem in `docs/incidents/`.

**Numbers** (attempt counts, backoff base, pause threshold N, retry budget) are **proposals** set in 2.1 and tuned
from the drills.

## Consequences
- **Easier:** outages degrade processing instead of breaking the app, and every failure path is tested and
  documented.
- **Harder:** the most upfront work in the roadmap, and the pause and probe logic must itself be tested.
- **Regret risk in 12 months:** thresholds set without data cause flapping pauses. Mitigation: tune them from the
  drills, and log every pause and resume.

## Cost
$0 at 1x, 10x and 100x. Sentry's Developer plan allows 5,000 errors a month; noisy errors are rate-limited (PROJECT.md
§7).

## Revisit when
- A drill or a real incident shows a failure that crosses stages.
- Retries exceed the retry budget during an outage (measured).
- A live backend is deployed (add automatic rollback, CLAUDE.md §7).

## Amendment 2026-12-24: deferral
Maintainer decision: waiting is better than dropping. A document stopped by a spend cap or a provider quota waits and
resumes on its own; it does not go dead (follow-ups 35 and 38 recorded that it did).
- **Mechanism:** stage work raises `intake_api.queue.Deferred(until, reason)`. The stage runner closes the stage run
  as `deferred` (error class = the reason's class name), sets the document's stage status to `waiting` (position
  unchanged) and, in the same transaction, schedules the same stage job for `until` (`intake_enqueue_stage`'s new
  `p_scheduled_at`, migration 0005; at most two days ahead). The current job ends succeeded. On resume the stage
  status goes back to `ok`.
- **Not an attempt:** a stage's attempts are counted in its stage runs for the generation, `deferred` runs left out,
  in both the stage runner and the sweeper. Deferrals never use up attempts and never reset them.
- **Bounded (review M2):** a stage may keep deferring for at most 7 days (`queue.MAX_DEFERRED_WAIT`, a first value),
  counted by the database clock from the start of the first deferred run since the stage's last other run for that
  generation. The deferral that finds the wait used up goes dead instead (`DeferralLimitReached`), so a document can
  wait past 7 days by one deferral at most and never waits unseen for ever.
- **What defers (extract):** `SpendCapReached`, per day or per run, until the next UTC midnight plus a random 0 to
  15 min (review L7, a first value), so capped documents don't all resume at 00:00:00. Midnight resets only the
  per-day total: in the extract worker the per-run cap spans the worker's life (follow-up 38), so a document deferred
  by it can pass only at a resume after the worker restarts (a restart does not run it early; it waits for its
  scheduled time), and goes dead when the 7 days run out. HTTP 429 (rate limit or quota) until now + Retry-After,
  kept within 30 s to 24 h, or 15 min without one: first values, not measured.
- **What doesn't:** timeouts, 5xx and 408 stay normal retries that use attempts; permanent errors still go dead. A
  call whose estimate alone is above the per-run or per-day cap can never pass, so it is permanent
  (`SpendEstimateOverCap`, dead), not deferred.
- **Shown:** `GET /documents` and `/documents/{id}` return `waiting_reason` (the error class of the stage's latest
  deferred run) and `waiting_since` while a document waits, and `resumes_after` (the next UTC midnight) for a spend
  cap; a quota's Retry-After is not stored, so its resume time is not shown.
- **Around it:** a scheduled job takes the document lock in `mutex` mode, so a reprocess isn't stuck behind it. The
  sweeper leaves a `waiting` document with its scheduled job alone and requeues one whose job vanished. Manual retry
  stays for dead stages only (409 for `waiting`); reprocess works and supersedes the scheduled job. The UI label is
  "Waiting".
- **Still open:** the provider pause (2.3) is not built; each waiting document re-calls the provider once when it
  comes due.
