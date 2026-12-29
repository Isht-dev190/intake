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

## Outcome 2026-12-25: containment (2.3) built
Built to the decision above, with two deviations that are **proposed and await the maintainer's
decision** (CLAUDE.md §3.3); neither is accepted by this outcome:
1. **A single 429 pauses the provider at once**, for its Retry-After (up to 24 h), where the
   decision says a pause follows N consecutive failures. It is behind
   `INTAKE_EXTRACT_PAUSE_ON_QUOTA`, off by default, so the code follows the N-failures rule until
   the maintainer decides. With it on, one 429 carrying a daily quota's Retry-After stops every
   tenant's extraction on that provider for up to 24 h.
2. **The pause is built without per-provider queues**, which ADR 0011 and the decision log
   (2026-12-24, "provider pause needs per-provider queues") said it needs: one shared `extract`
   queue, and a paused provider's documents defer instead (follow-up 35).

Code: `intake_api.containment`, hooked into `ExtractStage`; state in `provider_pauses`
(migration 0014); tests in `tests/test_containment.py` (scripted providers only). Every number
is a first value, not measured, to be tuned from the 2.4 drills.
- **Provider pause:**
  - `PAUSE_AFTER_FAILURES` = 3 transient failures in a row (timeouts, connection errors, 5xx,
    408, and 429 by default) pause the provider for 60 s, doubling with each pause in a row,
    capped at 1 h. The count starts again after 10 min without a failure.
  - Only a call admitted under the current pause epoch counts: a failure from a call admitted
    before the latest pause began starts no new pause and leaves the probe lease alone.
  - Proposed (deviation 1, off by default): a 429 pauses it at once, for its Retry-After within
    30 s to 24 h (15 min without one), the same wait the document's own deferral uses.
  - While paused, a document defers (`ProviderPaused`, not an attempt) until the pause's end plus
    0 to 60 s of jitter, and makes no call.
  - When the pause ends, one caller takes a probe lease (300 s, the stage timeout) and calls.
    The others defer for 30 to 45 s and check again. Success ends the pause. A transient failure
    pauses again with the next backoff step. A probe with no outcome releases its lease.
  - Any answer counts as health, a refusal included. A reply that breaks the protocol is
    neutral.
  - The document whose call trips the pause keeps its own handling: 429 defers, 5xx and
    timeouts use an attempt. A document that brings the provider down every time still goes
    dead.
  - Per provider, with no failover: a paused Gemini doesn't stop Ollama or the rules baseline,
    and documents never move to another model (ADR 0014; the ADR 0004 guard is untouched).
  - Global, not tenant-owned. Provider health is one fact for every tenant, and the row holds no
    tenant data. So it has no RLS; it is a named exception in `test_rls_matrix.py`, and only
    `extract` can read or write it.
  - Every pause and resume is logged, as Consequences asks.
- **Bulkheads:**
  - Per stage: one queue and worker process per stage with its own `--concurrency`, as before.
    Procrastinate 3.12 limits concurrency per worker only; it has no cap per queue across
    workers.
  - Per provider (new): a cap on calls in flight within one extract worker
    (`INTAKE_OLLAMA_MAX_CONCURRENCY` = 1, `INTAKE_GEMINI_MAX_CONCURRENCY` = 2).
  - A job waits up to 10 s for a slot, then defers (`ProviderBusy`) for 30 to 60 s. The 10 s
    plus two 140 s calls stays under the 300 s stage timeout.
- **One retry layer, audited:** no client retries anywhere.
  - Providers, the parser and webhooks use httpx with `retries=0` (its default) and no retry
    loop. The object store runs with `max_attempts` = 1.
  - `test_providers_make_one_request_per_call_and_never_retry` checks Ollama and Gemini on a
    503, a 429 and a refused connection.
  - The parse driver re-posts on 503 busy only while waiting for an idle parser. ADR 0010 treats
    that as waiting, not retrying.
- **Queue-age alert:** the maintenance worker logs a warning every minute for each stage whose
  oldest due job has waited over 15 min. Jobs scheduled ahead, such as deferrals, are not due.
  Sentry picks the warning up in S7.
- **Already in place before 2.3:** no transaction across a network call; poison documents going
  `dead` with a manual retry; `/healthz/live` and `/healthz/ready`, which checks Postgres only.
- **Still open** (follow-ups 104 to 107):
  - the per-provider cap is per process;
  - the pause isn't shown in the UI or the health checks, so no "Ollama degraded";
  - no retry budget;
  - the probe re-check writes a deferred stage run per waiting document every 30 s while a probe
    runs. Measure it in the 2.4 drill.

## Amendment 2026-12-27: containment across processes (follow-ups 38, 104, 105, 107)
Accepted 2026-12-27 by the maintainer. Built on branch `s1-vertical-slice` with scripted providers; drilled once on a clean commit (`fault-drill-20261227-084148`, 5 of 5 passed), which does not measure every part of it (follow-up 84). Every number is a first
value, not measured. None of this changes the decision above; it changes how the outcome of 2026-12-25 behaves.
- **Bulkhead shared by every extract worker (104):** the per-provider cap (`INTAKE_*_MAX_CONCURRENCY`) is now a cap
  across processes. Each call holds one of the provider's slot leases in `provider_slots` (migration 0022), taken and
  released in short transactions, never held in an open one. A lease lasts 300 s (the stage timeout), so a killed
  worker's slot frees itself. A job still waits up to 10 s, polling every 0.5 to 1 s, then defers (`ProviderBusy`).
- **Waiting out a probe (107):** while one caller probes a provider whose pause has ended, the others defer to the end
  of its lease plus 0 to 15 s, instead of re-checking every 30 to 45 s. The lease is sized to the probe: 60 s for its
  inputs and bulkhead wait, plus one call's timeout, plus 15 s; it is reset to one call's timeout plus 15 s as the call
  starts (at most 300 s). So each waiting document usually writes one deferred stage run per probe (two if the probe's
  call started more than 60 s after it took the lease). Nothing wakes the others early when the probe succeeds: with
  Ollama's 120 s timeout a document that deferred before the probe's call started can wait about 3.5 min, even after a
  quick success (follow-up 178).
- **Spend cap reserved before the call (38):** the extract stage holds each call's estimate against the per-run cap in
  process and against the per-day cap in Postgres (`intake_reserve_model_spend`, a definer function taking a table
  lock), and settles the hold once the call's run is recorded. Concurrent calls in any number of extract processes can
  no longer pass the per-day cap together. A hold left by a killed worker expires after 600 s. The eval harness keeps
  the older check-then-call (one sample at a time, one guard per run).
- **Shown (105):** `/healthz/ready` and `GET /runs/summary` carry `providers`: each provider whose pause no success has
  cleared, with its state (`paused`, `probing`, `pause_ended`), the pause's end and an error class. A paused or probing
  provider makes readiness `degraded` with HTTP 200; it never fails it. `api` reads four columns of `provider_pauses`.

## Amendment 2026-12-27: per-stage retry numbers (2.1, follow-up 93)
Within the decision: "Numbers ... are proposals set in 2.1 and tuned from the drills". The retry layer, full jitter and
the transient/permanent split are unchanged. Every number is a first value, not measured.
- **Per stage:** `queue.retry_policy(stage)`. Parse, extract and validate keep 5 attempts, a 2 s base and a 300 s cap
  (at most 30 s of waits). Deliver gets 10 attempts, a 5 s base and a 30 min cap: at most 2555 s (42.6 min) of waits,
  1277 s on average.
- **Evidence:** in drills `fault-drill-20261224-203321` and `fault-drill-20261227-084148` a receiver answering 500
  buried its delivery after 5 attempts of 0.03 to 0.05 s each, so a receiver down for a minute needed an operator for
  every document. In `fault-drill-20261227-084148` extract rode out a refused connection through the provider pause
  (paused after 3 attempts; delivered 76.2 s after the restore, no operator retry), so extract keeps its numbers and
  relies on the pause. No drill has measured a parse or validate outage.
- **Why these deliver numbers:** with full jitter the total wait can be anything up to its bound. In 200,000 simulated
  draws of the policy (a computation, not a measurement: seed 1, regenerated and pinned by
  `tests/test_sweeper_attempts.py::test_the_deliver_schedule_rarely_ends_within_five_minutes`) the total was under 300 s
  in 562 of them (0.281 %), so a
  5-minute receiver outage should almost never bury a delivery. Delivery attempts call no model, and ADR 0018 sets no
  bound on the schedule. The cost: after a receiver comes back, the next attempt can be up to 21 min away (the ninth
  wait's bound), and the document shows `retrying` that long. A manual retry is refused while the stage is not dead.
- **One policy per stage everywhere** (follow-up 265): each stage's worker (`worker.run`: its runner, the queue's
  retry and, for deliver, `DeliverStage`, which buries its rows when the runner won't retry), the stalled-job handler
  and the sweeper all read `queue.retry_policy(stage)`, so no component kills a stage that another would still retry.
- **The dead mark** (follow-up 140): when the sweeper or the stalled-job handler ends a stage dead, the stage's last
  attempt carries a `dead` mark, so a manual retry starts a full set of attempts again. A `retrying` or `running` last
  run is closed `dead` (that is what happened to it); a stale `succeeded`, `duplicate` or `superseded` one stays as it
  was, and a separate `dead` run with error class `SweptDead` is inserted after it (migration 0025 gives `maintenance`
  INSERT on `stage_runs`), so the history `GET /runs/summary` counts is never rewritten.
- **Unproven:** until a drill on a clean commit shows a 5-minute outage recovering with no operator retry, these
  numbers are first values (follow-up 93). The drill's webhook-500 fault is now that outage (`WEBHOOK_OUTAGE_S`,
  300 s); it has not been run in that form.

## Amendment 2026-12-27: the quota pause is on, for per-day quotas only (maintainer decision A10, follow-up 113)

Deviation 1 of the outcome of 2026-12-25 is decided: `INTAKE_EXTRACT_PAUSE_ON_QUOTA` is now **on by default**, and it
fires only on a 429 whose quota ID names a per-day quota (a Gemini `QuotaFailure` `quotaId` containing `PerDay`, the
rule the eval harness uses for its daily-quota stop). That one reply pauses the provider at once, for its Retry-After or,
without one, its `RetryInfo` delay (bounded as before, up to 24 h). Every other 429 (per-minute quotas, no quota ID,
a long delay alone) counts as one failure in a row, so the three-failure rule above decides. Built in
`containment.is_daily_quota` and `ProviderPauses.record_failure`; tests in `apps/api/tests/test_containment.py`
(per-day pause, the `RetryInfo` fallback, and the negative cases: per-minute, no quota ID, the setting off). Only
scripted providers have sent these replies so far; no real per-day 429 has been seen through the extract worker.

## Amendment 2026-12-28: containment follow-ups of wave 13 (proposed)

**Proposed, not accepted: awaiting the maintainer** (CLAUDE.md §3.3). Built on branch `s1-vertical-slice` with
scripted providers only (`apps/api/tests/test_containment_wave13.py`); no real worker, drill or provider call has met
any of it, and every number is a first value, not measured (follow-up 420). Until it is accepted, the code runs
ahead of the amendment of 2026-12-27 and the A10 amendment on the points below; where it differs, the text of
those amendments describes what was accepted, not what runs.
- **Slot leases (179):** a lease lasts 60 s (`SLOT_LEASE_S`), not 300 s, and the call holding it renews it every
  20 s (`SLOT_RENEW_S`), so a killed worker's slot frees within 60 s. A lease another call took over is never
  renewed. If the database is unreachable for over 60 s the lease can lapse while the call runs, and another worker
  may take the slot: the cap can be passed by one call for that time.
- **Waking waiters (178):** when a success clears a pause, up to 50 documents (`WAKE_MAX`) deferred on it, out of
  the 200 extract jobs due soonest (`WAKE_SCAN`), are rescheduled, staggered by the provider's cap (4 when it has
  none) every 20 s plus 0 to 5 s of jitter, never later than their own schedule. A deferral does not record its
  provider, so with two providers in use a document waiting on the other one is woken too and defers once more.
- **Spend holds (213, migration 0027):** a hold not settled (the call's cost was never recorded: a killed worker, a
  cut-off call, a failed record) lasts until the end of its UTC day, at least `SPEND_HOLD_S` (600 s), instead of
  600 s, so the per-day cap counts its estimate all day; a cut-off call's estimate is also charged to the per-run
  total. A call cancelled before the provider was called holds and charges nothing. A settle that fails after
  the run was recorded counts the call twice until midnight (follow-up 421).
- **Retry-After on a per-day quota (314):** the pause takes the longer of the Retry-After header (seconds or an
  HTTP date) and the body's `RetryInfo` delay, at least 15 min and at most 24 h, where the A10 amendment takes the
  header as sent (within 30 s to 24 h). A value over 24 h is cut to 24 h, not dropped.
- **Not changed:** the per-run cap still spans the extract worker's life, as the amendment of 2026-12-24 says.
  Wave 13 had made a run one UTC day of the worker's life; that was reverted before merge because it changes an
  accepted decision on a hard cost guardrail. Options for the maintainer (follow-up 177): keep the worker's life;
  a run per UTC day (a `SpendGuard.new_run()` called at the first call of each day); a run per deploy; or no
  per-run cap in the worker, the per-day cap alone.

## Amendment 2026-12-29: free probes (proposed, follow-up 118)

**Proposed, not accepted: awaiting the maintainer** (CLAUDE.md §3.3). Built behind a setting that defaults to the
decision as accepted; scripted providers only (`apps/api/tests/test_free_probes.py`), no drill or real provider has
met it, and every number is a first value, not measured.
- **Problem (118):** a probe's failure is an attempt of the probing document. In `fault-drill-20261225-060606` the
  only document used all 5 attempts in an outage of about 4 min; a longer outage sends each probing document `dead`
  while the others wait, and every one needs an operator retry (follow-up 93).
- **Options:** (1) keep it: a failed probe is an attempt (the decision as accepted; the default); (2) free probes:
  a probe that fails transiently defers its document to the next pause's end instead of using an attempt, a bounded
  number of times per document; (3) a probe that is not a document: a health call with no document behind it
  (Ollama's tags list, say), so no document ever probes; more change, and a health call can pass while extraction
  fails; (4) more attempts for extract only, which delays the dead mark for every failure, not just probes.
- **Built (option 2):** `INTAKE_EXTRACT_FREE_PROBES` (`ExtractStage.free_probes`), **0 by default**, so a failed
  probe stays an attempt. With N > 0, a probe whose call fails with a transient error other than a 429 (a 429 already
  defers) defers its document (`ProviderProbeFailed`, not an attempt) to the end of the pause the failure started,
  plus 0 to 60 s, at most N times per document generation, counted in its stage runs after its last dead mark (so the
  bound holds across jobs and restarts, and a manual retry gives a fresh N). The (N+1)-th failed probe is an
  attempt, so a provider that never returns still ends the document `dead` after its attempts. The call is still made
  and recorded, the pause still backs off (60 s doubling to 1 h), and the 7-day deferral bound still applies. A
  success that clears the pause wakes these documents as it wakes `ProviderPaused` ones. If the failure could not be
  recorded in the pause, the probe is an attempt. Only the probe is free: the failures that trip a pause keep their
  attempts.
- **Bound:** with N free probes an outage costs a document at most N deferred runs and N extra calls before its
  attempts start counting. N = 6 would ride out the first pause and six failed probes, 7380 s of pauses (60 + 120 +
  240 + 480 + 960 + 1920 + 3600 s, a computation from the backoff rule, not a measurement); no value is chosen.
- **Revisit when:** a drill on a clean commit runs a provider outage longer than the attempts last (follow-up 118).

## Note 2026-12-30: the per-run cap's own error class (follow-up 58)

A note, not a change to the decision: the per-run spend cap now raises `RunSpendCapReached`, a subclass of
`SpendCapReached`, so a run's error class (and the document page's words) tell it apart from the per-day cap. It
defers exactly as `SpendCapReached` does (the amendment of 2026-12-24 above); code that catches `SpendCapReached`
catches both. The page says that midnight doesn't reset the per-run cap: only a restart of the extract worker does.
Tests: `apps/api/tests/test_deferral_limits.py::test_a_per_run_cap_is_told_apart_from_the_per_day_cap`,
`apps/api/tests/test_providers.py::test_the_per_run_cap_has_its_own_class_through_reserve_too`.
