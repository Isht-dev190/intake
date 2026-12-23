# 0011 Job queue: Procrastinate on Postgres

Status: accepted (2026-12-21). The maintainer chose option 3; the assistant had recommended option 2.
Amended the same day after review: the sweeper works tenant by tenant, Procrastinate's migrations go through Alembic,
and finished jobs are cleaned up. Later rounds: job arguments carry the document's
generation, the sweeper skips retrying and dead stages, and the `maintenance` role runs it.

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
