# 0011 Job queue: Procrastinate on Postgres

Status: accepted (2026-12-21). The maintainer chose option 3; the assistant had recommended option 2.
Amended the same day after review: the sweeper works tenant by tenant, Procrastinate's migrations go through Alembic,
and finished jobs are cleaned up. Later rounds: job arguments carry the document's
generation, the sweeper skips retrying and dead stages, and the `maintenance` role runs it. Amended 2026-12-24
(1.3) with what was verified; see "Outcome of 1.3".

## Context
- **CLAUDE.md §6:** anything calling a model or a third party runs through a durable queue, with timeouts, retries
  with backoff and jitter, idempotency keys and dead-letter handling. Redis is added only on measured need.
- **Procrastinate** (`docs/research/2026-12-19-intake-architecture-options.md` §1):
  - MIT licence; version 3.12.0 released 2026-11-19;
  - needs Postgres 15+ and Python 3.11+;
  - jobs live in Postgres tables;
  - retry strategies: `max_attempts`, `wait`, `linear_wait`, `exponential_wait`, with no built-in jitter;
  - queueing locks and priorities;
  - stalled-job detection through worker heartbeats (about 10 s; a worker counts as stalled after 30 s), but retrying
    stalled jobs is a periodic task you write;
  - its README says it is "looking for additional maintainers".
- **Job granularity:** one job per pipeline stage (ADR 0012). Ideally each stage writes its result and enqueues the
  next stage in one transaction.

## Options
1. **Do nothing:** run the stages synchronously inside the upload request. This breaks §6, and a model outage would
   fail uploads.
2. Hand-rolled Postgres queue: `SKIP LOCKED` claims, leases and heartbeats, backoff with jitter, dead status, a
   uniquely indexed idempotency key, NOTIFY wake-up. Every line is ours, and so are the subtle bugs.
3. **Procrastinate.**
4. PGMQ (an SQS-style queue inside Postgres), plus our own retry schedule and dead-letter queue.
5. Celery plus Redis. This adds Redis, and enqueueing is not part of the database transaction (a dual write).
6. Hatchet (durable workflows). A whole extra server that hides the mechanics.

## Decision
Option 3, with these conditions:
- **Thin interface:**
  - Stages enqueue through our own small interface (`enqueue(stage, document_id, tenant_id, generation, idempotency_key)`) and are
    registered as Procrastinate tasks.
  - Job arguments hold IDs and the document's generation only (ADR 0012). Each handler sets the tenant from them and
    loads the document under it before doing any work (ADR 0017).
  - Pipeline code never imports Procrastinate directly, so option 2 can replace it.
- **Transactional enqueue, verified in 1.3:** can a job be deferred inside the SQLAlchemy transaction that writes the
  stage result (ADR 0009)?
  - If yes, both happen atomically.
  - If not: commit the result first, then defer the job. A periodic sweeper re-enqueues documents whose state shows a
    pending stage with no job and a stage status of `ok`. It never touches `retrying` or `dead` stages: a dead stage
    moves only on a manual retry. Idempotent stages (2.2) make duplicates harmless.
  - The sweeper works **tenant by tenant** (ADR 0017): it reads the tenant list, then sets each tenant in turn and runs
    the normal tenant-scoped query. No role bypasses RLS.
- **We add:**
  - full jitter on retry waits;
  - the stalled-job retry task;
  - a periodic task that deletes finished jobs after a retention period (set in 1.3), so the job table stays bounded;
  - the `dead` stage status once a job exhausts its attempts (ADRs 0012, 0015).
- **Who runs them:** `maintenance` runs the sweeper and these periodic tasks in its own worker process. `importer` and
  `maintenance` can enqueue jobs (ADR 0017).
- **Version pinned exactly** and updated alone, outside Dependabot's grouped PRs (ADR 0008). Releases can include
  schema migrations (general knowledge, checked in 1.3), so each upgrade copies Procrastinate's SQL migrations into an
  Alembic revision (ADR 0009). A CI test applies every migration and runs one defer-and-fetch round trip.
- **Provider pause (ADR 0015):** whether Procrastinate can postpone a job without using up an attempt is verified in
  1.3. If it can't, extract gets one queue per provider, so a paused provider's queue is simply not consumed.
- **Acceptance test:** kill a worker mid-job. The job must be retried and the document must finish exactly once in
  effect.

## Consequences
- **Easier:** less queue code; retries, locks and priorities are already tested by the library.
- **Harder:**
  - A dependency whose maintenance is a stated risk.
  - Some mechanics are hidden. Engineering effort moves to integration, failure semantics, idempotency and the crash
    test.
  - Procrastinate's own tables are system tables without tenant RLS: every worker role can read and update every
    tenant's job rows, a documented exception (ADR 0017). A compromised worker could trigger, delay or cancel any
    tenant's stage work. The UI reads job history from our own tenant-scoped `stage_runs` table, never from
    Procrastinate's.
- **Regret risk in 12 months:** the project goes unmaintained, or a breaking release. Mitigation: the thin interface,
  and option 2 as the fallback.

## Cost
$0 in licences at every scale (MIT library, existing Postgres). 100x needs a deployed backend, which is not costed
here.

## Revisit when
- Procrastinate has no release for 6 months (a planning threshold), or hits a blocking bug.
- Transactional enqueue is impossible and the sweeper delays documents by more than 1 minute (a planning threshold).
- A needed feature is missing (for example, jitter can't be added cleanly).

## Outcome of 1.3 (2026-12-24)
- **Transactional enqueue: yes.** Procrastinate 3.12.0 defers through a plpgsql function
  (`procrastinate_defer_jobs_v2`), so a job can be created inside our own SQLAlchemy transaction. Our
  `intake_enqueue_stage(stage, document_id, generation)` database function (migration 0002) wraps it, and
  `intake_api.queue.enqueue(session, stage, document_id, generation)` calls it. The tenant comes from the
  transaction's `app.tenant_id`, not from an argument; the idempotency key is Procrastinate's queueing lock on
  stage, document and generation, so a second enqueue of a waiting job is a no-op. Upload, stage handoff, retry and
  reprocess all enqueue in the same transaction as their state change, so the sweeper is a safety net, not the
  handoff.
- **Schema:** Procrastinate's `schema.sql` for 3.12.0 is vendored verbatim (`apps/api/migrations/sql/`, with its
  MIT notice and the original file's SHA-256) and applied by Alembic revision 0002. Upgrades copy the release's
  migration files into new revisions.
- **Provider pause without using an attempt: not available.** Every retry increments `attempts`
  (`procrastinate_retry_job_v2`), so per ADR 0012 extract gets one queue per provider (built with 1.5 / 2.3).
- **Retries:** `RetryPolicy`: exponential backoff with full jitter; first values 5 attempts, 2 s base, 300 s cap
  (guesses, tuned in 2.1). Errors are transient unless known to be permanent (`queue.is_transient`): a stage's
  `PermanentError`; from the database, an integrity or data error or a SQL programming error (SQLSTATE class 42,
  privileges and missing tables or columns included, and P0002, which `intake_enqueue_stage` raises); a missing,
  refused or corrupt blob. Locks, timeouts, serialization failures and lost connections stay transient. One
  consequence: documents in flight while worker code and schema are out of step during a deploy go `dead`, and are
  recovered with the retry endpoint. A failure in the stage's finishing transaction is recorded like any other
  (review 1.3, H2).
- **Delivery is at least once.** The queue hands out one job per document at a time, but a job whose worker stops
  heartbeating is run again even if the first run is only slow. A stage run is the fence for our own tables: the
  newer run closes the older one's stage run before working, and a run writes documents, artefacts and stage runs
  only while its own stage run is still `running`, under a row lock (`StageRunner._hold_run`; tested with two
  concurrent runs, without the job row). The fence does not cover Procrastinate's job row: the stale worker still
  marks the job finished, so the newer run's own finish or retry fails and the document can be left `retrying`
  with no live job. The sweeper recovers that case (below). The cost of a double run is its work, and for extract,
  its model calls.
- **Maintenance worker** (`intake-worker maintenance`, role `maintenance`), every minute: the sweeper (tenant by
  tenant, for an `ok` or `retrying` stage with no live job: dead if that stage's latest job for the generation
  ended failed, or if it has used its attempts, counted in stage runs, which a requeue never resets; requeued
  otherwise; closing review follow-up 4) and the stalled-job check (a job whose worker stopped heartbeating for the
  stall threshold below is retried, which uses an attempt; out of attempts, the job fails and the stage goes
  `dead`). Hourly: finished-job cleanup, succeeded jobs after 7 days, failed, cancelled and aborted after 30 days
  (first values).
- **Stall threshold:** 120 s without a heartbeat (Procrastinate sends one every 10 s), used both for Procrastinate's
  own worker pruning and for the stalled-job check, so the two agree. A first value, traded between crash recovery
  time and needless double runs.
- **Tested:** the schedule is deferred by a real maintenance worker and cleanup deletes an expired job, both as
  the `maintenance` role (`test_maintenance_runs_its_periodic_jobs_and_cleanup_with_its_own_rights`).
- **Acceptance test passed:** `test_a_worker_killed_mid_job_is_retried_and_the_document_finishes_once` hard-kills a
  worker process mid-job; the stalled-job check (run with a 2 s threshold in the test) retries it and a new worker finishes the document with one
  artefact and one successful stage run (`apps/api/tests/test_queue.py`).

## Amendment 2026-12-27: no per-provider queues (maintainer decision A9, follow-up 35)

The decision above planned one extract queue per provider if Procrastinate could not postpone a job without using an
attempt. Containment (ADR 0015, outcome of 2026-12-25) was built on the one shared `extract` queue instead: a paused
provider's documents are deferred (a `stage_runs` row with outcome `deferred`, no attempt used), the per-provider
bulkhead caps concurrent calls, and the queue-age alert reports a backlog. The maintainer decided on 2026-12-27 that
this is enough: **no per-provider queues**. Consequence: while one provider is paused, its documents still pass through
the shared queue and are deferred one by one, so they take worker slots briefly and can delay another provider's
documents behind them by those short runs. Revisit when a second provider is used for real traffic and the queue-age
alert shows one provider's deferrals delaying the other's documents.
