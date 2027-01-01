"""Periodic upkeep, run by the `maintenance` role (ADR 0011, ADR 0017).

- `sweep`: tenant by tenant, finds documents waiting at a stage with no live job. An `ok` stage is
  re-enqueued while it has attempts left, or marked dead (`sweep_decision`; review 1.3, H2 and
  the re-review's M-a; follow-up 4). Normal handoffs don't need it: enqueue is transactional.
  A `waiting` document (a deferred stage) has a job scheduled for later, which counts as live,
  so it is left alone; if that job vanished, it is requeued now. Deferred stage runs are not
  attempts, so they never make the sweeper mark a stage dead.
- `handle_stalled`: a job whose worker died is retried, which uses an attempt; once attempts are
  used up the job fails and the stage goes dead, so a document that kills its worker every time
  can't loop forever. Attempts are the stage's runs (`stages.attempts_used`), as the runner and
  the sweeper count them, not the Procrastinate job's own: a deferral starts a new job at
  attempt 0, which would otherwise give a worker-killing document a fresh set each time. A
  stalled job whose stage job is already waiting again (the worker died after a deferral
  committed) is only ended: the waiting job does the work, and the document is never marked
  dead for it. Each job is handled on its own: one that fails is logged and left
  for the next pass, and never stops the others (review H1). Maintenance's own periodic jobs
  left `doing` by a dead maintenance worker are ended as failed (follow-up 21): they hold no
  document, and the next cron tick runs them again.
- `cleanup`: deletes finished jobs after a retention period.
- `prune_rate_limits` (follow-up 540): deletes rate-limit counters whose window ended, every
  tenant's, in bounded batches (`RATE_LIMIT_CRON`).
- `expire_drive_revokes` (follow-up 174): every tenant's queued Drive revokes past their
  deadline, through the definer `intake_expire_drive_revokes` (migration 0034), so a workspace
  that never opens the Drive screen again doesn't keep its token for good
  (`DRIVE_REVOKE_EXPIRY_CRON`). The deadline is the one each disconnect stored on its row
  (migration 0034), so this service needs no Drive setting.
- `prune_sheets_revokes` (follow-up 168): every tenant's finished Sheets revokes older than
  `SHEETS_REVOKE_KEEP_S`, through the definer `intake_prune_sheets_revokes` (migration 0034),
  which keeps pending ones and each tenant's newest (`SHEETS_REVOKE_PRUNE_CRON`).
- `queue_age`: the queue-age alert (`containment.alert_queue_age`, the oldest due job of each
  stage and of the pushes' `export` queue)
  plus three backlogs outside the job queue (follow-ups 197, 173 and 961): the oldest active
  IMAP mailbox due and not polled (`intake_imap_due_age`), and the oldest pending
  `sheet_exports` and `drive_files` rows (`intake_sheets_pending_age`,
  `intake_drive_files_pending_age`). The definer functions (migrations 0025 and 0040) return a
  count and an age only, across tenants, to `maintenance` alone. Each late backlog is a warning
  log line, as a late stage is.
- `sweep_orphans` (follow-up 18): objects in `uploads` with no document row, and in `artefacts`
  with no artefact row, once older than a grace period: an upload whose insert failed, the
  losing upload of an Idempotency-Key race, a parse whose finishing transaction never landed.
  Listed page by page from a cursor the caller keeps, so each run is bounded; reported, or
  deleted in `delete` mode. Scheduled in delete mode by the maintenance worker
  (`sweep_orphan_buckets`, every `ORPHAN_SWEEP_CRON`) since the maintainer gave `maintenance`
  list and delete on both buckets (decision A12 of 2026-12-27, ADR 0013 amendment); the worker
  skips it with a warning when the maintenance keys are missing. Each delete is claimed first
  (`_claim_for_delete`, migration 0026): under an advisory lock on the object, no row holds it,
  and it is recorded in `swept_objects`; a trigger on `documents` and `artefacts` takes the same
  lock and refuses, with a retryable error, a row naming an object recorded in the last
  `SWEPT_WINDOW_S`. So an upload of the same bytes that lands between the sweep's checks and its
  delete gets no row pointing at a missing object: it is told to retry, and stores it again.
  The store is shared by every database on the machine (dev, tests, drills' scratch ones), and
  the fixed tenants (public-samples, local-dev) exist in all of them, so a delete pass needs a
  `SweepPermit`: `INTAKE_ORPHAN_SWEEP=on` and `current_database()` equal to
  `INTAKE_ORPHAN_SWEEP_DATABASE`, checked on every pass; otherwise it deletes nothing and logs a
  warning (review of the e2e slice, H1). A key whose tenant this database doesn't have is
  another database's: counted as `foreign`, never judged (M1).
"""

import json
import logging
import re
import weakref
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Final, Literal, Protocol, cast
from uuid import UUID

import procrastinate
from sqlalchemy import (
    Delete,
    Select,
    column,
    delete,
    exists,
    extract,
    func,
    literal_column,
    not_,
    select,
    table,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import Insert, insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.expression import Exists

from intake_api import containment, logs, observability, queue
from intake_api.blobstore import ARTEFACTS, UPLOADS, BlobStoreError, StoredObject
from intake_api.ratelimit import MAX_WINDOW_S
from intake_api.schema import artefacts, documents, stage_runs, swept_objects, tenants
from intake_api.settings import Settings
from intake_api.stages import ACTIVE_STAGES, STAGE_AT, TRANSITIONS, attempts_used
from intake_api.tenancy import tenant_session

log = logging.getLogger(__name__)

# Retention (ADR 0011, set in 1.3): first values, not measured.
SUCCEEDED_RETENTION_H = 24 * 7
FAILED_RETENTION_H = 24 * 30


# drive.REVOKE_DEADLINE_CLASS: the class an expired Drive revoke is recorded with.
DRIVE_REVOKE_DEADLINE_CLASS: Final = "RevokeDeadline"


class DriveRevokesExpired(Exception):
    """The maintenance pass ended queued Drive revokes past their deadline (follow-up 174): one
    Sentry event per pass, the count in its tags."""


class SweptDead(Exception):
    """Reported when the sweeper ends a stage dead: it waited with no live job and its last job
    had failed, or its attempts were used up (follow-up 151)."""


class WorkerLost(Exception):
    """Reported when the stalled-job handler ends a stage dead: its worker stopped on the last
    attempt (follow-up 151). Also the dead stage run's `error_class`."""


def _report_dead(exc: Exception, document_id: UUID, stage: str) -> None:
    """Report a stage this module ended dead, once, after its transaction committed. Sentry off
    is a no-op; a reporting failure is logged and never stops the pass."""
    try:
        with logs.bound(document_id=document_id, stage=stage):
            observability.capture_dead(exc)
    except Exception as error:
        log.warning("dead-stage report failed (%s)", type(error).__name__)


# Per queue app (one per maintenance process; each test makes its own): the stalled jobs whose
# handling failed on the last pass (follow-up 830). A job is reported when its failure streak
# starts, as `worker.reported_task` reports a task: once, then not again until a pass in which
# it no longer fails (handled, gone, or no longer stalled). `stalled` runs every minute, so one
# job whose handling keeps failing would otherwise send up to 60 events an hour and use up the
# hourly cap that dead-stage reports share. Every failure is still logged.
_STALLED_FAILING: Final[weakref.WeakKeyDictionary[procrastinate.App, frozenset[int]]] = (
    weakref.WeakKeyDictionary()
)


def _report_task_failure(exc: Exception, task: str, **ids: object) -> None:
    try:
        with logs.bound(**ids):
            observability.capture_task_failure(exc, task)
    except Exception as error:
        log.warning("task-failure report failed (%s)", type(error).__name__)


@dataclass(frozen=True)
class SweepReport:
    requeued: int = 0
    marked_dead: int = 0


# Per document waiting at an active stage with no live job: the latest job of that stage for
# this generation (by id, so a manual retry's job counts, not the failed one before it; by task
# name, so per-provider extract queues don't change it) and the stage runs it has had so far.
# A document held at `parsed` (migration 0028, follow-up 64) waits there by design: `enqueue`
# would refuse its extract job, so it is not counted as waiting for one.
_WAITING_WITHOUT_JOB = text("""
    WITH waiting AS (
      SELECT d.id, d.position, d.generation, d.stage_status, d.updated_at,
             CAST(:stage_at AS jsonb) ->> d.position AS stage
      FROM documents d
      WHERE d.position = ANY(:positions)
        AND d.stage_status IN ('ok', 'retrying', 'waiting')
        AND NOT (d.position = 'parsed' AND d.hold_at_parsed)
        AND d.updated_at < now() - make_interval(secs => :grace_s)
        AND NOT EXISTS (
          SELECT 1 FROM procrastinate_jobs j
          WHERE j.args->>'document_id' = d.id::text
            AND j.status IN ('todo', 'doing')
        )
    )
    SELECT w.id, w.position, w.generation, w.stage_status,
      (SELECT j.status::text FROM procrastinate_jobs j
        WHERE j.args->>'document_id' = w.id::text
          AND j.args->>'generation' = w.generation::text
          AND j.task_name = 'intake.' || w.stage
        ORDER BY j.id DESC LIMIT 1) AS latest_job,
      (SELECT count(*) FROM stage_runs r
        WHERE r.document_id = w.id AND r.generation = w.generation AND r.stage = w.stage
          AND r.outcome <> 'deferred'
          -- Counted from the stage's last dead run, as `stages.attempts_used` does: a manual
          -- retry of a dead stage starts its attempts again.
          AND r.attempt > COALESCE((SELECT max(x.attempt) FROM stage_runs x
            WHERE x.document_id = w.id AND x.generation = w.generation AND x.stage = w.stage
              AND x.outcome = 'dead'), 0)) AS runs
    FROM waiting w
    ORDER BY w.updated_at
    LIMIT :limit
""")

_ENDED: Final = frozenset({"failed", "cancelled", "aborted"})


def sweep_decision(latest_job: str | None, runs: int, max_attempts: int) -> str:
    """`requeue` or `dead` for a document waiting at a stage with no live job.

    - The stage's latest job ended failed: the failure was never recorded on the document (a
      crash between the two, or a failing finish): dead, or its attempts would restart forever.
    - Otherwise the job is gone (deleted by hand, never created) or was marked succeeded by a
      stale run that a newer run had fenced (delivery is at least once): requeue while the
      stage has attempts left, counted in stage runs, which a requeue never resets.
    """
    if latest_job in _ENDED or runs >= max_attempts:
        return "dead"
    return "requeue"


async def sweep(
    sessions: async_sessionmaker[AsyncSession],
    *,
    grace_s: float = 120,
    limit: int = 500,
    max_attempts: int | None = None,
) -> SweepReport:
    """The grace period leaves a just-committed state change time to be picked up. Each stage's
    attempts are capped by its own policy (`queue.retry_policy`, as its worker's runner caps
    them); `max_attempts` overrides that for every stage (tests)."""
    async with sessions() as session:
        tenant_ids = list((await session.execute(select(tenants.c.id))).scalars())
    positions = [pos for pos, stage in STAGE_AT.items() if stage in ACTIVE_STAGES]
    stage_at = json.dumps({pos: STAGE_AT[pos] for pos in positions})
    requeued = dead = 0
    for tenant_id in tenant_ids:
        killed: list[tuple[UUID, str]] = []
        async with tenant_session(sessions, tenant_id) as session, session.begin():
            rows = (
                await session.execute(
                    _WAITING_WITHOUT_JOB,
                    {
                        "positions": positions,
                        "stage_at": stage_at,
                        "grace_s": grace_s,
                        "limit": limit,
                    },
                )
            ).all()
            for doc_id, position, generation, stage_status, latest_job, runs in rows:
                stage = STAGE_AT[position]
                cap = max_attempts
                if cap is None:
                    cap = queue.retry_policy(stage).max_attempts
                if sweep_decision(latest_job, runs, cap) == "requeue":
                    await queue.enqueue(session, stage, doc_id, generation)
                    requeued += 1
                else:
                    # Stage runs, then documents: the lock order of a stage's finish and of the
                    # stalled-job handler, so a stale runner holding its run can't deadlock this.
                    last_run = await _lock_last_run(session, doc_id, generation, stage)
                    if await _mark_dead(session, doc_id, position, generation, stage_status):
                        if last_run is not None:
                            await _close_run_dead(session, last_run)
                        dead += 1
                        killed.append((doc_id, stage))
        for doc_id, stage in killed:  # committed: report each once
            _report_dead(SweptDead("stage waited with no live job"), doc_id, stage)
    if requeued or dead:
        log.warning("sweep: requeued %d, marked dead %d", requeued, dead)
    return SweepReport(requeued=requeued, marked_dead=dead)


_jobs = table("procrastinate_jobs", column("queueing_lock"), column("status"))


def _waiting_job(stage: str, doc_id: UUID, generation: int) -> Exists:
    """The stage job of one document generation waiting in the queue, found by the queueing lock
    `intake_enqueue_stage` gives it (at most one job holds it)."""
    return exists().where(
        _jobs.c.queueing_lock == f"{stage}:{doc_id}:{generation}",
        _jobs.c.status == literal_column("'todo'"),
    )


async def _mark_dead(
    session: AsyncSession, doc_id: UUID, position: str, generation: int, from_status: str | None
) -> bool:
    """Never marks dead a `waiting` document whose stage job is scheduled: that job is live, and
    it resumes the stage (review H1)."""
    stage = STAGE_AT[position]
    guard = [
        documents.c.id == doc_id,
        documents.c.position == position,
        documents.c.generation == generation,
        not_((documents.c.stage_status == "waiting") & _waiting_job(stage, doc_id, generation)),
    ]
    if from_status is not None:
        guard.append(documents.c.stage_status == from_status)
    changed = (
        await session.execute(
            update(documents)
            .where(*guard)
            .values(stage_status="dead", failed_stage=stage, updated_at=func.now())
            .returning(documents.c.id)
        )
    ).one_or_none()
    if changed is not None:
        log.warning("stage marked dead", extra={"document_id": str(doc_id), "stage": stage})
    return changed is not None


async def _lock_last_run(
    session: AsyncSession, doc_id: UUID, generation: int, stage: str
) -> UUID | None:
    """The id of the stage's last attempt (deferrals aside), locked before the document row is
    (`sweep`); None if the stage has none."""
    run_id: UUID | None = await session.scalar(
        select(stage_runs.c.id)
        .where(
            stage_runs.c.document_id == doc_id,
            stage_runs.c.generation == generation,
            stage_runs.c.stage == stage,
            stage_runs.c.outcome != "deferred",
        )
        .order_by(stage_runs.c.attempt.desc())
        .limit(1)
        .with_for_update()
    )
    return run_id


# Outcomes of a last attempt that failed or never ended: the sweeper's verdict is theirs.
_UNFINISHED: Final = ("retrying", "running")


async def _close_run_dead(session: AsyncSession, run_id: UUID) -> None:
    """The sweeper (or the stalled-job handler) decided the stage is dead. Its last attempt
    (deferrals aside; locked by `_lock_last_run`) must end in a `dead` run, the mark from which
    `stages.attempts_used` counts again after a manual retry (follow-up 140):
    - `retrying` (its retry never came) or `running` (its worker is gone): closed `dead`, its
      error class kept (`WorkerLost` for a run that never recorded one). That is what happened
      to that attempt.
    - already `dead`: left as it is. The stage had no attempt since it last went dead (a manual
      retry whose job ended before it recorded a run), so the count already starts there.
    - any other (`succeeded`, `duplicate`, `superseded`): a run whose result is not on the
      document, which still waits at that stage's start at that generation (a stale run, or a
      row changed by hand). That run is history and stays as it was (`GET /runs/summary` counts
      it); a separate marker run is inserted after it, outcome `dead`, error class `SweptDead`,
      started and finished now (migration 0025 gives `maintenance` INSERT on `stage_runs`).
      Without a mark, a manual retry would start from the old count and its first transient
      failure would be final. If a newer run took the marker's attempt number first, nothing
      is inserted: that run is the stage's last attempt now.
    A stage with no attempt at all has nothing to mark (`sweep` passes no run)."""
    run = (
        await session.execute(
            select(
                stage_runs.c.tenant_id,
                stage_runs.c.document_id,
                stage_runs.c.generation,
                stage_runs.c.stage,
                stage_runs.c.outcome,
            ).where(stage_runs.c.id == run_id)
        )
    ).one_or_none()
    if run is None or run.outcome in ("dead", "deferred"):
        return
    if run.outcome in _UNFINISHED:
        await session.execute(
            update(stage_runs)
            .where(stage_runs.c.id == run_id, stage_runs.c.outcome == run.outcome)
            .values(
                outcome="dead",
                error_class=func.coalesce(stage_runs.c.error_class, "WorkerLost"),
                finished_at=func.coalesce(stage_runs.c.finished_at, func.now()),
            )
        )
        return
    same = [
        stage_runs.c.document_id == run.document_id,
        stage_runs.c.generation == run.generation,
        stage_runs.c.stage == run.stage,
    ]
    attempt: int = (
        await session.execute(
            select(func.coalesce(func.max(stage_runs.c.attempt), 0) + 1).where(*same)
        )
    ).scalar_one()
    marker = await session.scalar(
        insert(stage_runs)
        .values(
            tenant_id=run.tenant_id,
            document_id=run.document_id,
            generation=run.generation,
            stage=run.stage,
            attempt=attempt,
            outcome="dead",
            error_class=SweptDead.__name__,
            started_at=func.now(),
            finished_at=func.now(),
        )
        .on_conflict_do_nothing(index_elements=["document_id", "generation", "stage", "attempt"])
        .returning(stage_runs.c.id)
    )
    log.warning(
        "dead stage's last run was %s (left as it was); %s",
        run.outcome,
        "marker run added" if marker is not None else "a newer run exists; no marker added",
        extra={"stage_run_id": str(run_id), "document_id": str(run.document_id)},
    )


async def handle_stalled(
    app: procrastinate.App,
    sessions: async_sessionmaker[AsyncSession],
    policy: queue.RetryPolicy | None = None,
    *,
    seconds_since_heartbeat: float = queue.STALLED_AFTER_S,
) -> int:
    """Returns the number of stalled jobs handled, maintenance's own included. Each job is
    capped by its stage's own policy (`queue.retry_policy`, as that stage's runner caps it);
    `policy` overrides that for every stage (tests). A job whose handling fails is logged and
    left `doing` for the next pass; the jobs after it are still handled. It is reported once
    per failure streak of that job ID (`_STALLED_FAILING`, follow-up 830)."""
    handled = 0
    previous = _STALLED_FAILING.get(app, frozenset())
    failing: set[int] = set()

    def report(exc: Exception, key: int, /, **ids: object) -> None:
        failing.add(key)
        if key not in previous:
            _report_task_failure(exc, "stalled", **ids)

    for job_id in await queue.stalled_maintenance_jobs(app, seconds_since_heartbeat):
        try:
            await queue.fail_stalled(app, job_id)
        except Exception as exc:
            log.exception("stalled maintenance job not ended; left for the next pass")
            report(exc, job_id, job_id=job_id)
        else:
            log.warning("stalled maintenance job ended: its worker is gone")
            handled += 1
    for job in await queue.stalled_jobs(app, seconds_since_heartbeat):
        try:
            await _handle_stalled_job(app, sessions, policy, job)
        except Exception as exc:
            log.exception(
                "stalled job not handled; left for the next pass",
                extra={"document_id": str(job.document_id), "stage": job.stage},
            )
            report(exc, job.job_id, document_id=job.document_id, stage=job.stage)
        else:
            handled += 1
    for export_job in await queue.stalled_export_jobs(app, seconds_since_heartbeat):
        try:
            await _handle_stalled_export(app, sessions, policy, export_job)
        except Exception as exc:
            log.exception("stalled export job not handled; left for the next pass")
            report(exc, export_job.job_id, job_id=export_job.job_id)
        else:
            handled += 1
    # Only a pass that ran to the end replaces the streaks: one that raised out of itself (a
    # listing failed; `worker.reported_task` reports that) keeps those it began with.
    _STALLED_FAILING[app] = frozenset(failing)
    return handled


async def _handle_stalled_export(
    app: procrastinate.App,
    sessions: async_sessionmaker[AsyncSession],
    policy: queue.RetryPolicy | None,
    job: queue.StalledExport,
) -> None:
    """A stalled export job (6.6, `intake_api.exports`) is retried under the deliver stage's
    policy, which uses up an attempt; out of attempts it is ended. Running it again is safe: it
    hands off once and sends only an undelivered row. Before it is ended, its export is closed
    as the job's own last attempt would (follow-up 962, migration 0038): a `queued` one
    `failed`, a handed-off webhook delivery not yet delivered `dead`. Another push of the
    document sends a dead one again.

    Reported once (follow-up 961). The definer takes the export's one report in the transaction
    that closes it (`exports.reported_dead_at`, migration 0040), and the report goes out right
    after that commit, before the job is ended: a job that then can't be ended is tried again on
    the next pass, which finds the claim and reports nothing (`reported`), and so does the
    worker thought lost, should it fail later. Only a crash between the commit and the report
    loses it. Nothing is reported for an export that finished (`unchanged`), nor for a job that
    is no longer `doing` (`no_job`): its worker came back and finished or requeued it after the
    listing, so the job is left alone too."""
    if policy is None:
        policy = queue.retry_policy("deliver")
    ctx: dict[str, object] = {"job_id": job.job_id}
    attempt = job.attempts + 1
    if attempt < policy.max_attempts:
        at = datetime.now(UTC) + timedelta(seconds=policy.wait_s(attempt))
        status = await queue.retry_stalled(app, job.job_id, at)
        log.warning(
            "stalled export job %s", "ended" if status == "failed" else "retried", extra=ctx
        )
        return
    outcome = "no_args"
    if job.tenant_id is not None and job.export_id is not None:
        # First, while the job is still `doing` (the definer checks it): if this fails the
        # job stays stalled and the next pass tries again.
        async with tenant_session(sessions, job.tenant_id) as session, session.begin():
            outcome = str(
                await session.scalar(
                    text("SELECT intake_end_stalled_export(:id)"), {"id": job.export_id}
                )
            )
        ctx["export_id"] = str(job.export_id)
        if outcome == "no_job":
            log.warning("stalled export job is no longer running; left as it is", extra=ctx)
            return
        if outcome not in ("unchanged", "reported"):
            _report_dead_export(job)
    await queue.fail_stalled(app, job.job_id)
    log.error("stalled export job out of attempts; ended (export %s)", outcome, extra=ctx)
    if outcome == "no_args":  # no export to hold the claim: reported once the job is ended
        _report_dead_export(job)


def _report_dead_export(job: queue.StalledExport) -> None:
    try:
        with logs.bound(job_id=job.job_id):
            observability.capture_dead(
                WorkerLost("worker lost on the last attempt"), tags={"task": "export"}
            )
    except Exception as error:
        log.warning("dead-export report failed (%s)", type(error).__name__)


async def _handle_stalled_job(
    app: procrastinate.App,
    sessions: async_sessionmaker[AsyncSession],
    policy: queue.RetryPolicy | None,
    job: queue.StalledJob,
) -> None:
    ctx = {"document_id": str(job.document_id), "stage": job.stage}
    if policy is None:
        policy = queue.retry_policy(job.stage)
    async with tenant_session(sessions, job.tenant_id) as session, session.begin():
        superseded = await session.scalar(
            select(_waiting_job(job.stage, job.document_id, job.generation))
        )
    if superseded:
        # The same stage job is waiting again: the worker died after a deferral (or a manual
        # retry) committed. A retry would collide with its queueing lock, and this job, left
        # `doing`, would hold the document's lock so the waiting one could never start. It is
        # only ended; the waiting job does the work, so the document's state is left as it is.
        # (Procrastinate's retry does the same if the waiting job appears after this check.)
        await queue.fail_stalled(app, job.job_id)
        log.warning("stalled job ended: its stage job is already waiting again", extra=ctx)
        return
    # The stage's attempts, as the runner counts them: this job's stalled run is still `running`
    # and counts. Procrastinate's count for this job alone is never more, unless runs were lost.
    async with tenant_session(sessions, job.tenant_id) as session, session.begin():
        runs = await attempts_used(session, job.document_id, job.generation, job.stage)
    attempt = max(job.attempts + 1, runs)
    if attempt < policy.max_attempts:
        at = datetime.now(UTC) + timedelta(seconds=policy.wait_s(attempt))
        status = await queue.retry_stalled(app, job.job_id, at)
        if status == "failed":
            # Its stage job started waiting again after the check above (the queueing lock is
            # taken), so Procrastinate ended this one instead; the waiting job does the work.
            log.warning(
                "stalled job not retried: its stage job is already waiting again; ended as %s",
                status,
                extra=ctx,
            )
        else:
            # Retried. `todo` as a rule; with a short jittered wait a worker can take the job
            # before its status is read, so `doing` or `succeeded` also mean retried (review L1).
            log.warning("stalled job retried", extra=ctx)
        return
    await queue.fail_stalled(app, job.job_id)
    expects = TRANSITIONS[job.stage][0]
    async with tenant_session(sessions, job.tenant_id) as session, session.begin():
        # The attempt that died never closed its stage run. Closed first: stage runs, then
        # documents, the same lock order as a stage's finish.
        last_run = await _lock_last_run(session, job.document_id, job.generation, job.stage)
        closed = (
            await session.execute(
                update(stage_runs)
                .where(
                    stage_runs.c.document_id == job.document_id,
                    stage_runs.c.generation == job.generation,
                    stage_runs.c.stage == job.stage,
                    stage_runs.c.outcome == "running",
                )
                .values(outcome="dead", error_class="WorkerLost", finished_at=func.now())
                .returning(stage_runs.c.id)
            )
        ).all()
        dead = await _mark_dead(session, job.document_id, expects, job.generation, None)
        if dead and not closed and last_run is not None:
            # The job died before its attempt recorded a run (follow-up 140): its last
            # recorded attempt carries the mark, as the sweeper's does.
            await _close_run_dead(session, last_run)
    if dead:
        log.error("stalled job out of attempts; stage dead", extra=ctx)
        _report_dead(WorkerLost("worker lost on the last attempt"), job.document_id, job.stage)
    else:
        log.warning("stalled job out of attempts; document already moved on", extra=ctx)


async def cleanup(app: procrastinate.App) -> None:
    await queue.delete_finished_jobs(
        app, succeeded_after_h=SUCCEEDED_RETENTION_H, failed_after_h=FAILED_RETENTION_H
    )


# -- ended rate-limit windows (follow-up 540) ---------------------------------------------------

# A counter whose window ended holds a count no limit reads again: the next hit for it starts a
# new window either way (`ratelimit._HIT`). Without this, a row stays for every caller, client
# key (`cb:`) and read counter that was ever counted. No window is longer than
# `ratelimit.MAX_WINDOW_S` (every window setting's upper bound), so a row whose window started
# more than that plus `RATE_LIMIT_MARGIN_S` ago has ended whatever the settings are; a live
# window is never deleted. First values, not measured.
RATE_LIMIT_MARGIN_S: Final = 600
RATE_LIMIT_BATCH: Final = 500
RATE_LIMIT_PASS_LIMIT: Final = 10_000
RATE_LIMIT_CRON: Final = "41 * * * *"

# One batch, under the tenant policy (RLS). The outer condition is checked again on a row a
# concurrent hit moved to a newer window meanwhile, which is then kept.
_DELETE_ENDED_WINDOWS = text("""
    DELETE FROM rate_limits
    WHERE (tenant_id, scope) IN (
        SELECT tenant_id, scope FROM rate_limits
        WHERE window_start < now() - make_interval(secs => :keep_s)
        LIMIT :batch)
      AND window_start < now() - make_interval(secs => :keep_s)
""")


async def prune_rate_limits(
    sessions: async_sessionmaker[AsyncSession],
    *,
    batch: int = RATE_LIMIT_BATCH,
    limit: int = RATE_LIMIT_PASS_LIMIT,
) -> int:
    """Delete every tenant's rate-limit counters whose window ended (`RATE_LIMIT_MARGIN_S`),
    tenant by tenant as `maintenance` under RLS (migration 0031), in transactions of at most
    `batch` rows and at most `limit` rows a pass; the rest go on the next pass. A tenant whose
    batch fails is logged and left for the next pass. Returns the number deleted."""
    keep_s = MAX_WINDOW_S + RATE_LIMIT_MARGIN_S
    async with sessions() as session:
        tenant_ids = list((await session.execute(_TENANT_IDS)).scalars())
    deleted = 0
    for tenant_id in tenant_ids:
        while deleted < limit:
            size = min(batch, limit - deleted)
            try:
                async with tenant_session(sessions, tenant_id) as session, session.begin():
                    result = await session.execute(
                        _DELETE_ENDED_WINDOWS, {"keep_s": keep_s, "batch": size}
                    )
            except DBAPIError as exc:
                log.warning(
                    "rate limits not pruned for a tenant: %s",
                    type(exc.orig).__name__,
                    extra={"tenant_id": str(tenant_id)},
                )
                break
            count = max(getattr(result, "rowcount", 0) or 0, 0)
            deleted += count
            if count < size:
                break
        if deleted >= limit:
            log.info("rate limits: pass limit reached, the rest on the next pass")
            break
    return deleted


# -- backlog ages (follow-ups 197 and 173) ------------------------------------------------------

# First values, not measured. A running IMAP poller claims a due mailbox within a tick (30 s),
# so one due for longer than `imap.OVERDUE_S` (900 s, what `GET /integrations/imap` calls
# `overdue`) has no poller. A pending Sheets row waits for the exporter's next tick (30 s) and,
# after a failure, its backoff; the stage queue's threshold is used for it.
IMAP_DUE_ALERT: Final = timedelta(seconds=900)
SHEETS_PENDING_ALERT: Final = containment.QUEUE_AGE_ALERT
# A pending Drive file waits as a Sheets row does: the same exporter process sends both.
DRIVE_PENDING_ALERT: Final = containment.QUEUE_AGE_ALERT

Backlog = Literal["imap_mailboxes", "sheet_exports", "drive_files"]


@dataclass(frozen=True)
class BacklogAge:
    backlog: Backlog
    count: int
    oldest: timedelta


_BACKLOG_AGES: Final = {
    "imap_mailboxes": text("SELECT due AS waiting, oldest FROM intake_imap_due_age()"),
    "sheet_exports": text("SELECT pending AS waiting, oldest FROM intake_sheets_pending_age()"),
    "drive_files": text("SELECT pending AS waiting, oldest FROM intake_drive_files_pending_age()"),
}
# What the alert calls the oldest of each, and the first thing to check.
_BACKLOG_ALERTS: Final[dict[Backlog, tuple[str, str]]] = {
    "imap_mailboxes": ("due IMAP mailbox", "is the IMAP poller running?"),
    "sheet_exports": (
        "pending Sheets export",
        "is the Sheets exporter running, or is a target failed?",
    ),
    "drive_files": (
        "pending Drive file",
        "is the Sheets exporter running (it sends Drive files too), or is an output failed or"
        " its connection waiting for a reconnect?",
    ),
}


async def backlog_ages(sessions: async_sessionmaker[AsyncSession]) -> list[BacklogAge]:
    """Each backlog with something waiting: how many, and how long the oldest has waited (an
    IMAP mailbox from when it fell due, a Sheets row or Drive file from when deliver wrote it,
    so one re-armed later counts its whole age). Runs as `maintenance`, through the definer
    functions only."""
    ages = []
    async with sessions() as session, session.begin():
        for backlog, query in _BACKLOG_AGES.items():
            row = (await session.execute(query)).one()
            if row.waiting and row.oldest is not None:
                ages.append(BacklogAge(cast(Backlog, backlog), int(row.waiting), row.oldest))
    return ages


async def queue_age(
    sessions: async_sessionmaker[AsyncSession],
    *,
    stage_threshold: timedelta = containment.QUEUE_AGE_ALERT,
    imap_threshold: timedelta = IMAP_DUE_ALERT,
    sheets_threshold: timedelta = SHEETS_PENDING_ALERT,
    drive_threshold: timedelta = DRIVE_PENDING_ALERT,
) -> list[BacklogAge]:
    """The maintenance worker's queue-age check: the stage queues' alert, then a warning for
    each backlog past its threshold; returns those backlogs. A backlog read that fails is
    logged and never stops the stage alert (it ran first)."""
    await containment.alert_queue_age(sessions, stage_threshold)
    thresholds: dict[Backlog, timedelta] = {
        "imap_mailboxes": imap_threshold,
        "sheet_exports": sheets_threshold,
        "drive_files": drive_threshold,
    }
    try:
        ages = await backlog_ages(sessions)
    except Exception as exc:
        log.warning("backlog age not checked (%s)", type(exc).__name__)
        return []
    late = [a for a in ages if a.oldest > thresholds[a.backlog]]
    for age in late:
        what, check = _BACKLOG_ALERTS[age.backlog]
        log.warning(
            "queue age alert: oldest %s has waited %s (%d waiting): %s",
            what,
            age.oldest,
            age.count,
            check,
            extra={"backlog": age.backlog},
        )
    return late


# -- orphan objects (follow-up 18) -------------------------------------------------------------

# First values, not measured. The artefacts grace outlasts a parse that stores its artefacts
# and then retries before its finishing transaction (attempts with backoff); uploads insert
# their row right after the put, so an hour is generous.
ORPHAN_GRACE_S: Final = {UPLOADS: 3600.0, ARTEFACTS: 24 * 3600.0}
ORPHAN_SCAN_LIMIT: Final = 1000
ORPHAN_DELETE_LIMIT: Final = 100
# How long a swept object's record refuses a row naming it (migration 0026's SWEPT_WINDOW; the
# two must match: `test_orphan_sweep` checks). Records twice that old are pruned.
SWEPT_WINDOW_S: Final = 300
# The maintenance worker's schedule for one pass over each bucket (a first value).
ORPHAN_SWEEP_CRON: Final = "*/10 * * * *"
# The start of the guard's error text (migration 0026's `intake_guard_swept_object`).
SWEPT_GUARD_MESSAGE: Final = "the orphan sweep removed this object"

_KEY = re.compile(r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/[0-9a-f]{64}$")
_OWNERS = {UPLOADS: documents, ARTEFACTS: artefacts}


class ObjectInventory(Protocol):
    """What the orphan sweep needs from the object store: a listing in key order, a fresh look
    at one object, and a delete (of a missing key: no error, as S3 does)."""

    async def list_objects(
        self, bucket: str, *, start_after: str | None, limit: int
    ) -> Sequence[StoredObject]: ...

    async def last_modified(self, bucket: str, key: str) -> datetime | None: ...

    async def delete(self, bucket: str, key: str) -> None: ...


@dataclass
class OrphanReport:
    bucket: str
    scanned: int = 0
    # Old enough and held by no row when listed.
    orphans: int = 0
    deleted: int = 0
    # Younger than the grace period when listed or looked at again.
    recent: int = 0
    # A row appeared, or the object was written again, between the listing and the delete.
    spared: int = 0
    # Not `{tenant}/{sha256}`: never the sweep's to judge, left alone.
    unrecognised: int = 0
    # Old enough, but its tenant is not in this database: another database's object, left alone.
    foreign: int = 0
    failed: int = 0
    # Why a delete pass deleted nothing without listing (no permit, off, another database).
    refused: str | None = None
    # Pass as `start_after` next run; None once the listing reached the end (start over).
    next_start_after: str | None = None
    orphan_keys: list[str] = field(default_factory=list, repr=False)


@dataclass(frozen=True)
class SweepPermit:
    """Whether this process may delete from the shared object store (review of the e2e slice,
    H1): `enabled` (`INTAKE_ORPHAN_SWEEP=on`) and the one database a delete pass may run on
    (`INTAKE_ORPHAN_SWEEP_DATABASE`), compared with `current_database()` on every pass."""

    enabled: bool
    database: str

    @classmethod
    def from_settings(cls, settings: Settings) -> "SweepPermit":
        return cls(settings.orphan_sweep == "on", settings.orphan_sweep_database)


async def sweep_refusal(
    sessions: async_sessionmaker[AsyncSession], permit: SweepPermit | None
) -> str | None:
    """Why a delete pass must not run here, or None if it may."""
    if permit is None:
        return "no sweep permit"
    if not permit.enabled:
        return "INTAKE_ORPHAN_SWEEP is off"
    async with sessions() as session:
        current = await session.scalar(text("SELECT current_database()"))
    if current != permit.database:
        return (
            f"connected to database {current!r}, not INTAKE_ORPHAN_SWEEP_DATABASE"
            f" {permit.database!r}: the store's keys are judged by one database's rows only"
        )
    return None


async def _existing_tenants(
    sessions: async_sessionmaker[AsyncSession], tenant_ids: Sequence[UUID]
) -> set[UUID]:
    """Which of `tenant_ids` this database has: one query per listed page (M1)."""
    if not tenant_ids:
        return set()
    async with sessions() as session:
        rows = await session.execute(select(tenants.c.id).where(tenants.c.id.in_(tenant_ids)))
        return set(rows.scalars())


async def _held(
    sessions: async_sessionmaker[AsyncSession], bucket: str, tenant_id: UUID, keys: list[str]
) -> set[str]:
    owner = _OWNERS[bucket]
    async with tenant_session(sessions, tenant_id) as session:
        rows = await session.execute(
            select(owner.c.object_key).where(owner.c.object_key.in_(keys)).distinct()
        )
        return set(rows.scalars())


async def sweep_orphans(
    sessions: async_sessionmaker[AsyncSession],
    inventory: ObjectInventory,
    bucket: str,
    *,
    mode: Literal["report", "delete"] = "report",
    start_after: str | None = None,
    grace_s: float | None = None,
    scan_limit: int = ORPHAN_SCAN_LIMIT,
    delete_limit: int = ORPHAN_DELETE_LIMIT,
    now: datetime | None = None,
    permit: SweepPermit | None = None,
) -> OrphanReport:
    """One bounded pass over `bucket`: at most `scan_limit` objects listed after `start_after`
    and at most `delete_limit` deleted. Runs as `maintenance`, tenant by tenant (RLS): the
    tenant comes from the key's prefix, and a key's row is looked up under that tenant only.

    Idempotent: a second pass finds nothing more to delete. A live object is never deleted on
    purpose: each candidate is checked again right before its delete (the object's age, then
    the claim: its row, under the lock the insert trigger takes, and its `swept_objects`
    record). An upload of the same bytes (same key) whose put lands after the age check and
    whose row would commit after the claim is refused by the trigger for `SWEPT_WINDOW_S`
    (SQLSTATE 40001: the API answers 503 and the client retries, storing the object again), so
    no row points at an object this deleted. What is left: a writer whose put lands in the
    window and whose insert comes more than `SWEPT_WINDOW_S` after the claim (a writer stalled
    for minutes between its put and its insert). Logs counts, never keys or contents.

    Delete mode needs a `permit` that `sweep_refusal` accepts (this database is the one named
    to sweep); without one the pass lists nothing, deletes nothing and logs a warning. Keys of
    tenants this database doesn't have are counted as `foreign` and left alone."""
    if bucket not in _OWNERS:
        raise ValueError(f"no orphan sweep for bucket {bucket!r}")
    grace = timedelta(seconds=ORPHAN_GRACE_S[bucket] if grace_s is None else grace_s)
    cutoff = (now or datetime.now(UTC)) - grace
    report = OrphanReport(bucket)
    if mode == "delete":
        report.refused = await sweep_refusal(sessions, permit)
        if report.refused is not None:
            log.warning("orphan sweep %s: refused, nothing deleted: %s", bucket, report.refused)
            return report
    listed = await inventory.list_objects(bucket, start_after=start_after, limit=scan_limit)
    report.scanned = len(listed)
    report.next_start_after = listed[-1].key if len(listed) >= scan_limit else None

    old: dict[UUID, list[str]] = defaultdict(list)
    for obj in listed:
        match = _KEY.fullmatch(obj.key)
        if match is None:
            report.unrecognised += 1
        elif obj.last_modified > cutoff:
            report.recent += 1
        else:
            old[UUID(match.group(1))].append(obj.key)

    known = await _existing_tenants(sessions, list(old))
    for tenant_id, keys in old.items():
        if tenant_id not in known:
            report.foreign += len(keys)
            continue
        try:
            held = await _held(sessions, bucket, tenant_id, keys)
        except DBAPIError as exc:
            report.failed += len(keys)
            log.warning("orphan sweep: rows not read in %s: %s", bucket, type(exc.orig).__name__)
            continue
        for key in keys:
            if key in held:
                continue
            report.orphans += 1
            report.orphan_keys.append(key)
            if mode != "delete" or report.deleted >= delete_limit:
                continue
            try:
                await _delete_if_still_orphan(
                    sessions, inventory, bucket, tenant_id, key, cutoff, report
                )
            except BlobStoreError as exc:
                report.failed += 1
                log.warning("orphan sweep: delete failed in %s: %s", bucket, type(exc).__name__)
            except DBAPIError as exc:
                # One key's claim failing (its tenant removed since the listing, say) never
                # ends the pass (M1).
                report.failed += 1
                log.warning("orphan sweep: claim failed in %s: %s", bucket, type(exc.orig).__name__)

    if report.orphans or report.unrecognised or report.failed or report.foreign:
        log.warning(
            "orphan sweep %s (%s): scanned %d, orphans %d, deleted %d, spared %d,"
            " unrecognised %d, foreign %d, failed %d",
            bucket,
            mode,
            report.scanned,
            report.orphans,
            report.deleted,
            report.spared,
            report.unrecognised,
            report.foreign,
            report.failed,
        )
    return report


async def _delete_if_still_orphan(
    sessions: async_sessionmaker[AsyncSession],
    inventory: ObjectInventory,
    bucket: str,
    tenant_id: UUID,
    key: str,
    cutoff: datetime,
    report: OrphanReport,
) -> None:
    # The object first, then its row: a put that refreshed it after the listing is seen here,
    # and a row its upload committed after that put is seen next.
    modified = await inventory.last_modified(bucket, key)
    if modified is None:
        return  # already gone (another pass, or deleted by hand)
    if modified > cutoff:
        report.spared += 1
        return
    if not await _claim_for_delete(sessions, bucket, tenant_id, key):
        report.spared += 1
        return
    await inventory.delete(bucket, key)
    report.deleted += 1


# The advisory lock migration 0026's `intake_guard_swept_object` takes before each insert: the
# same text, `<bucket>:<object key>`, hashed the same way.
_LOCK_OBJECT = text("SELECT pg_advisory_xact_lock(hashtextextended(:lock, 0))")


# The tombstone queries, built on `schema.swept_objects` (which mirrors migration 0026's table,
# `tests/test_schema_swept.py`; follow-up 305). Every one runs in a tenant session, so RLS keeps
# each to the tenant's own records.
def _record_swept(tenant_id: UUID, bucket: str, key: str) -> Insert:
    """Record `key` as swept now (a second sweep of the same key restarts its window)."""
    stmt = insert(swept_objects).values(tenant_id=tenant_id, bucket=bucket, blob_key=key)
    return stmt.on_conflict_do_update(
        index_elements=[
            swept_objects.c.tenant_id,
            swept_objects.c.bucket,
            swept_objects.c.blob_key,
        ],
        set_={"swept_at": func.now()},
    )


def _prune_swept(keep_s: int) -> Delete:
    """Delete the records older than `keep_s` seconds."""
    return delete(swept_objects).where(
        swept_objects.c.swept_at < func.now() - timedelta(seconds=keep_s)
    )


def _swept_wait(bucket: str, key: str) -> Select[Decimal | None]:
    """Whole seconds left of the latest record's window for `key` (None without a record)."""
    left = func.max(swept_objects.c.swept_at) + timedelta(seconds=SWEPT_WINDOW_S) - func.now()
    return select(func.ceil(extract("epoch", left))).where(
        swept_objects.c.bucket == bucket, swept_objects.c.blob_key == key
    )


_TENANT_IDS = select(tenants.c.id)


def is_swept_refusal(exc: BaseException) -> bool:
    """Whether a database error (SQLAlchemy's, or psycopg's own) is migration 0026's guard
    refusing a row whose object the sweep just removed: SQLSTATE 40001 with the guard's text.
    Nothing else in the writers' transactions raises 40001 (they run at READ COMMITTED), but
    the text is checked too, so a real serialization failure keeps its own handling."""
    orig = getattr(exc, "orig", None) or exc
    if getattr(orig, "sqlstate", None) != "40001":
        return False
    primary = getattr(getattr(orig, "diag", None), "message_primary", None)
    return isinstance(primary, str) and primary.startswith(SWEPT_GUARD_MESSAGE)


async def swept_wait_s(
    sessions: async_sessionmaker[AsyncSession], tenant_id: UUID, bucket: str, key: str
) -> int:
    """Seconds until the guard stops refusing a row naming `key` (the rest of its
    `SWEPT_WINDOW_S`), read as the writer through the tenant policy; the whole window when it
    can't be read. At least 1."""
    try:
        async with tenant_session(sessions, tenant_id) as session:
            left = await session.scalar(_swept_wait(bucket, key))
    except DBAPIError:
        return SWEPT_WINDOW_S
    if left is None:
        return SWEPT_WINDOW_S
    return min(max(int(left), 1), SWEPT_WINDOW_S)


_PRUNE_SWEPT_ALL = text("SELECT intake_prune_swept_objects(:keep_s)")


async def prune_swept_objects(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Delete every tenant's `swept_objects` records older than twice the window. A claim
    prunes only its own tenant's (RLS), so a tenant the sweep never visits again would keep its
    records for good (review of wave 11). One statement across tenants, through
    `intake_prune_swept_objects` (migration 0033, follow-up 319), instead of one transaction per
    tenant: the function refuses to keep less than the guard's window. Returns the number
    deleted."""
    async with sessions() as session, session.begin():
        pruned = await session.scalar(_PRUNE_SWEPT_ALL, {"keep_s": 2 * SWEPT_WINDOW_S})
    return int(pruned or 0)


_EXPIRE_DRIVE_REVOKES = text("SELECT tenant_id, connection_id FROM intake_expire_drive_revokes()")


async def expire_drive_revokes(
    sessions: async_sessionmaker[AsyncSession],
) -> list[tuple[UUID, UUID]]:
    """End every tenant's queued Drive revokes past their deadline (follow-up 174), as the API
    does for one tenant when its Drive routes are used (`drive._expire_revokes`): the token is
    deleted without a revoke at Google and the connection recorded `expired`, class
    `RevokeDeadline`; a revoke a poller holds is left to it. Through
    `intake_expire_drive_revokes` (migration 0034), since only `api` may touch `drive_tokens`;
    it returns IDs only. The deadline is the one the disconnect stored on the row
    (`revoke_deadline_at`, from the API's `INTAKE_DRIVE_REVOKE_DEADLINE_S`), so this service
    reads no Drive setting. After the commit, one warning line per ended revoke and one Sentry
    event for the pass, carrying the count (`expired_count`), not one per connection. Returns
    the (tenant, connection) pairs ended."""
    async with sessions() as session, session.begin():
        rows = (await session.execute(_EXPIRE_DRIVE_REVOKES)).all()
    ended = [(UUID(str(r.tenant_id)), UUID(str(r.connection_id))) for r in rows]
    for _, connection_id in ended:
        log.warning(
            "google drive revoke: deadline passed with no poller (connection %s); token"
            " deleted unrevoked, the access must be removed by hand",
            connection_id,
        )
    if ended:
        observability.capture_dead(
            DriveRevokesExpired(DRIVE_REVOKE_DEADLINE_CLASS),
            tags={"task": "drive_revokes", "expired_count": str(len(ended))},
        )
    return ended


# Every 5 minutes: a revoke past its deadline is ended at most that late. A first value.
DRIVE_REVOKE_EXPIRY_CRON: Final = "*/5 * * * *"


# -- finished Sheets revokes (follow-up 168) ----------------------------------------------------

# A finished revoke (`revoked`, `failed`, `superseded`, `skipped_shared`) holds no token; it is
# kept a while as the record of what happened at Google, then pruned. First values, not
# measured: 30 days, hourly at :53. The floor is migration 0034's, enforced in the function.
SHEETS_REVOKE_KEEP_S: Final = 30 * 86_400
SHEETS_REVOKE_KEEP_FLOOR_S: Final = 86_400
SHEETS_REVOKE_PRUNE_CRON: Final = "53 * * * *"
# Rows one call deletes at most, oldest first; the rest on the next pass. The function's own
# upper bound (migration 0034's MAX_ROWS) is the same number.
SHEETS_REVOKE_PRUNE_MAX_ROWS: Final = 10_000

_PRUNE_SHEETS_REVOKES = text("SELECT intake_prune_sheets_revokes(:keep_s, :max_rows)")


async def prune_sheets_revokes(
    sessions: async_sessionmaker[AsyncSession],
    keep_s: int = SHEETS_REVOKE_KEEP_S,
    max_rows: int = SHEETS_REVOKE_PRUNE_MAX_ROWS,
) -> int:
    """Delete every tenant's finished Sheets revokes that finished more than `keep_s` ago,
    through `intake_prune_sheets_revokes` (migration 0034), since no service role may delete
    them: one statement across tenants, at most `max_rows` rows a call, oldest first. A pending
    revoke (it holds a token) and each tenant's newest revoke (the Sheets status shows it) are
    kept; the function refuses a window under `SHEETS_REVOKE_KEEP_FLOOR_S` and a `max_rows`
    outside 1 to `SHEETS_REVOKE_PRUNE_MAX_ROWS`. Returns the number deleted."""
    async with sessions() as session, session.begin():
        pruned = await session.scalar(
            _PRUNE_SHEETS_REVOKES, {"keep_s": keep_s, "max_rows": max_rows}
        )
    if pruned:
        log.info("sheets revokes: %d finished revoke(s) pruned", pruned)
    return int(pruned or 0)


async def _claim_for_delete(
    sessions: async_sessionmaker[AsyncSession], bucket: str, tenant_id: UUID, key: str
) -> bool:
    """Whether `key` may be deleted now: no row holds it, checked under the object's advisory
    lock, and it is recorded in `swept_objects` in the same transaction, so an insert naming it
    waits for this and is then refused (migration 0026). False if a row holds it."""
    owner = _OWNERS[bucket]
    async with tenant_session(sessions, tenant_id) as session, session.begin():
        await session.execute(_LOCK_OBJECT, {"lock": f"{bucket}:{key}"})
        held = await session.execute(
            select(owner.c.object_key).where(owner.c.object_key == key).limit(1)
        )
        if held.first() is not None:
            return False
        await session.execute(_record_swept(tenant_id, bucket, key))
        await session.execute(_prune_swept(2 * SWEPT_WINDOW_S))
    return True


@dataclass
class OrphanCursors:
    """Where the next scheduled pass of each bucket starts (`OrphanReport.next_start_after`),
    kept in the maintenance worker's memory: a restart starts each bucket over."""

    start_after: dict[str, str | None] = field(default_factory=lambda: dict.fromkeys(_OWNERS, None))


async def sweep_orphan_buckets(
    sessions: async_sessionmaker[AsyncSession],
    inventory: ObjectInventory,
    cursors: OrphanCursors,
    permit: SweepPermit | None = None,
) -> list[OrphanReport]:
    """The scheduled pass: one bounded `sweep_orphans` per bucket in delete mode, each resuming
    from its cursor, under `permit` (without one, or refused, nothing is deleted). A bucket
    whose listing fails is logged and left for the next pass; the other is still swept."""
    reports = []
    for bucket in _OWNERS:
        try:
            report = await sweep_orphans(
                sessions,
                inventory,
                bucket,
                mode="delete",
                start_after=cursors.start_after.get(bucket),
                permit=permit,
            )
        except BlobStoreError as exc:
            log.warning("orphan sweep: %s not listed: %s", bucket, type(exc).__name__)
            continue
        cursors.start_after[bucket] = report.next_start_after
        reports.append(report)
    try:
        await prune_swept_objects(sessions)
    except DBAPIError as exc:
        log.warning("orphan sweep: swept_objects not pruned: %s", type(exc.orig).__name__)
    return reports
