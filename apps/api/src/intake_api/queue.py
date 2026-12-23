"""The job queue behind a thin interface (ADR 0011). Only this module imports Procrastinate, so a
hand-rolled queue could replace it.

- `enqueue` creates a stage job inside the caller's SQLAlchemy transaction, through the
  `intake_enqueue_stage` database function (migration 0002): the job exists exactly when the
  state change that needs it commits. No sweeper is needed for the normal handoff.
- `RetryPolicy` is the one retry layer (ADR 0015): exponential backoff with full jitter.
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
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

log = logging.getLogger(__name__)

STAGES: Final = ("parse", "extract", "validate", "deliver")
_ENQUEUE = text("SELECT intake_enqueue_stage(:stage, :document_id, :generation)")


async def enqueue(
    session: AsyncSession, stage: str, document_id: UUID, generation: int
) -> int | None:
    """Create the job for `stage` of this document generation, in the session's transaction and
    under its tenant. Returns the job ID, or None when that job is already waiting (the
    database's queueing lock on stage, document and generation is the idempotency key)."""
    if stage not in STAGES:
        raise ValueError(f"unknown stage {stage!r}")
    result = await session.execute(
        _ENQUEUE, {"stage": stage, "document_id": document_id, "generation": generation}
    )
    job_id: int | None = result.scalar_one()
    log.info(
        "stage enqueued" if job_id else "stage already queued",
        extra={"document_id": str(document_id), "stage": stage, "generation": generation},
    )
    return job_id


class PermanentError(Exception):
    """Retrying cannot help (a bad document, a 4xx, a configuration bug). The stage goes dead."""


def is_transient(exc: BaseException) -> bool:
    """Unknown errors count as transient: a few wasted attempts beat dropping a document on an
    error nobody classified. Stages raise PermanentError for what is known to be permanent."""
    return not isinstance(exc, PermanentError)


@dataclass(frozen=True)
class RetryPolicy:
    """Attempts and backoff for one stage. The numbers are first guesses (ADR 0015: set in 1.3,
    tuned in 2.1 from measured latencies and the drills)."""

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


class _JitterRetry(BaseRetryStrategy):
    def __init__(self, policy: RetryPolicy) -> None:
        self.policy = policy

    def get_retry_decision(self, *, exception: BaseException, job: Job) -> RetryDecision | None:
        attempt = job.attempts + 1
        if not self.policy.will_retry(exception, attempt):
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


async def retry_stalled(app: procrastinate.App, job_id: int, at: datetime) -> None:
    """Put a stalled job back in the queue; this uses up an attempt."""
    await app.job_manager.retry_job_by_id_async(job_id, retry_at=at)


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

    registered = app.task(name=f"intake.maintenance.{name}", queue="maintenance")(task)
    app.periodic(cron=cron, periodic_id=name)(registered)
