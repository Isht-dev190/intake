"""A stage's attempts are counted from its last dead run (audit of 2026-12-26): an operator's
retry of a dead stage gets a full set of attempts with queue retries again, whichever path
marked it dead (the runner, the sweeper, the stalled-job handler), and the stalled-job handler
counts stage runs, so a deferral's fresh job does not reset the cap. Against real Postgres and
Procrastinate."""

import asyncio
from collections.abc import Awaitable, Callable
from uuid import UUID

import psycopg
import pytest

from intake_api import maintenance, queue
from intake_api.dbadmin import libpq_dsn
from intake_api.queue import JobInfo
from intake_api.stages import Outcome, StageJob, StageResult, StageRunner
from tests.conftest import TENANT_A, ClientFor, Db, SessionsFor, api_settings
from tests.test_queue import NO_WAIT, _doc, _fake_stalled, _jobs, _parsed, _runs, new_doc  # noqa: F401

NewDoc = Callable[..., Awaitable[UUID]]
MAX = NO_WAIT.max_attempts


def _drop_jobs(admin: psycopg.Connection, doc_id: UUID) -> None:
    admin.execute("DELETE FROM procrastinate_jobs WHERE args->>'document_id' = %s", (str(doc_id),))


async def _operator_retry(client_for: ClientFor, admin: psycopg.Connection, doc_id: UUID) -> None:
    # The runner is called directly in these tests, so its jobs stay queued: clear them first,
    # as the queue would have ended them.
    _drop_jobs(admin, doc_id)
    async with client_for(api_settings()) as client:
        response = await client.post(f"/documents/{doc_id}/retry", json={"generation": 1})
    assert response.status_code == 200, response.text


def _flaky(seen: list[int]) -> Callable[[StageJob], Awaitable[StageResult]]:
    async def work(job: StageJob) -> StageResult:
        seen.append(job.run_attempt)
        raise TimeoutError("receiver down")

    return work


async def test_a_manual_retry_of_a_stage_the_runner_killed_gets_queue_retries_again(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await new_doc()
    seen: list[int] = []
    runner = StageRunner("parse", _flaky(seen), sessions_for("parse_driver"), NO_WAIT)
    for attempt in range(1, MAX + 1):
        with pytest.raises(TimeoutError):
            await runner.run(JobInfo(None, attempt), TENANT_A, doc_id, 1)
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)

    await _operator_retry(client_for, admin_sql, doc_id)
    with pytest.raises(TimeoutError):
        await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1)
    # Before the fix this was attempt MAX + 1 of MAX: dead at once, with no queue retry.
    assert seen == [*range(1, MAX + 1), 1]
    assert _doc(admin_sql, doc_id) == ("received", "retrying", "parse", 1)
    assert _runs(admin_sql, doc_id)[-1] == (1, "parse", MAX + 1, "retrying", "TimeoutError")

    # A lost job after the retry is requeued by the sweeper, not killed for the old attempts.
    _drop_jobs(admin_sql, doc_id)
    admin_sql.execute(
        "UPDATE documents SET updated_at = now() - interval '1 hour' WHERE id = %s", (doc_id,)
    )
    await maintenance.sweep(sessions_for("maintenance"), grace_s=60, max_attempts=MAX)
    assert _doc(admin_sql, doc_id) == ("received", "retrying", "parse", 1)
    assert [j[2] for j in _jobs(admin_sql, doc_id)] == ["todo"]

    # And the retried stage still goes dead once its new attempts are used up.
    for attempt in range(2, MAX + 1):
        with pytest.raises(TimeoutError):
            await runner.run(JobInfo(None, attempt), TENANT_A, doc_id, 1)
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)


async def test_a_manual_retry_of_a_stage_the_sweeper_killed_starts_its_attempts_again(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await new_doc()
    _drop_jobs(admin_sql, doc_id)
    for attempt in range(1, MAX + 1):
        admin_sql.execute(
            "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt,"
            " outcome, error_class, finished_at)"
            " VALUES (%s, %s, 1, 'parse', %s, 'retrying', 'TimeoutError', now())",
            (TENANT_A, doc_id, attempt),
        )
    admin_sql.execute(
        "UPDATE documents SET stage_status = 'retrying', failed_stage = 'parse',"
        " updated_at = now() - interval '1 hour' WHERE id = %s",
        (doc_id,),
    )
    await maintenance.sweep(sessions_for("maintenance"), grace_s=60, max_attempts=MAX)
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)
    # The sweeper's verdict is on the last attempt: the mark the count restarts from.
    assert _runs(admin_sql, doc_id)[-1] == (1, "parse", MAX, "dead", "TimeoutError")

    await _operator_retry(client_for, admin_sql, doc_id)
    seen: list[int] = []
    runner = StageRunner("parse", _flaky(seen), sessions_for("parse_driver"), NO_WAIT)
    with pytest.raises(TimeoutError):
        await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1)
    assert seen == [1]
    assert _doc(admin_sql, doc_id) == ("received", "retrying", "parse", 1)


async def test_a_stalled_job_is_capped_by_the_stages_runs_not_its_own_attempts(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
) -> None:
    """A deferral's new job starts at Procrastinate attempt 0. Its stage has already used all
    but one attempt (each a worker crash), and this run stalls too: the stage goes dead."""
    doc_id = await new_doc()
    rows = [(a, "retrying", "WorkerLost") for a in range(1, MAX)]
    rows.insert(1, (MAX, "deferred", "ProviderBusy"))  # not an attempt
    for attempt, outcome, error in rows:
        admin_sql.execute(
            "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt,"
            " outcome, error_class, finished_at) VALUES (%s, %s, 1, 'parse', %s, %s, %s, now())",
            (TENANT_A, doc_id, attempt, outcome, error),
        )
    admin_sql.execute(
        "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt)"
        " VALUES (%s, %s, 1, 'parse', %s)",
        (TENANT_A, doc_id, MAX + 1),
    )
    job_id = _fake_stalled(admin_sql, doc_id, attempts=0)
    app = queue.create_app(libpq_dsn(db.url("maintenance")))
    async with app.open_async():
        await maintenance.handle_stalled(
            app, sessions_for("maintenance"), NO_WAIT, seconds_since_heartbeat=60
        )
    status = admin_sql.execute(
        "SELECT status::text FROM procrastinate_jobs WHERE id = %s", (job_id,)
    ).fetchone()
    # Before the fix: attempt 1 of MAX by the job's own count, so retried again.
    assert status is not None and status[0] == "failed"
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)
    assert _runs(admin_sql, doc_id)[-1] == (1, "parse", MAX + 1, "dead", "WorkerLost")


async def test_a_stalled_job_with_attempts_left_is_still_retried(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await new_doc()
    admin_sql.execute(
        "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt)"
        " VALUES (%s, %s, 1, 'parse', 1)",
        (TENANT_A, doc_id),
    )
    job_id = _fake_stalled(admin_sql, doc_id, attempts=0)
    app = queue.create_app(libpq_dsn(db.url("maintenance")))
    async with app.open_async():
        await maintenance.handle_stalled(
            app, sessions_for("maintenance"), NO_WAIT, seconds_since_heartbeat=60
        )
    status = admin_sql.execute(
        "SELECT status::text FROM procrastinate_jobs WHERE id = %s", (job_id,)
    ).fetchone()
    assert status is not None and status[0] in ("todo", "doing", "succeeded")
    assert _doc(admin_sql, doc_id) == ("received", "ok", None, 1)


async def test_a_retried_stage_still_succeeds_normally(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await new_doc()
    sessions = sessions_for("parse_driver")
    seen: list[int] = []
    dying = StageRunner("parse", _flaky(seen), sessions, NO_WAIT)
    for attempt in range(1, MAX + 1):
        with pytest.raises(TimeoutError):
            await dying.run(JobInfo(None, attempt), TENANT_A, doc_id, 1)
    await _operator_retry(client_for, admin_sql, doc_id)

    async def ok(job: StageJob) -> StageResult:
        seen.append(job.run_attempt)
        return _parsed(job)

    runner = StageRunner("parse", ok, sessions, NO_WAIT)
    assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    assert seen[-1] == 1
    assert _doc(admin_sql, doc_id) == ("parsed", "ok", None, 1)


def _document_is_unlocked(admin: psycopg.Connection, doc_id: UUID) -> bool:
    try:
        admin.execute("SELECT id FROM documents WHERE id = %s FOR UPDATE NOWAIT", (doc_id,))
    except psycopg.errors.LockNotAvailable:
        return False
    return True


async def test_the_sweeper_locks_the_stage_run_before_the_document(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
) -> None:
    """Review of 2026-12-26 (Low): the sweeper updated the document, then the stage run; a stage
    finish and the stalled-job handler take them the other way round, so a stale runner holding
    its run could deadlock with it. While another transaction holds the last run, the sweeper
    now waits on it holding no document lock; with the old order the NOWAIT probe failed."""
    from tests.test_reprocess_review import _waiting_on_a_lock

    doc_id = await new_doc()
    _drop_jobs(admin_sql, doc_id)
    for attempt in range(1, MAX + 1):
        admin_sql.execute(
            "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt,"
            " outcome, error_class, finished_at)"
            " VALUES (%s, %s, 1, 'parse', %s, 'retrying', 'TimeoutError', now())",
            (TENANT_A, doc_id, attempt),
        )
    admin_sql.execute(
        "UPDATE documents SET stage_status = 'retrying', failed_stage = 'parse',"
        " updated_at = now() - interval '1 hour' WHERE id = %s",
        (doc_id,),
    )
    with psycopg.connect(libpq_dsn(db.admin)) as holder:
        holder.execute(
            "SELECT id FROM stage_runs WHERE document_id = %s AND attempt = %s FOR UPDATE",
            (doc_id, MAX),
        )
        pending = asyncio.ensure_future(
            maintenance.sweep(sessions_for("maintenance"), grace_s=60, max_attempts=MAX)
        )
        try:
            await _waiting_on_a_lock(admin_sql)
            assert _document_is_unlocked(admin_sql, doc_id)
        finally:
            holder.rollback()
        report = await pending
    assert report.marked_dead == 1
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)
    assert _runs(admin_sql, doc_id)[-1] == (1, "parse", MAX, "dead", "TimeoutError")
