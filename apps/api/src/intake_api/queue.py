"""The job queue behind a thin interface (ADR 0011). Only this module imports Procrastinate, so a
hand-rolled queue could replace it.

- `enqueue` creates a stage job inside the caller's SQLAlchemy transaction, through the
  `intake_enqueue_stage` database function (migration 0002): the job exists exactly when the
  state change that needs it commits. No sweeper is needed for the normal handoff. A document
  held at `parsed` (`documents.hold_at_parsed`: a public sample imported without
  `intake-import --extract`, migration 0028, follow-up 64) gets no extract job: `enqueue`
  returns None for it, so no stage handoff or sweep turns a dataset import into model
  calls. The database refuses one too (`intake_enqueue_stage`, migration 0029, follow-up 432),
  so a definer such as the importer's retry can't go round the hold; and a held document's
  deferred extract is settled at `parsed` instead of re-queued (`stages.StageRunner._defer`,
  follow-up 431).
- `RetryPolicy` is the one retry layer (ADR 0015): exponential backoff with full jitter;
  `retry_policy(stage)` gives each stage its own attempts and schedule.
- `Deferred` is not a failure: stage work that can't run yet raises it, and the stage runner
  schedules the same job for later without using an attempt.
- Delivery is at least once. A job whose worker stops heartbeating for `STALLED_AFTER_S` is run
  again, even if the first run is only slow; the stage-run fence in `intake_api.stages` keeps a
  stale run from writing, and the second run costs its work (and, for extract, its model calls).
"""

import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID

import procrastinate
from procrastinate.jobs import Job
from procrastinate.retry import BaseRetryStrategy, RetryDecision
from sqlalchemy import exc as sa_exc
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from intake_api.blobstore import BlobAccessDeniedError, BlobCorruptError, BlobNotFoundError

log = logging.getLogger(__name__)

STAGES: Final = ("parse", "extract", "validate", "deliver")
MAINTENANCE_QUEUE: Final = "maintenance"
MAINTENANCE_TASK_PREFIX: Final = "intake.maintenance."
# A worker that sends no heartbeat (every 10 s, Procrastinate's default) for this long counts as
# gone: its jobs are run again. Used both for Procrastinate's own worker pruning and for our
# stalled-job check, so the two agree. A first value: long enough that a busy event loop or a
# short database blip doesn't cause a double run, short enough to recover a crash in minutes.
STALLED_AFTER_S: Final = 120.0
_ENQUEUE = text(
    "SELECT intake_enqueue_stage(:stage, :document_id, :generation, CAST(:at AS timestamptz))"
)
# Under the caller's tenant (RLS); no row (another tenant's document) leaves the refusal to
# `intake_enqueue_stage`.
_HELD = text("SELECT hold_at_parsed FROM documents WHERE id = :document_id")
# A push of a delivered document's output to one destination (6.6; ADR 0026, migration 0035):
# not a stage. Its jobs run in the deliver worker, on their own queue.
EXPORT_QUEUE: Final = "export"
EXPORT_TASK: Final = "intake.export"
_ENQUEUE_EXPORT = text("SELECT intake_enqueue_export(:export_id)")


async def enqueue(
    session: AsyncSession,
    stage: str,
    document_id: UUID,
    generation: int,
    *,
    at: datetime | None = None,
) -> int | None:
    """Create the job for `stage` of this document generation, in the session's transaction and
    under its tenant; `at` schedules it for later (at most two days ahead, migration 0005).
    Returns the job ID, or None when that job is already waiting (the database's queueing lock
    on stage, document and generation is the idempotency key) or, for extract, when the
    document is held at `parsed` (follow-up 64)."""
    if stage not in STAGES:
        raise ValueError(f"unknown stage {stage!r}")
    if at is not None and at.tzinfo is None:
        raise ValueError("a schedule time must be timezone-aware")
    if stage == "extract" and await held_at_parsed(session, document_id):
        log.info(
            "extract not enqueued: document held at parsed",
            extra={"document_id": str(document_id), "stage": stage, "generation": generation},
        )
        return None
    result = await session.execute(
        _ENQUEUE,
        {"stage": stage, "document_id": document_id, "generation": generation, "at": at},
    )
    job_id: int | None = result.scalar_one()
    log.info(
        "stage enqueued" if job_id else "stage already queued",
        extra={"document_id": str(document_id), "stage": stage, "generation": generation},
    )
    return job_id


async def enqueue_export(session: AsyncSession, export_id: UUID) -> int | None:
    """Create the job of one queued export (`intake_api.exports`), in the session's transaction
    and under its tenant, through `intake_enqueue_export` (migration 0035). Returns the job ID,
    or None when that export's job is already waiting (its queueing lock)."""
    job_id: int | None = (
        await session.execute(_ENQUEUE_EXPORT, {"export_id": export_id})
    ).scalar_one()
    log.info(
        "export enqueued" if job_id else "export already queued",
        extra={"export_id": str(export_id)},
    )
    return job_id


async def held_at_parsed(session: AsyncSession, document_id: UUID) -> bool:
    """Whether the document is held at `parsed` (follow-up 64): no extract job is queued for it.
    False for a document not visible under the session's tenant."""
    return bool(await session.scalar(_HELD, {"document_id": document_id}))


class Deferred(Exception):
    """Raised by stage work that can't run yet but will be able to later (a spend cap, a provider
    quota). The stage runner closes the stage run as `deferred`, sets the document `waiting` and
    schedules the same job at `until`. Not an attempt: deferrals never use up a stage's attempts
    (ADR 0015, amendment 2026-12-24); only waiting longer than `MAX_DEFERRED_WAIT` makes the
    stage dead. `reason` is a class name such as "SpendCapReached", stored as the run's error
    class; never a provider message.

    A deferral to a UTC midnight (a spend cap) gives `midnight_jitter`: the API shows its time
    (`documents.resumes_after`, from the run's `finished_at`), so its `until` is only the
    caller's estimate, and the stage runner sets the time on the database's clock when it
    records the deferral (`until_on`): the schedule and the shown time agree (follow-up 59)."""

    def __init__(
        self, until: datetime, reason: str, *, midnight_jitter: timedelta | None = None
    ) -> None:
        if until.tzinfo is None:
            raise ValueError("Deferred needs a timezone-aware time")
        if midnight_jitter is not None and not timedelta(0) <= midnight_jitter < timedelta(days=1):
            raise ValueError("a midnight jitter must be at least 0 and under a day")
        super().__init__(f"deferred until {until.isoformat()}: {reason}")
        self.until = until
        self.reason = reason
        self.midnight_jitter = midnight_jitter

    def until_on(self, database_now: datetime) -> datetime:
        """When the deferred job runs, given the database's clock at the deferred run's start
        (its `started_at`, which is never after the refusal; follow-up 770): the first
        UTC midnight after it plus the jitter for a midnight deferral (the per-day spend total
        and its holds roll over at the database's UTC midnight, migrations 0003 and 0027), else
        `until` unchanged."""
        if self.midnight_jitter is None:
            return self.until
        return next_utc_midnight(database_now) + self.midnight_jitter


class PermanentError(Exception):
    """Retrying cannot help (a bad document, a 4xx, a configuration bug). The stage goes dead."""


class DeferralLimitReached(PermanentError):
    """A stage asked to defer again after it had already waited `MAX_DEFERRED_WAIT` in one
    unbroken run of deferrals: it goes dead, where an operator sees it (review M2)."""


# The longest a stage may keep deferring before it goes dead: from the start of its first
# deferred stage run in an unbroken run of deferrals (for the same stage and generation) to the
# deferral that would exceed it. A first value, not measured. The total wait can pass it by one
# deferral at most (up to a day, plus the midnight jitter): a stage that might run at its next
# resume is not cut short.
MAX_DEFERRED_WAIT: Final = timedelta(days=7)


def next_utc_midnight(after: datetime) -> datetime:
    """The first UTC midnight strictly after `after` (timezone-aware): when the per-day spend
    total starts again."""
    if after.tzinfo is None:
        raise ValueError("next_utc_midnight needs a timezone-aware time")
    tomorrow = after.astimezone(UTC).date() + timedelta(days=1)
    return datetime.combine(tomorrow, datetime.min.time(), UTC)


# Errors the same job will hit again however often it runs: a constraint or type violation, a
# missing privilege or object (configuration), a blob that isn't there or isn't ours.
_PERMANENT: Final = (
    PermanentError,
    sa_exc.IntegrityError,
    sa_exc.DataError,
    sa_exc.ProgrammingError,
    BlobNotFoundError,
    BlobAccessDeniedError,
    BlobCorruptError,
)


def is_transient(exc: BaseException) -> bool:
    """Unknown errors count as transient: a few wasted attempts beat dropping a document on an
    error nobody classified. Stages raise PermanentError for what is known to be permanent."""
    return not isinstance(exc, _PERMANENT)


# Set on a failure's exception by `mark_retry`: whether the stage runner recorded it as final.
_FINAL_ATTR: Final = "_intake_stage_final"


def mark_retry(exc: BaseException, *, retry: bool) -> None:
    """Hand the stage runner's decision on a failure to the queue, on the exception itself (the
    one thing the retry strategy sees with the job). The runner counts a stage's attempts in
    stage runs, across jobs, while Procrastinate counts them per job, and a deferral's new job
    starts again at attempt 1: so a stage the runner records dead could still get a
    Procrastinate retry, which found it dead and ended SKIPPED (follow-up 52). With
    `retry=False` the job ends failed, with no further retry. Set both ways, so an exception
    object raised again (a shared instance) carries this failure's decision, not an old one."""
    setattr(exc, _FINAL_ATTR, not retry)


def is_final(exc: BaseException) -> bool:
    """Whether the stage runner recorded this failure as the stage going dead (`mark_retry`)."""
    return getattr(exc, _FINAL_ATTR, False) is True


@dataclass(frozen=True)
class RetryPolicy:
    """Attempts and backoff for one stage. The defaults are the 1.3 first guesses; each stage's
    own values come from `retry_policy` (ADR 0015: set in 2.1, tuned from the drills)."""

    max_attempts: int = 5
    base_s: float = 2.0
    cap_s: float = 300.0
    rng: random.Random = field(default_factory=random.Random, compare=False, repr=False)

    def will_retry(self, exc: BaseException, attempt: int) -> bool:
        """`attempt` counts from 1 for the attempt that just failed."""
        return is_transient(exc) and attempt < self.max_attempts

    def wait_s(self, attempt: int) -> float:
        # Full jitter: uniform over [0, min(cap, base * 2^(attempt - 1))].
        return self.rng.uniform(0, min(self.cap_s, self.base_s * 2 ** (attempt - 1)))

    def longest_wait_s(self) -> float:
        """The most the queue can wait in all between the first attempt and the last: each wait
        at its jitter's upper bound. Full jitter makes the real total anything from 0 to this."""
        return sum(
            min(self.cap_s, self.base_s * 2 ** (attempt - 1))
            for attempt in range(1, self.max_attempts)
        )


# Per-stage attempts and backoff (ADR 0015 §2.1: "proposals set in 2.1 and tuned from the
# drills"; S2.1, follow-up 93). First values, not measured; each is a `RetryPolicy`'s arguments.
# - parse, extract, validate keep the 1.3 values (5 attempts, 2 s base: at most 30 s of waits).
#   Extract relies on the provider pause for an outage: in drill `fault-drill-20261227-084148`
#   the refusing provider was paused after 3 attempts, the document deferred (not an attempt)
#   and was delivered 76.2 s after the restore with no operator retry. Parse and validate call
#   only local services (the parser's not-ready wait is a deferral, ADR 0010); no drill has
#   measured an outage of theirs.
# - deliver gets a longer window. In drills `fault-drill-20261224-203321` and
#   `fault-drill-20261227-084148` a receiver answering 500 buried its delivery after 5 attempts
#   of 0.03 to 0.05 s each; the whole fault, operator retry and redelivery included, took 46.2 s
#   and 40.2 s. A receiver down for a minute needs an operator for every document.
#   10 attempts from a 5 s base, capped at 30 min, wait at most 2555 s (42.6 min) in all,
#   1277 s on average; with full jitter the total came out under 300 s in 562 of 200,000
#   simulated draws (0.281 %, seed 1; a computation, not a measurement, regenerated by
#   `tests/test_sweeper_attempts.py::test_the_deliver_schedule_rarely_ends_within_five_minutes`),
#   so a 5-minute receiver outage almost never buries a delivery. Attempts cost no model call,
#   and ADR 0018 sets no bound on the schedule. The price: after the receiver is back, the next
#   attempt can be up to 21 min away (the ninth wait's bound, 1280 s).
# (max_attempts, base_s, cap_s) per stage.
_STAGE_RETRY: Final[dict[str, tuple[int, float, float]]] = {
    "parse": (5, 2.0, 300.0),
    "extract": (5, 2.0, 300.0),
    "validate": (5, 2.0, 300.0),
    "deliver": (10, 5.0, 1800.0),
}


def retry_policy(stage: str) -> RetryPolicy:
    """The stage's own retry policy, a new instance (with its own jitter source) per call. The
    stage's worker, the stalled-job handler and the sweeper must all use the same one."""
    if stage not in STAGES:
        raise ValueError(f"unknown stage {stage!r}")
    max_attempts, base_s, cap_s = _STAGE_RETRY[stage]
    return RetryPolicy(max_attempts=max_attempts, base_s=base_s, cap_s=cap_s)


class _JitterRetry(BaseRetryStrategy):
    def __init__(self, policy: RetryPolicy) -> None:
        self.policy = policy

    def get_retry_decision(self, *, exception: BaseException, job: Job) -> RetryDecision | None:
        attempt = job.attempts + 1
        if is_final(exception) or not self.policy.will_retry(exception, attempt):
            return None
        return RetryDecision(
            retry_at=datetime.now(UTC) + timedelta(seconds=self.policy.wait_s(attempt))
        )


@dataclass(frozen=True)
class JobInfo:
    """What a stage handler learns about its job."""

    job_id: int | None
    attempt: int  # Procrastinate's attempt for this job, from 1


StageHandler = Callable[[JobInfo, UUID, UUID, int], Awaitable[None]]


def create_app(database_url_libpq: str, *, pool_max: int = 4) -> procrastinate.App:
    connector = procrastinate.PsycopgConnector(
        conninfo=database_url_libpq, min_size=1, max_size=pool_max
    )
    return procrastinate.App(connector=connector)


def register_stage(
    app: procrastinate.App, stage: str, handler: StageHandler, policy: RetryPolicy
) -> None:
    """Register the worker side of one stage: its task name and queue match what
    `intake_enqueue_stage` writes."""
    if stage not in STAGES:
        raise ValueError(f"unknown stage {stage!r}")

    async def task(
        context: procrastinate.JobContext, tenant_id: str, document_id: str, generation: int
    ) -> None:
        info = JobInfo(job_id=context.job.id, attempt=context.job.attempts + 1)
        await handler(info, UUID(tenant_id), UUID(document_id), generation)

    app.task(name=f"intake.{stage}", queue=stage, pass_context=True, retry=_JitterRetry(policy))(
        task
    )


ExportHandler = Callable[[JobInfo, UUID, UUID], Awaitable[None]]


def register_export(app: procrastinate.App, handler: ExportHandler, policy: RetryPolicy) -> None:
    """Register the worker side of the export task: the name and queue `intake_enqueue_export`
    writes. The deliver worker runs it, with the deliver stage's policy."""

    async def task(context: procrastinate.JobContext, tenant_id: str, export_id: str) -> None:
        info = JobInfo(job_id=context.job.id, attempt=context.job.attempts + 1)
        await handler(info, UUID(tenant_id), UUID(export_id))

    app.task(name=EXPORT_TASK, queue=EXPORT_QUEUE, pass_context=True, retry=_JitterRetry(policy))(
        task
    )


async def run_worker(
    app: procrastinate.App,
    queues: list[str],
    *,
    concurrency: int = 1,
    wait: bool = True,
    **options: Any,
) -> None:
    async with app.open_async():
        await app.run_worker_async(
            queues=queues,
            concurrency=concurrency,
            wait=wait,
            # Cleanup is `maintenance`'s job (ADR 0011); workers can't delete jobs.
            delete_jobs="never",
            stalled_worker_timeout=STALLED_AFTER_S,
            **options,
        )


@dataclass(frozen=True)
class StalledJob:
    job_id: int
    stage: str
    tenant_id: UUID
    document_id: UUID
    generation: int
    attempts: int  # finished attempts before this one


async def stalled_jobs(app: procrastinate.App, seconds_since_heartbeat: float) -> list[StalledJob]:
    """Stage jobs still `doing` whose worker stopped sending heartbeats (it crashed or hung)."""
    found = []
    for job in await app.job_manager.get_stalled_jobs(
        seconds_since_heartbeat=seconds_since_heartbeat
    ):
        if job.id is None or not job.task_name.startswith("intake.") or job.queue not in STAGES:
            continue
        args = job.task_kwargs
        found.append(
            StalledJob(
                job_id=job.id,
                stage=job.queue,
                tenant_id=UUID(str(args["tenant_id"])),
                document_id=UUID(str(args["document_id"])),
                generation=int(str(args["generation"])),
                attempts=job.attempts,
            )
        )
    return found


@dataclass(frozen=True)
class StalledExport:
    job_id: int
    attempts: int  # finished attempts before this one
    # From the job's own arguments (`intake_enqueue_export`); None when they don't parse.
    tenant_id: UUID | None = None
    export_id: UUID | None = None


async def stalled_export_jobs(
    app: procrastinate.App, seconds_since_heartbeat: float
) -> list[StalledExport]:
    """Export jobs still `doing` whose worker stopped sending heartbeats. An export job is safe
    to run again (`intake_api.exports`: it hands off once and sends only an undelivered row)."""
    return [
        StalledExport(
            job_id=job.id,
            attempts=job.attempts,
            tenant_id=_uuid_arg(job.task_kwargs, "tenant_id"),
            export_id=_uuid_arg(job.task_kwargs, "export_id"),
        )
        for job in await app.job_manager.get_stalled_jobs(
            queue=EXPORT_QUEUE, seconds_since_heartbeat=seconds_since_heartbeat
        )
        if job.id is not None and job.task_name == EXPORT_TASK
    ]


def _uuid_arg(kwargs: Any, name: str) -> UUID | None:
    try:
        return UUID(str(kwargs[name]))
    except (KeyError, TypeError, ValueError):
        return None


async def stalled_maintenance_jobs(
    app: procrastinate.App, seconds_since_heartbeat: float
) -> list[int]:
    """Maintenance's own periodic jobs still `doing` whose worker stopped sending heartbeats
    (follow-up 21). They carry no document: ending them is all the recovery they need, since
    the next cron tick defers a fresh one."""
    return [
        job.id
        for job in await app.job_manager.get_stalled_jobs(
            queue=MAINTENANCE_QUEUE, seconds_since_heartbeat=seconds_since_heartbeat
        )
        if job.id is not None and job.task_name.startswith(MAINTENANCE_TASK_PREFIX)
    ]


async def retry_stalled(app: procrastinate.App, job_id: int, at: datetime) -> str:
    """Put a stalled job back in the queue; this uses up an attempt. Returns the job's status
    afterwards: `todo` if it was retried, `failed` if Procrastinate ended it instead because
    another job holds its queueing lock (Procrastinate 3.12 does that without raising)."""
    await app.job_manager.retry_job_by_id_async(job_id, retry_at=at)
    status = await app.job_manager.get_job_status_async(job_id)
    return str(status.value)


async def fail_stalled(app: procrastinate.App, job_id: int) -> None:
    await app.job_manager.finish_job_by_id_async(
        job_id, status=procrastinate.jobs.Status.FAILED, delete_job=False
    )


async def delete_finished_jobs(
    app: procrastinate.App, *, succeeded_after_h: int, failed_after_h: int
) -> None:
    """Keep the job table bounded (ADR 0011). Job history lives in `stage_runs`, so finished
    jobs are only kept long enough to debug from."""
    await app.job_manager.delete_old_jobs(nb_hours=succeeded_after_h)
    await app.job_manager.delete_old_jobs(
        nb_hours=failed_after_h,
        include_failed=True,
        include_cancelled=True,
        include_aborted=True,
    )


def register_periodic(
    app: procrastinate.App, name: str, cron: str, run: Callable[[], Awaitable[object]]
) -> None:
    """A maintenance task on a cron schedule. The maintenance worker defers it itself."""

    async def task(timestamp: int) -> None:
        await run()

    registered = app.task(name=f"{MAINTENANCE_TASK_PREFIX}{name}", queue=MAINTENANCE_QUEUE)(task)
    app.periodic(cron=cron, periodic_id=name)(registered)
