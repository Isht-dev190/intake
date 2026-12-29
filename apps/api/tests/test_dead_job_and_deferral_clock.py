"""Follow-ups 52 and 59, against real Postgres and Procrastinate.

52: the stage runner counts a stage's attempts in stage runs, across jobs; Procrastinate counts
them per job, and a deferral's new job starts again at attempt 1. A stage the runner records
dead must end its job there, without one more Procrastinate retry (which only found a dead
stage and ended SKIPPED).

59: a spend cap's deferral is scheduled for the next UTC midnight, and the API shows that
midnight from the run's `finished_at`. Both now follow one clock, the database's, so a deferral
recorded just before or just after midnight shows the midnight it was scheduled after."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from intake_api import queue
from intake_api.dbadmin import libpq_dsn
from intake_api.extract import deferral_for
from intake_api.providers import SpendCapReached
from intake_api.queue import Deferred, JobInfo, RetryPolicy
from intake_api.stages import Outcome, StageJob, StageResult, StageRunner
from tests.conftest import TENANT_A, ClientFor, Db, SessionsFor, api_settings
from tests.test_deferral import _run_as_worker, _scheduled
from tests.test_queue import NO_WAIT, _doc, _purge_queue, _runs, new_doc  # noqa: F401 (fixtures)

NewDoc = Callable[..., Awaitable[UUID]]
TICK = timedelta(milliseconds=100)


async def _slow(job: StageJob) -> StageResult:
    raise TimeoutError("parser slow")


def _job_rows(admin: psycopg.Connection, doc_id: UUID) -> list[tuple[Any, ...]]:
    return admin.execute(
        "SELECT status::text, attempts FROM procrastinate_jobs"
        " WHERE args->>'document_id' = %s AND queue_name = 'parse' ORDER BY id",
        (str(doc_id),),
    ).fetchall()


# -- 52: a dead stage ends its job --------------------------------------------------------


async def test_a_stage_recorded_dead_gets_no_further_procrastinate_retry(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
) -> None:
    """The stage has used two of its three attempts in earlier jobs (as after a deferral), so
    the job's first Procrastinate attempt is the stage's last: the runner records it dead, and
    the job ends failed with that one attempt, not back in the queue for a retry."""
    doc_id = await new_doc()
    # A long backoff: a retry the queue wrongly scheduled would sit in `todo`, plainly visible.
    policy = RetryPolicy(max_attempts=3, base_s=600, cap_s=600, rng=random.Random(1))
    runner = StageRunner("parse", _slow, sessions_for("parse_driver"), policy)
    for _ in range(policy.max_attempts - 1):
        with pytest.raises(TimeoutError):
            await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1)
    assert _doc(admin_sql, doc_id) == ("received", "retrying", "parse", 1)
    assert _job_rows(admin_sql, doc_id) == [("todo", 0)]

    _purge_queue(admin_sql, "parse", {doc_id})
    app = queue.create_app(libpq_dsn(db.url("parse_driver")))
    queue.register_stage(app, "parse", runner, policy)
    await asyncio.wait_for(queue.run_worker(app, ["parse"], wait=False), timeout=60)

    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)
    assert [r[3] for r in _runs(admin_sql, doc_id)] == ["retrying", "retrying", "dead"]
    assert _job_rows(admin_sql, doc_id) == [("failed", 1)]


def test_the_runners_decision_rides_on_the_exception_both_ways() -> None:
    """Negative: only a failure the runner recorded dead is final; an exception object raised
    again after it carries the new decision, not the old one."""
    exc = TimeoutError("again")
    assert not queue.is_final(exc)  # unmarked (an error outside the runner): the queue decides
    queue.mark_retry(exc, retry=False)
    assert queue.is_final(exc)
    queue.mark_retry(exc, retry=True)
    assert not queue.is_final(exc)


# -- 59: one clock for the schedule and the shown time ------------------------------------


def test_a_midnight_deferral_takes_its_midnight_from_the_database_clock() -> None:
    midnight = datetime(2026, 12, 25, tzinfo=UTC)
    jitter = timedelta(minutes=7)
    # The worker's clock is just past midnight; the database's is just before it.
    deferred = deferral_for(SpendCapReached("per-day cap"), midnight + TICK, random.Random(3))
    assert deferred is not None and deferred.midnight_jitter is not None
    assert deferred.until == midnight + timedelta(days=1) + deferred.midnight_jitter  # estimate
    assert deferred.until_on(midnight - TICK) == midnight + deferred.midnight_jitter
    # And the other way round.
    late = Deferred(midnight + jitter, "SpendCapReached", midnight_jitter=jitter)
    assert late.until_on(midnight + TICK) == midnight + timedelta(days=1) + jitter
    # Negative: a deferral to a fixed time (a quota's Retry-After) keeps it on any clock.
    fixed = Deferred(midnight + jitter, "ProviderUnavailableError")
    assert fixed.until_on(midnight - timedelta(days=3)) == midnight + jitter
    for bad in (timedelta(seconds=-1), timedelta(days=1)):
        with pytest.raises(ValueError):
            Deferred(midnight, "SpendCapReached", midnight_jitter=bad)


def _fixed_clock(at: datetime) -> Callable[[AsyncSession], Awaitable[datetime]]:
    async def clock(session: AsyncSession) -> datetime:
        return at

    return clock


def _capped_started_at(
    started_at: datetime, worker_now: datetime, rng: random.Random, admin_sql: psycopg.Connection
) -> Callable[[StageJob], Any]:
    """Work whose run started at `started_at` (by the database clock) and then hits the spend
    cap, its deferral computed on the worker's clock `worker_now`."""

    async def work(job: StageJob) -> StageResult:
        admin_sql.execute(
            "UPDATE stage_runs SET started_at = %s WHERE id = %s", (started_at, job.run_id)
        )
        deferred = deferral_for(SpendCapReached("per-day cap"), worker_now, rng)
        assert deferred is not None
        raise deferred

    return work


@pytest.mark.parametrize("start_side", [-1, 1], ids=["started-before-midnight", "started-after"])
async def test_a_spend_cap_deferral_counts_its_midnight_from_the_runs_start(
    start_side: int,
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    """Follow-ups 59 and 770. The run starts on either side of a UTC midnight and its deferral
    is recorded just after it, on a worker whose clock reads the other side. The job is
    scheduled after the first midnight following the run's start: a run that started (and so
    was refused) before midnight is not scheduled a day late. The API's `resumes_after` names
    that same midnight, and `waiting_since` stays the recorded time. The boundary is the last
    real UTC midnight, so the schedule stays within the two days `intake_enqueue_stage`
    allows."""
    real = admin_sql.execute("SELECT now()").fetchone()
    assert real is not None
    midnight = datetime.combine(real[0].astimezone(UTC).date(), datetime.min.time(), UTC)
    started_at = midnight + start_side * TICK
    recorded_at = midnight + 2 * TICK
    worker_now = midnight - start_side * TICK
    jitter = random.Random(5)
    expected_jitter = deferral_for(SpendCapReached("x"), worker_now, random.Random(5))
    assert expected_jitter is not None and expected_jitter.midnight_jitter is not None
    resumes = midnight if start_side < 0 else midnight + timedelta(days=1)

    doc_id = await new_doc()
    runner = StageRunner(
        "parse",
        _capped_started_at(started_at, worker_now, jitter, admin_sql),
        sessions_for("parse_driver"),
        NO_WAIT,
        clock=_fixed_clock(recorded_at),
    )
    try:
        await _check_the_midnight(
            runner,
            doc_id,
            started_at,
            recorded_at,
            resumes,
            client_for,
            admin_sql,
            expected_jitter.midnight_jitter,
        )
    finally:
        # The job is scheduled at the last real midnight, so it is already due: left behind,
        # it would trip the queue-age alert in other tests that share this database.
        admin_sql.execute(
            "DELETE FROM procrastinate_jobs WHERE args->>'document_id' = %s", (str(doc_id),)
        )


async def _check_the_midnight(
    runner: StageRunner,
    doc_id: UUID,
    started_at: datetime,
    recorded_at: datetime,
    resumes: datetime,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
    jitter: timedelta,
) -> None:
    assert await _run_as_worker(runner, admin_sql, doc_id) is Outcome.DEFERRED
    assert [(r[3], r[4]) for r in _runs(admin_sql, doc_id)] == [("deferred", "SpendCapReached")]
    stamped = admin_sql.execute(
        "SELECT started_at, finished_at FROM stage_runs WHERE document_id = %s", (doc_id,)
    ).fetchone()
    assert stamped is not None and tuple(stamped) == (started_at, recorded_at)
    [(scheduled_at, _, _)] = _scheduled(admin_sql, doc_id)
    assert scheduled_at == resumes + jitter
    async with client_for(api_settings()) as client:
        shown = (await client.get(f"/documents/{doc_id}")).json()
        assert "waiting_from" not in shown
        assert datetime.fromisoformat(shown["waiting_since"]) == recorded_at
        assert datetime.fromisoformat(shown["resumes_after"]) == resumes
        listed = (await client.get("/documents")).json()["items"]
        [row] = [d for d in listed if d["id"] == str(doc_id)]
        assert datetime.fromisoformat(row["resumes_after"]) == resumes
        result = (await client.get(f"/documents/{doc_id}/result")).json()
        assert "waiting_from" not in result
        assert datetime.fromisoformat(result["resumes_after"]) == resumes


async def test_a_fixed_time_deferral_is_scheduled_as_asked_whatever_the_clock(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    """Negative: only a midnight deferral moves with the database clock; a quota's time stays."""
    real = admin_sql.execute("SELECT now()").fetchone()
    assert real is not None
    until = real[0] + timedelta(hours=1)

    async def quota(job: StageJob) -> StageResult:
        raise Deferred(until, "ProviderUnavailableError")

    doc_id = await new_doc()
    runner = StageRunner(
        "parse",
        quota,
        sessions_for("parse_driver"),
        NO_WAIT,
        clock=_fixed_clock(real[0] - timedelta(days=1)),
    )
    assert await _run_as_worker(runner, admin_sql, doc_id) is Outcome.DEFERRED
    [(scheduled_at, _, _)] = _scheduled(admin_sql, doc_id)
    assert scheduled_at == until
