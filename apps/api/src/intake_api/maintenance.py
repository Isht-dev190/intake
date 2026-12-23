"""Periodic upkeep, run by the `maintenance` role (ADR 0011, ADR 0017).

- `sweep`: tenant by tenant, finds documents waiting at a stage with no live job. An `ok` stage is
  re-enqueued (a job deleted by hand, or created before its stage existed), unless that stage's
  job for this generation already ended failed: then it is marked dead, so a failure the stage
  couldn't record can't restart the attempts forever (review 1.3, H2). A `retrying` stage whose
  job is gone can never retry, so it is marked dead (follow-up 4). Normal handoffs don't need
  it: enqueue is transactional.
- `handle_stalled`: a job whose worker died is retried, which uses an attempt; once attempts are
  used up the job fails and the stage goes dead, so a document that kills its worker every time
  can't loop forever.
- `cleanup`: deletes finished jobs after a retention period.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

import procrastinate
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api import queue
from intake_api.schema import documents, stage_runs, tenants
from intake_api.stages import ACTIVE_STAGES, STAGE_AT, TRANSITIONS
from intake_api.tenancy import tenant_session

log = logging.getLogger(__name__)

# Retention (ADR 0011, set in 1.3): first values, not measured.
SUCCEEDED_RETENTION_H = 24 * 7
FAILED_RETENTION_H = 24 * 30


@dataclass(frozen=True)
class SweepReport:
    requeued: int = 0
    marked_dead: int = 0


_WAITING_WITHOUT_JOB = text("""
    SELECT d.id, d.position, d.generation, d.stage_status,
      ARRAY(
        SELECT DISTINCT j.queue_name FROM procrastinate_jobs j
        WHERE j.args->>'document_id' = d.id::text
          AND j.args->>'generation' = d.generation::text
          AND j.status IN ('failed', 'cancelled', 'aborted')
      ) AS ended_queues
    FROM documents d
    WHERE d.position = ANY(:positions)
      AND d.stage_status IN ('ok', 'retrying')
      AND d.updated_at < now() - make_interval(secs => :grace_s)
      AND NOT EXISTS (
        SELECT 1 FROM procrastinate_jobs j
        WHERE j.args->>'document_id' = d.id::text
          AND j.status IN ('todo', 'doing')
      )
    ORDER BY d.updated_at
    LIMIT :limit
""")


async def sweep(
    sessions: async_sessionmaker[AsyncSession], *, grace_s: float = 120, limit: int = 500
) -> SweepReport:
    """The grace period leaves a just-committed state change time to be picked up."""
    async with sessions() as session:
        tenant_ids = list((await session.execute(select(tenants.c.id))).scalars())
    positions = [pos for pos, stage in STAGE_AT.items() if stage in ACTIVE_STAGES]
    requeued = dead = 0
    for tenant_id in tenant_ids:
        async with tenant_session(sessions, tenant_id) as session, session.begin():
            rows = (
                await session.execute(
                    _WAITING_WITHOUT_JOB,
                    {"positions": positions, "grace_s": grace_s, "limit": limit},
                )
            ).all()
            for doc_id, position, generation, stage_status, ended_queues in rows:
                if stage_status == "ok" and STAGE_AT[position] not in ended_queues:
                    await queue.enqueue(session, STAGE_AT[position], doc_id, generation)
                    requeued += 1
                elif await _mark_dead(session, doc_id, position, generation, stage_status):
                    dead += 1
    if requeued or dead:
        log.warning("sweep: requeued %d, marked dead %d", requeued, dead)
    return SweepReport(requeued=requeued, marked_dead=dead)


async def _mark_dead(
    session: AsyncSession, doc_id: UUID, position: str, generation: int, from_status: str | None
) -> bool:
    stage = STAGE_AT[position]
    guard = [
        documents.c.id == doc_id,
        documents.c.position == position,
        documents.c.generation == generation,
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


async def handle_stalled(
    app: procrastinate.App,
    sessions: async_sessionmaker[AsyncSession],
    policy: queue.RetryPolicy,
    *,
    seconds_since_heartbeat: float = queue.STALLED_AFTER_S,
) -> int:
    """Returns the number of stalled jobs handled."""
    stalled = await queue.stalled_jobs(app, seconds_since_heartbeat)
    for job in stalled:
        attempt = job.attempts + 1
        ctx = {"document_id": str(job.document_id), "stage": job.stage}
        if attempt < policy.max_attempts:
            at = datetime.now(UTC) + timedelta(seconds=policy.wait_s(attempt))
            await queue.retry_stalled(app, job.job_id, at)
            log.warning("stalled job retried", extra=ctx)
            continue
        await queue.fail_stalled(app, job.job_id)
        expects = TRANSITIONS[job.stage][0]
        async with tenant_session(sessions, job.tenant_id) as session, session.begin():
            await _mark_dead(session, job.document_id, expects, job.generation, None)
            # The attempt that died never closed its stage run.
            await session.execute(
                update(stage_runs)
                .where(
                    stage_runs.c.document_id == job.document_id,
                    stage_runs.c.generation == job.generation,
                    stage_runs.c.stage == job.stage,
                    stage_runs.c.outcome == "running",
                )
                .values(outcome="dead", error_class="WorkerLost", finished_at=func.now())
            )
        log.error("stalled job out of attempts; stage dead", extra=ctx)
    return len(stalled)


async def cleanup(app: procrastinate.App) -> None:
    await queue.delete_finished_jobs(
        app, succeeded_after_h=SUCCEEDED_RETENTION_H, failed_after_h=FAILED_RETENTION_H
    )
