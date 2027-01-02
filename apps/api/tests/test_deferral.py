"""Deferred stages (ADR 0015, amendment 2026-12-24): a stage that can't run yet waits and resumes
without using an attempt, against real Postgres and Procrastinate."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg
import pytest
from sqlalchemy import false, literal, select
from sqlalchemy.exc import DBAPIError

from intake_api import maintenance, queue
from intake_api.dbadmin import libpq_dsn
from intake_api.documents import status_label
from intake_api.queue import Deferred, JobInfo, enqueue
from intake_api.stages import Outcome, StageJob, StageResult, StageRunner
from intake_api.tenancy import tenant_session
from tests.conftest import TENANT_A, ClientFor, Db, SessionsFor, api_settings
from tests.test_queue import (  # noqa: F401 (fixtures)
    NO_WAIT,
    _doc,
    _fake_stalled,
    _jobs,
    _parsed,
    _purge_queue,
    _runs,
    new_doc,
)

NewDoc = Callable[..., Awaitable[UUID]]


def _later(hours: float = 1) -> datetime:
    return datetime.now(UTC) + timedelta(hours=hours)


def _deferring(until: datetime, reason: str = "SpendCapReached") -> Callable[..., Any]:
    async def work(job: StageJob) -> StageResult:
        raise Deferred(until, reason)

    return work


async def _slow(job: StageJob) -> StageResult:
    raise TimeoutError("parser slow")


async def _good(job: StageJob) -> StageResult:
    return _parsed(job)


def _scheduled(
    admin: psycopg.Connection, doc_id: UUID, stage: str = "parse"
) -> list[tuple[Any, ...]]:
    """The document's waiting jobs for a stage: when they run, their lock mode and attempts."""
    return admin.execute(
        "SELECT scheduled_at, lock_mode::text, attempts FROM procrastinate_jobs"
        " WHERE args->>'document_id' = %s AND queue_name = %s AND status = 'todo' ORDER BY id",
        (str(doc_id), stage),
    ).fetchall()


async def _run_as_worker(
    runner: StageRunner, admin: psycopg.Connection, doc_id: UUID, attempt: int = 1
) -> Outcome:
    """Run the document's newest waiting job the way a worker does: taken (`doing`) while the
    handler runs, then finished. The handler returning means the job succeeded."""
    taken = admin.execute(
        "UPDATE procrastinate_jobs SET status = 'doing' WHERE id = (SELECT id FROM"
        " procrastinate_jobs WHERE args->>'document_id' = %s AND status = 'todo'"
        " ORDER BY id DESC LIMIT 1) RETURNING id",
        (str(doc_id),),
    ).fetchone()
    assert taken is not None
    try:
        outcome = await runner.run(JobInfo(taken[0], attempt), TENANT_A, doc_id, 1)
    except Exception:
        admin.execute("UPDATE procrastinate_jobs SET status = 'failed' WHERE id = %s", (taken[0],))
        raise
    admin.execute("UPDATE procrastinate_jobs SET status = 'succeeded' WHERE id = %s", (taken[0],))
    return outcome


# -- the stage runner -----------------------------------------------------------------------


async def test_a_deferred_stage_waits_with_a_scheduled_job_and_uses_no_attempt(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await new_doc()
    until = _later()
    runner = StageRunner("parse", _deferring(until), sessions_for("parse_driver"), NO_WAIT)
    assert await _run_as_worker(runner, admin_sql, doc_id) is Outcome.DEFERRED
    assert _doc(admin_sql, doc_id) == ("received", "waiting", "parse", 1)
    assert status_label("received", "waiting") == "Waiting"
    assert _runs(admin_sql, doc_id) == [(1, "parse", 1, "deferred", "SpendCapReached")]
    # The current job finished cleanly; one new job waits for `until`, with no attempt used, in
    # mutex lock mode so it doesn't hold the document's lock while it waits.
    assert [j[2] for j in _jobs(admin_sql, doc_id)] == ["succeeded", "todo"]
    assert _scheduled(admin_sql, doc_id) == [(until, "mutex", 0)]


async def test_repeated_deferrals_never_go_dead_and_the_stage_resumes(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await new_doc()
    sessions = sessions_for("parse_driver")
    deferring = StageRunner("parse", _deferring(_later()), sessions, NO_WAIT)
    for _ in range(NO_WAIT.max_attempts + 2):
        assert await _run_as_worker(deferring, admin_sql, doc_id) is Outcome.DEFERRED
    assert _doc(admin_sql, doc_id) == ("received", "waiting", "parse", 1)
    assert len(_scheduled(admin_sql, doc_id)) == 1  # never two live jobs for one stage
    # The resumed job is the stage's first counted attempt: a transient failure still retries,
    # and the document is no longer `waiting` once its stage runs again.
    with pytest.raises(TimeoutError):
        await _run_as_worker(StageRunner("parse", _slow, sessions, NO_WAIT), admin_sql, doc_id)
    assert _doc(admin_sql, doc_id) == ("received", "retrying", "parse", 1)
    admin_sql.execute(
        "UPDATE procrastinate_jobs SET status = 'todo' WHERE id = (SELECT max(id) FROM"
        " procrastinate_jobs WHERE args->>'document_id' = %s)",
        (str(doc_id),),
    )
    good = StageRunner("parse", _good, sessions, NO_WAIT)
    assert await _run_as_worker(good, admin_sql, doc_id, attempt=2) is Outcome.SUCCEEDED
    assert _doc(admin_sql, doc_id) == ("parsed", "ok", None, 1)
    outcomes = [r[3] for r in _runs(admin_sql, doc_id)]
    assert outcomes == ["deferred"] * (NO_WAIT.max_attempts + 2) + ["retrying", "succeeded"]


async def test_a_waiting_document_resumes_when_its_job_comes_due(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await new_doc()
    sessions = sessions_for("parse_driver")
    await _run_as_worker(
        StageRunner("parse", _deferring(_later()), sessions, NO_WAIT), admin_sql, doc_id
    )
    good = StageRunner("parse", _good, sessions, NO_WAIT)
    assert await _run_as_worker(good, admin_sql, doc_id) is Outcome.SUCCEEDED
    assert _doc(admin_sql, doc_id) == ("parsed", "ok", None, 1)
    assert _runs(admin_sql, doc_id) == [
        (1, "parse", 1, "deferred", "SpendCapReached"),
        (1, "parse", 2, "succeeded", None),
    ]


async def test_transient_failures_still_count_across_deferrals_and_go_dead_at_max(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    """Negative: deferring doesn't reset the attempts. Every job here is at Procrastinate
    attempt 1 (a deferral creates a new job), yet the third failure is the stage's last."""
    doc_id = await new_doc()
    sessions = sessions_for("parse_driver")
    deferring = StageRunner("parse", _deferring(_later()), sessions, NO_WAIT)
    slow = StageRunner("parse", _slow, sessions, NO_WAIT)
    for _ in range(NO_WAIT.max_attempts - 1):
        assert await _run_as_worker(deferring, admin_sql, doc_id) is Outcome.DEFERRED
        with pytest.raises(TimeoutError):
            await slow.run(JobInfo(None, 1), TENANT_A, doc_id, 1)
        assert _doc(admin_sql, doc_id) == ("received", "retrying", "parse", 1)
    assert await _run_as_worker(deferring, admin_sql, doc_id) is Outcome.DEFERRED
    with pytest.raises(TimeoutError):
        await slow.run(JobInfo(None, 1), TENANT_A, doc_id, 1)
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)
    outcomes = [r[3] for r in _runs(admin_sql, doc_id)]
    assert outcomes == ["deferred", "retrying"] * (NO_WAIT.max_attempts - 1) + ["deferred", "dead"]
    # A late deferred job for the dead stage changes nothing.
    assert await _run_as_worker(deferring, admin_sql, doc_id) is Outcome.SKIPPED


async def test_a_deferral_for_a_superseded_generation_schedules_nothing(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await new_doc()
    sessions = sessions_for("parse_driver")

    async def reprocessed_meanwhile(job: StageJob) -> StageResult:
        admin_sql.execute(
            "UPDATE documents SET generation = generation + 1 WHERE id = %s", (doc_id,)
        )
        raise Deferred(_later(), "SpendCapReached")

    runner = StageRunner("parse", reprocessed_meanwhile, sessions, NO_WAIT)
    assert await _run_as_worker(runner, admin_sql, doc_id) is Outcome.SUPERSEDED
    assert _runs(admin_sql, doc_id) == [(1, "parse", 1, "superseded", "SpendCapReached")]
    assert _scheduled(admin_sql, doc_id) == []


async def test_scheduled_enqueue_is_bounded(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
) -> None:
    doc_id = await new_doc()
    api = sessions_for("api")
    async with tenant_session(api, TENANT_A) as session:
        with pytest.raises(ValueError, match="timezone-aware"):
            await enqueue(session, "extract", doc_id, 1, at=datetime.now())
        with pytest.raises(DBAPIError, match="two days"):
            async with session.begin():
                await enqueue(session, "extract", doc_id, 1, at=_later(hours=72))
    with pytest.raises(ValueError, match="timezone-aware"):
        Deferred(datetime.now(), "x")


# -- the real worker ------------------------------------------------------------------------


async def test_procrastinate_worker_defers_then_resumes(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await new_doc()
    _purge_queue(admin_sql, "parse", {doc_id})
    until = _later()
    calls = 0

    async def work(job: StageJob) -> StageResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise Deferred(until, "SpendCapReached")
        return _parsed(job)

    app = queue.create_app(libpq_dsn(db.url("parse_driver")))
    runner = StageRunner("parse", work, sessions_for("parse_driver"), NO_WAIT)
    queue.register_stage(app, "parse", runner, NO_WAIT)
    await asyncio.wait_for(queue.run_worker(app, ["parse"], wait=False), timeout=60)
    # The deferring job succeeded (its one run counted by Procrastinate, no retry scheduled);
    # the new one waits, with no attempts.
    assert [(j[2], j[5]) for j in _jobs(admin_sql, doc_id)] == [("succeeded", 1), ("todo", 0)]
    assert _scheduled(admin_sql, doc_id) == [(until, "mutex", 0)]
    assert _doc(admin_sql, doc_id) == ("received", "waiting", "parse", 1)

    admin_sql.execute(
        "UPDATE procrastinate_jobs SET scheduled_at = now() - interval '1 second'"
        " WHERE args->>'document_id' = %s AND status = 'todo'",
        (str(doc_id),),
    )
    await asyncio.wait_for(queue.run_worker(app, ["parse"], wait=False), timeout=60)
    assert calls == 2
    assert _doc(admin_sql, doc_id) == ("parsed", "ok", None, 1)
    assert [j[2] for j in _jobs(admin_sql, doc_id)] == ["succeeded", "succeeded", "todo"]
    assert [r[3] for r in _runs(admin_sql, doc_id)] == ["deferred", "succeeded"]


# -- maintenance ----------------------------------------------------------------------------


async def test_the_sweeper_leaves_a_waiting_document_alone_and_requeues_a_lost_one(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    scheduled, lost = await new_doc(), await new_doc()
    sessions = sessions_for("parse_driver")
    deferring = StageRunner("parse", _deferring(_later()), sessions, NO_WAIT)
    assert await _run_as_worker(deferring, admin_sql, scheduled) is Outcome.DEFERRED
    # More deferrals than attempts: deferred runs don't count, so this isn't marked dead.
    for _ in range(NO_WAIT.max_attempts + 1):
        assert await _run_as_worker(deferring, admin_sql, lost) is Outcome.DEFERRED
    admin_sql.execute(
        "DELETE FROM procrastinate_jobs WHERE args->>'document_id' = %s AND status = 'todo'",
        (str(lost),),
    )
    admin_sql.execute(
        "UPDATE documents SET updated_at = now() - interval '1 hour' WHERE id = ANY(%s)",
        ([scheduled, lost],),
    )
    before = _scheduled(admin_sql, scheduled)
    await maintenance.sweep(
        sessions_for("maintenance"), grace_s=60, max_attempts=NO_WAIT.max_attempts
    )
    assert _scheduled(admin_sql, scheduled) == before
    assert _doc(admin_sql, scheduled) == ("received", "waiting", "parse", 1)
    # Requeued to run now (ordered lock, like any immediate job); still waiting until it runs.
    [(at, mode, attempts)] = _scheduled(admin_sql, lost)
    assert (at, mode, attempts) == (None, "ordered", 0)
    assert _doc(admin_sql, lost) == ("received", "waiting", "parse", 1)


async def _deferred_then_worker_died(
    sessions: Any, admin: psycopg.Connection, doc_id: UUID, attempts: int
) -> int:
    """The worker commits a deferral, then dies before Procrastinate marks its job finished: the
    job stays `doing` under a worker that stopped heartbeating, next to the scheduled job that
    holds the same queueing lock (review H1)."""
    job_id = _fake_stalled(admin, doc_id, attempts)
    deferring = StageRunner("parse", _deferring(_later()), sessions, NO_WAIT)
    outcome = await deferring.run(JobInfo(job_id, attempts + 1), TENANT_A, doc_id, 1)
    assert outcome is Outcome.DEFERRED
    assert [j[2] for j in _jobs(admin, doc_id)] == ["doing", "todo"]
    return job_id


def _job_status(admin: psycopg.Connection, job_id: int) -> str:
    row = admin.execute(
        "SELECT status::text FROM procrastinate_jobs WHERE id = %s", (job_id,)
    ).fetchone()
    assert row is not None
    return str(row[0])


def _come_due(admin: psycopg.Connection, doc_id: UUID) -> None:
    admin.execute(
        "UPDATE procrastinate_jobs SET scheduled_at = now() - interval '1 second'"
        " WHERE args->>'document_id' = %s AND status = 'todo'",
        (str(doc_id),),
    )


async def _handle_stalled(db: Db, sessions_for: SessionsFor) -> int:
    app = queue.create_app(libpq_dsn(db.url("maintenance")))
    async with app.open_async():
        return await maintenance.handle_stalled(
            app, sessions_for("maintenance"), NO_WAIT, seconds_since_heartbeat=60
        )


async def test_a_job_left_doing_after_a_deferral_is_ended_and_the_scheduled_job_resumes(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await new_doc()
    _purge_queue(admin_sql, "parse", {doc_id})
    sessions = sessions_for("parse_driver")
    stalled = await _deferred_then_worker_died(sessions, admin_sql, doc_id, attempts=0)
    _come_due(admin_sql, doc_id)
    calls = 0

    async def work(job: StageJob) -> StageResult:
        nonlocal calls
        calls += 1
        return _parsed(job)

    worker_app = queue.create_app(libpq_dsn(db.url("parse_driver")))
    queue.register_stage(
        worker_app, "parse", StageRunner("parse", work, sessions, NO_WAIT), NO_WAIT
    )
    # While the dead worker's job is `doing`, it holds the document's lock: the due job can't start.
    await asyncio.wait_for(queue.run_worker(worker_app, ["parse"], wait=False), timeout=60)
    assert calls == 0

    assert await _handle_stalled(db, sessions_for) >= 1
    # Only the stalled job ended; the document still waits, its scheduled job untouched.
    assert _job_status(admin_sql, stalled) == "failed"
    assert _doc(admin_sql, doc_id) == ("received", "waiting", "parse", 1)
    [(_, mode, attempts)] = _scheduled(admin_sql, doc_id)
    assert (mode, attempts) == ("mutex", 0)

    await asyncio.wait_for(queue.run_worker(worker_app, ["parse"], wait=False), timeout=60)
    assert calls == 1
    assert _doc(admin_sql, doc_id) == ("parsed", "ok", None, 1)
    assert [r[3] for r in _runs(admin_sql, doc_id)] == ["deferred", "succeeded"]


async def test_procrastinates_own_retry_ends_a_doing_job_whose_queueing_lock_is_taken(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
) -> None:
    """The race behind the check in `handle_stalled`: the job is retried as the waiting one
    appears. Procrastinate 3.12 then fails the `doing` job instead of raising (pinned here, so an
    upgrade that changes it is caught)."""
    doc_id = await new_doc()
    stalled = await _deferred_then_worker_died(
        sessions_for("parse_driver"), admin_sql, doc_id, attempts=0
    )
    app = queue.create_app(libpq_dsn(db.url("maintenance")))
    async with app.open_async():
        assert await queue.retry_stalled(app, stalled, _later()) == "failed"
    assert _job_status(admin_sql, stalled) == "failed"
    assert len(_scheduled(admin_sql, doc_id)) == 1


async def test_handle_stalled_logs_a_retry_that_ended_the_job_as_not_retried(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Follow-up 60: the waiting job appears between `handle_stalled`'s check and its retry
    (simulated by a check that finds nothing), so Procrastinate fails the job instead; the log
    says so rather than "stalled job retried"."""
    doc_id = await new_doc()
    stalled = await _deferred_then_worker_died(
        sessions_for("parse_driver"), admin_sql, doc_id, attempts=0
    )
    nothing_waiting = select(literal(1)).where(false()).exists()
    monkeypatch.setattr(maintenance, "_waiting_job", lambda *args: nothing_waiting)
    caplog.set_level(logging.WARNING, logger="intake_api.maintenance")
    assert await _handle_stalled(db, sessions_for) >= 1
    assert _job_status(admin_sql, stalled) == "failed"
    assert len(_scheduled(admin_sql, doc_id)) == 1
    mine = [
        r.getMessage()
        for r in caplog.records
        if r.name == "intake_api.maintenance" and getattr(r, "document_id", None) == str(doc_id)
    ]
    assert mine == [
        "stalled job not retried: its stage job is already waiting again; ended as failed"
    ]


async def test_a_retry_a_worker_takes_before_its_status_is_read_is_logged_as_retried(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Review L1: with a short jittered wait a worker can take the retried job (and even finish
    it) before `retry_stalled` reads its status. Only `failed` means "not retried"."""
    taken_as = {"doing": await new_doc(), "succeeded": await new_doc()}
    status_of = {_fake_stalled(admin_sql, doc, attempts=0): s for s, doc in taken_as.items()}
    real_retry = queue.retry_stalled

    async def taken_by_a_worker(app: Any, job_id: int, at: datetime) -> str:
        assert await real_retry(app, job_id, at) == "todo"
        status = status_of[job_id]
        admin_sql.execute(
            "UPDATE procrastinate_jobs SET status = %s WHERE id = %s", (status, job_id)
        )
        return status

    monkeypatch.setattr(queue, "retry_stalled", taken_by_a_worker)
    caplog.set_level(logging.WARNING, logger="intake_api.maintenance")
    assert await _handle_stalled(db, sessions_for) >= 2
    for job_id, status in status_of.items():
        doc_id = taken_as[status]
        assert _job_status(admin_sql, job_id) == status
        assert _doc(admin_sql, doc_id) == ("received", "ok", None, 1)
        mine = [
            r.getMessage()
            for r in caplog.records
            if r.name == "intake_api.maintenance" and getattr(r, "document_id", None) == str(doc_id)
        ]
        assert mine == ["stalled job retried"], status


async def test_a_stalled_job_on_its_last_attempt_never_kills_a_waiting_document(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await new_doc()
    stalled = await _deferred_then_worker_died(
        sessions_for("parse_driver"), admin_sql, doc_id, attempts=NO_WAIT.max_attempts - 1
    )
    before = _scheduled(admin_sql, doc_id)
    assert await _handle_stalled(db, sessions_for) >= 1
    assert _job_status(admin_sql, stalled) == "failed"
    assert _doc(admin_sql, doc_id) == ("received", "waiting", "parse", 1)
    assert _scheduled(admin_sql, doc_id) == before
    assert [r[3] for r in _runs(admin_sql, doc_id)] == ["deferred"]
    # The guard in `_mark_dead` itself, for a race past that check: a waiting document with a
    # scheduled job is never marked dead; without the job, it is.
    async with tenant_session(sessions_for("maintenance"), TENANT_A) as session, session.begin():
        assert not await maintenance._mark_dead(session, doc_id, "received", 1, None)
    admin_sql.execute(
        "DELETE FROM procrastinate_jobs WHERE args->>'document_id' = %s AND status = 'todo'",
        (str(doc_id),),
    )
    async with tenant_session(sessions_for("maintenance"), TENANT_A) as session, session.begin():
        assert await maintenance._mark_dead(session, doc_id, "received", 1, None)
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)


async def test_one_stalled_job_that_fails_to_be_handled_never_stops_the_pass(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Negative as well: plain stalled jobs, with no deferral, still retry or go dead."""
    bad, retried, exhausted = await new_doc(), await new_doc(), await new_doc()
    bad_job = _fake_stalled(admin_sql, bad, attempts=0)
    retried_job = _fake_stalled(admin_sql, retried, attempts=0)
    exhausted_job = _fake_stalled(admin_sql, exhausted, attempts=NO_WAIT.max_attempts - 1)
    real_retry = queue.retry_stalled

    async def failing_for_bad(app: Any, job_id: int, at: datetime) -> None:
        if job_id == bad_job:
            raise RuntimeError("database blip")
        await real_retry(app, job_id, at)

    monkeypatch.setattr(queue, "retry_stalled", failing_for_bad)
    await _handle_stalled(db, sessions_for)
    assert _job_status(admin_sql, bad_job) == "doing"  # left for the next pass
    assert _job_status(admin_sql, retried_job) == "todo"
    assert _job_status(admin_sql, exhausted_job) == "failed"
    assert _doc(admin_sql, retried) == ("received", "ok", None, 1)
    assert _doc(admin_sql, exhausted) == ("received", "dead", "parse", 1)

    monkeypatch.setattr(queue, "retry_stalled", real_retry)
    await _handle_stalled(db, sessions_for)
    assert _job_status(admin_sql, bad_job) == "todo"
    assert _doc(admin_sql, bad) == ("received", "ok", None, 1)


# -- the API --------------------------------------------------------------------------------


async def test_a_waiting_document_is_shown_waiting_and_only_reprocess_moves_it(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await new_doc()
    sessions = sessions_for("parse_driver")
    await _run_as_worker(
        StageRunner("parse", _deferring(_later()), sessions, NO_WAIT), admin_sql, doc_id
    )
    async with client_for(api_settings()) as client:
        shown = (await client.get(f"/documents/{doc_id}")).json()
        assert (shown["stage_status"], shown["status_label"]) == ("waiting", "Waiting")
        # It resumes on its own; a manual retry is for dead stages only.
        retried = await client.post(f"/documents/{doc_id}/retry", json={"generation": 1})
        assert retried.status_code == 409
        response = await client.post(
            f"/documents/{doc_id}/reprocess", json={"from_position": "received", "generation": 1}
        )
        assert response.status_code == 200
        assert (response.json()["stage_status"], response.json()["generation"]) == ("ok", 2)
    # Reprocess cancels the old generation's scheduled job (follow-up 22), so the new one runs
    # now; if the old one ran anyway (taken just before the cancel), it is superseded and
    # changes nothing.
    jobs = admin_sql.execute(
        "SELECT args->>'generation', scheduled_at IS NULL, lock_mode::text, status::text"
        " FROM procrastinate_jobs WHERE args->>'document_id' = %s AND status <> 'succeeded'"
        " ORDER BY id",
        (str(doc_id),),
    ).fetchall()
    assert jobs == [("1", False, "mutex", "cancelled"), ("2", True, "ordered", "todo")]
    old = StageRunner("parse", _good, sessions, NO_WAIT)
    assert await old.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUPERSEDED
    assert _doc(admin_sql, doc_id) == ("received", "ok", None, 2)
