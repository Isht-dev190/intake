"""Job queue v1 (1.3): transactional enqueue, the stage state machine and its failure paths,
against real Postgres and Procrastinate (ADR 0011, ADR 0012, ADR 0015, ADR 0017)."""

import asyncio
import random
import subprocess
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import insert, text
from sqlalchemy.exc import DBAPIError

from intake_api import maintenance, queue
from intake_api.dbadmin import libpq_dsn
from intake_api.documents import status_label
from intake_api.queue import JobInfo, PermanentError, RetryPolicy, enqueue
from intake_api.schema import documents
from intake_api.stages import (
    NewArtefact,
    Outcome,
    StageJob,
    StageResult,
    StageRunner,
    StageStateError,
    current_artefact,
)
from intake_api.tenancy import tenant_session
from tests.conftest import TENANT_A, TENANT_B, ClientFor, Db, SessionsFor, api_settings

NO_WAIT = RetryPolicy(max_attempts=3, base_s=0, cap_s=0)
API_DIR = Path(__file__).resolve().parents[1]


def _doc_values(tenant: UUID) -> dict[str, Any]:
    digest = uuid4().hex * 2
    return {
        "tenant_id": tenant,
        "source": "upload",
        "filename": "r.png",
        "content_type": "image/png",
        "size_bytes": 10,
        "sha256": digest,
        "object_key": f"{tenant}/{digest}",
    }


@pytest.fixture
def new_doc(sessions_for: SessionsFor) -> Callable[..., Awaitable[UUID]]:
    """A document created as `api` would: the row and its parse job in one transaction."""
    api = sessions_for("api")

    async def make(tenant: UUID = TENANT_A) -> UUID:
        async with tenant_session(api, tenant) as session, session.begin():
            doc_id: UUID = (
                await session.execute(
                    insert(documents).values(**_doc_values(tenant)).returning(documents.c.id)
                )
            ).scalar_one()
            await enqueue(session, "parse", doc_id, 1)
        return doc_id

    return make


def _jobs(admin: psycopg.Connection, doc_id: UUID) -> list[tuple[Any, ...]]:
    return admin.execute(
        "SELECT queue_name, task_name, status::text, lock, args, attempts"
        " FROM procrastinate_jobs WHERE args->>'document_id' = %s ORDER BY id",
        (str(doc_id),),
    ).fetchall()


def _doc(admin: psycopg.Connection, doc_id: UUID) -> tuple[Any, ...]:
    row = admin.execute(
        "SELECT position, stage_status, failed_stage, generation FROM documents WHERE id = %s",
        (doc_id,),
    ).fetchone()
    assert row is not None
    return tuple(row)


def _runs(admin: psycopg.Connection, doc_id: UUID) -> list[tuple[Any, ...]]:
    return admin.execute(
        "SELECT generation, stage, attempt, outcome, error_class FROM stage_runs"
        " WHERE document_id = %s ORDER BY generation, stage, attempt",
        (doc_id,),
    ).fetchall()


def _parsed(job: StageJob) -> StageResult:
    digest = uuid4().hex * 2
    return StageResult(
        "parsed",
        [
            NewArtefact(
                "parsed_text", "test-parser", f"{job.document.tenant_id}/{digest}", digest, 5
            )
        ],
    )


async def _ok(job: StageJob) -> StageResult:
    return _parsed(job)


# -- enqueue ------------------------------------------------------------------------------


async def test_upload_creates_its_parse_job_in_the_same_transaction(
    client: httpx.AsyncClient, admin_sql: psycopg.Connection
) -> None:
    files = {"file": ("r.png", b"\x89PNG\r\n\x1a\n" + uuid4().bytes, "image/png")}
    doc = (await client.post("/documents", files=files)).json()
    assert doc["status_label"] == "Received"
    jobs = _jobs(admin_sql, UUID(doc["id"]))
    assert len(jobs) == 1
    queue_name, task, status, lock, args, attempts = jobs[0]
    assert (queue_name, task, status, lock, attempts) == (
        "parse",
        "intake.parse",
        "todo",
        doc["id"],
        0,
    )
    # The tenant comes from the transaction, never from the caller.
    assert args == {"tenant_id": str(TENANT_A), "document_id": doc["id"], "generation": 1}


async def test_enqueue_rolls_back_with_its_transaction(
    sessions_for: SessionsFor, admin_sql: psycopg.Connection
) -> None:
    api = sessions_for("api")
    async with tenant_session(api, TENANT_A) as session:
        await session.begin()
        doc_id = (
            await session.execute(
                insert(documents).values(**_doc_values(TENANT_A)).returning(documents.c.id)
            )
        ).scalar_one()
        assert await enqueue(session, "parse", doc_id, 1) is not None
        await session.rollback()
    assert _jobs(admin_sql, doc_id) == []


async def test_enqueue_is_idempotent_while_the_job_waits(
    new_doc: Callable[..., Awaitable[UUID]],
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await new_doc()
    async with tenant_session(sessions_for("api"), TENANT_A) as session, session.begin():
        assert await enqueue(session, "parse", doc_id, 1) is None
    assert len(_jobs(admin_sql, doc_id)) == 1


async def test_enqueue_refuses_other_tenants_stale_generations_and_no_tenant(
    new_doc: Callable[..., Awaitable[UUID]], sessions_for: SessionsFor
) -> None:
    doc_id = await new_doc(TENANT_A)
    api = sessions_for("api")
    cases: list[tuple[UUID | None, str, int, str]] = [
        (TENANT_B, "parse", 1, "no document"),
        (TENANT_A, "parse", 2, "no document"),
        (None, "parse", 1, "no tenant set"),
    ]
    for tenant, stage, generation, message in cases:
        async with api() if tenant is None else tenant_session(api, tenant) as session:
            with pytest.raises(DBAPIError, match=message):
                async with session.begin():
                    await enqueue(session, stage, doc_id, generation)
    async with tenant_session(api, TENANT_A) as session, session.begin():
        with pytest.raises(ValueError, match="unknown stage"):
            await enqueue(session, "evil", doc_id, 1)
        with pytest.raises(DBAPIError, match="unknown stage"):
            await session.execute(text("SELECT intake_enqueue_stage('evil', :d, 1)"), {"d": doc_id})


async def test_api_and_importer_cannot_read_or_change_jobs(db: Db) -> None:
    for role in ("api", "importer"):
        with psycopg.connect(libpq_dsn(db.url(role)), autocommit=True) as conn:
            for sql in (
                "SELECT id FROM procrastinate_jobs LIMIT 1",
                "DELETE FROM procrastinate_jobs",
                "UPDATE procrastinate_jobs SET status = 'cancelled'",
                "SELECT procrastinate_defer_jobs_v2(ARRAY[]::procrastinate_job_to_defer_v2[])",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(sql)


# -- the stage runner -----------------------------------------------------------------------


async def test_success_moves_the_document_stores_artefacts_and_enqueues_the_next_stage(
    new_doc: Callable[..., Awaitable[UUID]],
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await new_doc()
    runner = StageRunner("parse", _ok, sessions_for("parse_driver"), NO_WAIT)
    assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    assert _doc(admin_sql, doc_id) == ("parsed", "ok", None, 1)
    assert _runs(admin_sql, doc_id) == [(1, "parse", 1, "succeeded", None)]
    kinds = admin_sql.execute(
        "SELECT kind, generation FROM artefacts WHERE document_id = %s", (doc_id,)
    ).fetchall()
    assert kinds == [("parsed_text", 1)]
    assert [j[0] for j in _jobs(admin_sql, doc_id)] == ["parse", "extract"]


async def test_transient_failure_retries_then_succeeds(
    new_doc: Callable[..., Awaitable[UUID]],
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await new_doc()
    calls = 0

    async def flaky(job: StageJob) -> StageResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError("parser slow")
        return _parsed(job)

    runner = StageRunner("parse", flaky, sessions_for("parse_driver"), NO_WAIT)
    with pytest.raises(TimeoutError):
        await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1)
    assert _doc(admin_sql, doc_id) == ("received", "retrying", "parse", 1)
    assert status_label("received", "retrying") == "Retrying"
    assert await runner.run(JobInfo(None, 2), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    assert _doc(admin_sql, doc_id) == ("parsed", "ok", None, 1)
    assert _runs(admin_sql, doc_id) == [
        (1, "parse", 1, "retrying", "TimeoutError"),
        (1, "parse", 2, "succeeded", None),
    ]


async def test_permanent_failure_and_exhausted_attempts_go_dead(
    new_doc: Callable[..., Awaitable[UUID]],
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    async def bad(job: StageJob) -> StageResult:
        raise PermanentError("not a receipt")

    async def slow(job: StageJob) -> StageResult:
        raise TimeoutError

    sessions = sessions_for("parse_driver")
    first = await new_doc()
    with pytest.raises(PermanentError):
        await StageRunner("parse", bad, sessions, NO_WAIT).run(JobInfo(None, 1), TENANT_A, first, 1)
    assert _doc(admin_sql, first) == ("received", "dead", "parse", 1)
    assert status_label("received", "dead") == "Failed"

    second = await new_doc()
    with pytest.raises(TimeoutError):
        await StageRunner("parse", slow, sessions, NO_WAIT).run(
            JobInfo(None, NO_WAIT.max_attempts), TENANT_A, second, 1
        )
    assert _doc(admin_sql, second) == ("received", "dead", "parse", 1)

    # A late job for a dead stage changes nothing: only a manual retry moves it.
    runner = StageRunner("parse", _ok, sessions, NO_WAIT)
    assert await runner.run(JobInfo(None, 1), TENANT_A, first, 1) is Outcome.SKIPPED
    assert _doc(admin_sql, first) == ("received", "dead", "parse", 1)


async def test_superseded_job_stores_nothing_even_when_it_fails_its_last_attempt(
    new_doc: Callable[..., Awaitable[UUID]],
    sessions_for: SessionsFor,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    async def reprocess(doc_id: UUID) -> None:
        async with client_for(api_settings()) as client:
            response = await client.post(
                f"/documents/{doc_id}/reprocess",
                json={"from_position": "received", "generation": 1},
            )
            assert response.status_code == 200, response.text
            assert response.json()["generation"] == 2

    sessions = sessions_for("parse_driver")
    doc_id = await new_doc()

    async def overtaken(job: StageJob) -> StageResult:
        await reprocess(job.document.id)  # an operator re-parses while this job works
        return _parsed(job)

    runner = StageRunner("parse", overtaken, sessions, NO_WAIT)
    assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUPERSEDED
    assert _doc(admin_sql, doc_id) == ("received", "ok", None, 2)
    assert admin_sql.execute(
        "SELECT count(*) FROM artefacts WHERE document_id = %s", (doc_id,)
    ).fetchone() == (0,)
    assert _runs(admin_sql, doc_id) == [(1, "parse", 1, "superseded", None)]

    other = await new_doc()

    async def overtaken_then_fails(job: StageJob) -> StageResult:
        await reprocess(job.document.id)
        raise TimeoutError

    runner = StageRunner("parse", overtaken_then_fails, sessions, NO_WAIT)
    last = JobInfo(None, NO_WAIT.max_attempts)
    assert await runner.run(last, TENANT_A, other, 1) is Outcome.SUPERSEDED
    # Not Failed: the new generation's parse is what counts.
    assert _doc(admin_sql, other) == ("received", "ok", None, 2)
    assert [j[4]["generation"] for j in _jobs(admin_sql, other)] == [1, 2]


async def test_duplicate_job_is_a_logged_success_that_changes_nothing(
    new_doc: Callable[..., Awaitable[UUID]],
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await new_doc()
    runner = StageRunner("parse", _ok, sessions_for("parse_driver"), NO_WAIT)
    assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.DUPLICATE
    assert len(_runs(admin_sql, doc_id)) == 1
    assert admin_sql.execute(
        "SELECT count(*) FROM artefacts WHERE document_id = %s", (doc_id,)
    ).fetchone() == (1,)


async def test_wrong_tenant_or_impossible_state_changes_nothing(
    new_doc: Callable[..., Awaitable[UUID]],
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await new_doc(TENANT_A)
    sessions = sessions_for("parse_driver")
    with pytest.raises(PermanentError, match="not visible"):
        await StageRunner("parse", _ok, sessions, NO_WAIT).run(
            JobInfo(None, 1), TENANT_B, doc_id, 1
        )
    # An extract job for a document that was never parsed.
    with pytest.raises(StageStateError):
        await StageRunner("extract", _ok, sessions_for("extract"), NO_WAIT).run(
            JobInfo(None, 1), TENANT_A, doc_id, 1
        )
    assert _doc(admin_sql, doc_id) == ("received", "ok", None, 1)
    assert _runs(admin_sql, doc_id) == []


async def test_a_stage_cannot_move_a_document_outside_its_transitions(
    new_doc: Callable[..., Awaitable[UUID]],
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    async def skips_ahead(job: StageJob) -> StageResult:
        return StageResult("accepted")

    doc_id = await new_doc()
    with pytest.raises(PermanentError, match="may not move"):
        await StageRunner("parse", skips_ahead, sessions_for("parse_driver"), NO_WAIT).run(
            JobInfo(None, 1), TENANT_A, doc_id, 1
        )
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)


async def test_re_extract_reads_the_current_parse_output(
    new_doc: Callable[..., Awaitable[UUID]],
    sessions_for: SessionsFor,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    """Follow-up 5: extract at generation 2 reads the parse artefact written at generation 1."""
    doc_id = await new_doc()
    await StageRunner("parse", _ok, sessions_for("parse_driver"), NO_WAIT).run(
        JobInfo(None, 1), TENANT_A, doc_id, 1
    )
    async with client_for(api_settings()) as client:
        response = await client.post(
            f"/documents/{doc_id}/reprocess", json={"from_position": "parsed", "generation": 1}
        )
        assert response.status_code == 200, response.text
    extract_sessions = sessions_for("extract")
    seen: list[int] = []

    async def extract(job: StageJob) -> StageResult:
        async with tenant_session(extract_sessions, job.document.tenant_id) as session:
            artefact = await current_artefact(session, job.document.id, "parsed_text")
        assert artefact is not None
        seen.append(artefact["generation"])
        return StageResult("extracted")

    runner = StageRunner("extract", extract, extract_sessions, NO_WAIT)
    assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 2) is Outcome.SUCCEEDED
    assert seen == [1]
    assert _doc(admin_sql, doc_id) == ("extracted", "ok", None, 2)
    assert [(j[0], j[4]["generation"]) for j in _jobs(admin_sql, doc_id)][-1] == ("validate", 2)


# -- operator actions -----------------------------------------------------------------------


async def test_retry_and_reprocess_are_guarded(
    new_doc: Callable[..., Awaitable[UUID]],
    sessions_for: SessionsFor,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    async def bad(job: StageJob) -> StageResult:
        raise PermanentError("x")

    doc_id = await new_doc()
    async with client_for(api_settings()) as client:
        # Nothing is dead yet; a never-parsed document has nothing to re-extract from.
        assert (
            await client.post(f"/documents/{doc_id}/retry", json={"generation": 1})
        ).status_code == 409
        response = await client.post(
            f"/documents/{doc_id}/reprocess", json={"from_position": "parsed", "generation": 1}
        )
        assert response.status_code == 409
        with pytest.raises(PermanentError):
            await StageRunner("parse", bad, sessions_for("parse_driver"), NO_WAIT).run(
                JobInfo(None, 1), TENANT_A, doc_id, 1
            )
        stale = await client.post(f"/documents/{doc_id}/retry", json={"generation": 2})
        assert stale.status_code == 409
        # The runner was called directly, so the first job is still waiting: retry's enqueue
        # hits the queueing lock, returns no job, and the retry is refused (follow-up 22).
        waiting = await client.post(f"/documents/{doc_id}/retry", json={"generation": 1})
        assert waiting.status_code == 409
        assert [j[2] for j in _jobs(admin_sql, doc_id)] == ["todo"]
        admin_sql.execute(
            "UPDATE procrastinate_jobs SET status = 'cancelled' WHERE args->>'document_id' = %s",
            (str(doc_id),),
        )
        retried = await client.post(f"/documents/{doc_id}/retry", json={"generation": 1})
        assert retried.status_code == 200
        assert (retried.json()["stage_status"], retried.json()["status_label"]) == (
            "ok",
            "Received",
        )
        assert [j[2] for j in _jobs(admin_sql, doc_id)] == ["cancelled", "todo"]
    async with client_for(api_settings(dev_tenant_id=TENANT_B)) as other:
        response = await other.post(f"/documents/{doc_id}/retry", json={"generation": 1})
        assert response.status_code == 404


# -- policy ---------------------------------------------------------------------------------


def test_retry_policy_full_jitter_and_classification() -> None:
    policy = RetryPolicy(max_attempts=4, base_s=2, cap_s=10, rng=random.Random(7))
    waits = [policy.wait_s(a) for a in (1, 2, 3, 4, 5, 6) for _ in range(200)]
    assert min(waits) >= 0
    assert max(policy.wait_s(1) for _ in range(500)) <= 2
    assert max(policy.wait_s(6) for _ in range(500)) <= 10  # capped
    assert len({round(w, 6) for w in waits}) > 1000  # jittered, not fixed steps
    assert policy.will_retry(TimeoutError(), 3)
    assert not policy.will_retry(TimeoutError(), 4)
    assert not policy.will_retry(PermanentError(), 1)


def test_screen_labels_follow_adr_0012() -> None:
    expected = {
        ("received", "ok"): "Received",
        ("parsed", "ok"): "Processing",
        ("validated", "ok"): "Processing",
        ("needs_review", "ok"): "Needs review",
        ("accepted", "ok"): "Accepted",
        ("rejected", "ok"): "Rejected",
        ("delivered", "ok"): "Delivered",
        ("parsed", "retrying"): "Retrying",
        ("parsed", "dead"): "Failed",
    }
    for (position, stage_status), label in expected.items():
        assert status_label(position, stage_status) == label


# -- the real worker, the sweeper and stalled jobs ------------------------------------------


def _purge_queue(admin: psycopg.Connection, name: str, keep: set[UUID]) -> None:
    """Other tests leave waiting jobs behind; a worker run should see only this test's."""
    admin.execute(
        "DELETE FROM procrastinate_jobs WHERE queue_name = %s AND status = 'todo'"
        " AND NOT (args->>'document_id' = ANY(%s))",
        (name, [str(k) for k in keep]),
    )


async def test_procrastinate_worker_runs_the_stage_and_schedules_retries(
    new_doc: Callable[..., Awaitable[UUID]],
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
) -> None:
    good, flaky = await new_doc(), await new_doc()
    _purge_queue(admin_sql, "parse", {good, flaky})

    async def work(job: StageJob) -> StageResult:
        if job.document.id == flaky:
            raise TimeoutError
        return _parsed(job)

    policy = RetryPolicy(max_attempts=3, base_s=600, cap_s=600, rng=random.Random(1))
    app = queue.create_app(libpq_dsn(db.url("parse_driver")))
    runner = StageRunner("parse", work, sessions_for("parse_driver"), policy)
    queue.register_stage(app, "parse", runner, policy)
    await asyncio.wait_for(queue.run_worker(app, ["parse"], wait=False), timeout=60)

    assert _doc(admin_sql, good) == ("parsed", "ok", None, 1)
    assert [j[2] for j in _jobs(admin_sql, good)] == ["succeeded", "todo"]  # extract waits
    assert _doc(admin_sql, flaky) == ("received", "retrying", "parse", 1)
    row = admin_sql.execute(
        "SELECT status::text, attempts, scheduled_at > now() FROM procrastinate_jobs"
        " WHERE args->>'document_id' = %s",
        (str(flaky),),
    ).fetchone()
    assert row == ("todo", 1, True)  # back in the queue, later, with one attempt used


async def test_sweeper_requeues_lost_jobs_while_attempts_remain(
    new_doc: Callable[..., Awaitable[UUID]],
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    lost_ok, lost_retrying, spent, stale_success, fresh = (
        await new_doc(TENANT_A),
        await new_doc(TENANT_B),
        await new_doc(),
        await new_doc(),
        await new_doc(),
    )
    for doc_id in (lost_ok, lost_retrying, spent):
        admin_sql.execute(
            "DELETE FROM procrastinate_jobs WHERE args->>'document_id' = %s", (str(doc_id),)
        )
    # A stale, fenced run marked the job succeeded while the newer run's failure left the
    # document retrying (re-review M-a): the job row says done, the document says not.
    admin_sql.execute(
        "UPDATE procrastinate_jobs SET status = 'succeeded' WHERE args->>'document_id' = %s",
        (str(stale_success),),
    )
    admin_sql.execute(
        "UPDATE documents SET stage_status = 'retrying', failed_stage = 'parse' WHERE id = ANY(%s)",
        ([lost_retrying, spent, stale_success],),
    )
    for doc_id, runs in ((lost_retrying, 1), (stale_success, 2), (spent, NO_WAIT.max_attempts)):
        tenant = TENANT_B if doc_id == lost_retrying else TENANT_A
        for attempt in range(1, runs + 1):
            admin_sql.execute(
                "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt,"
                " outcome, finished_at) VALUES (%s, %s, 1, 'parse', %s, 'retrying', now())",
                (tenant, doc_id, attempt),
            )
    admin_sql.execute(
        "UPDATE documents SET updated_at = now() - interval '1 hour' WHERE id = ANY(%s)",
        ([lost_ok, lost_retrying, spent, stale_success, fresh],),
    )
    report = await maintenance.sweep(
        sessions_for("maintenance"), grace_s=60, max_attempts=NO_WAIT.max_attempts
    )
    assert report.requeued >= 3 and report.marked_dead >= 1
    assert [j[2] for j in _jobs(admin_sql, lost_ok)] == ["todo"]
    assert [j[2] for j in _jobs(admin_sql, lost_retrying)] == ["todo"]
    assert [j[2] for j in _jobs(admin_sql, stale_success)] == ["succeeded", "todo"]
    assert _doc(admin_sql, spent) == ("received", "dead", "parse", 1)
    assert _jobs(admin_sql, spent) == []
    assert len(_jobs(admin_sql, fresh)) == 1  # its job exists: left alone


def test_sweep_decision() -> None:
    decide = maintenance.sweep_decision
    assert decide(None, 0, 5) == "requeue"
    assert decide("succeeded", 4, 5) == "requeue"
    assert decide(None, 5, 5) == "dead"
    for ended in ("failed", "cancelled", "aborted"):
        assert decide(ended, 0, 5) == "dead"


def _fake_stalled(admin: psycopg.Connection, doc_id: UUID, attempts: int) -> int:
    """Make the document's waiting job look taken by a worker that stopped heartbeating."""
    worker = admin.execute(
        "INSERT INTO procrastinate_workers (last_heartbeat) VALUES (now() - interval '1 hour')"
        " RETURNING id"
    ).fetchone()
    assert worker is not None
    row = admin.execute(
        "UPDATE procrastinate_jobs SET status = 'doing', worker_id = %s, attempts = %s"
        " WHERE args->>'document_id' = %s AND status = 'todo' RETURNING id",
        (worker[0], attempts, str(doc_id)),
    ).fetchone()
    assert row is not None
    return int(row[0])


async def test_stalled_jobs_retry_until_their_attempts_run_out(
    new_doc: Callable[..., Awaitable[UUID]],
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
) -> None:
    retried, exhausted = await new_doc(), await new_doc()
    retried_job = _fake_stalled(admin_sql, retried, attempts=0)
    exhausted_job = _fake_stalled(admin_sql, exhausted, attempts=NO_WAIT.max_attempts - 1)
    admin_sql.execute(
        "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt)"
        " VALUES (%s, %s, 1, 'parse', 1)",
        (TENANT_A, exhausted),
    )
    app = queue.create_app(libpq_dsn(db.url("maintenance")))
    async with app.open_async():
        handled = await maintenance.handle_stalled(
            app, sessions_for("maintenance"), NO_WAIT, seconds_since_heartbeat=60
        )
    assert handled >= 2
    status = dict(
        admin_sql.execute(
            "SELECT id, status::text FROM procrastinate_jobs WHERE id = ANY(%s)",
            ([retried_job, exhausted_job],),
        ).fetchall()
    )
    assert status == {retried_job: "todo", exhausted_job: "failed"}
    assert _doc(admin_sql, retried) == ("received", "ok", None, 1)
    assert _doc(admin_sql, exhausted) == ("received", "dead", "parse", 1)
    assert _runs(admin_sql, exhausted) == [(1, "parse", 1, "dead", "WorkerLost")]


def _maintenance_job(admin: psycopg.Connection, task: str, heartbeat_age: str) -> int:
    """A periodic maintenance job left `doing` by a worker whose last heartbeat is that old."""
    worker = admin.execute(
        "INSERT INTO procrastinate_workers (last_heartbeat) VALUES (now() - %s::interval)"
        " RETURNING id",
        (heartbeat_age,),
    ).fetchone()
    assert worker is not None
    row = admin.execute(
        "INSERT INTO procrastinate_jobs (queue_name, task_name, args, status, worker_id)"
        " VALUES ('maintenance', %s, '{\"timestamp\": 1}', 'doing', %s) RETURNING id",
        (task, worker[0]),
    ).fetchone()
    assert row is not None
    return int(row[0])


def _drop_maintenance_jobs(admin: psycopg.Connection, job_ids: list[int]) -> None:
    """Deletes the jobs `_maintenance_job` made and their workers."""
    workers = [
        row[0]
        for row in admin.execute(
            "DELETE FROM procrastinate_jobs WHERE id = ANY(%s) RETURNING worker_id", (job_ids,)
        ).fetchall()
    ]
    admin.execute("DELETE FROM procrastinate_workers WHERE id = ANY(%s)", (workers,))


async def test_a_dead_maintenance_workers_periodic_job_is_ended(
    sessions_for: SessionsFor, db: Db, admin_sql: psycopg.Connection
) -> None:
    """Follow-up 21: a periodic job whose maintenance worker died is ended as failed; one whose
    worker still heartbeats, and a job that isn't ours, are left alone."""
    dead = _maintenance_job(admin_sql, "intake.maintenance.sweep", "1 hour")
    alive = _maintenance_job(admin_sql, "intake.maintenance.cleanup", "0 seconds")
    foreign = _maintenance_job(admin_sql, "someone.else", "1 hour")
    try:
        app = queue.create_app(libpq_dsn(db.url("maintenance")))
        async with app.open_async():
            assert await queue.stalled_maintenance_jobs(app, 60) == [dead]
            handled = await maintenance.handle_stalled(
                app, sessions_for("maintenance"), NO_WAIT, seconds_since_heartbeat=60
            )
        assert handled >= 1
        status = dict(
            admin_sql.execute(
                "SELECT id, status::text FROM procrastinate_jobs WHERE id = ANY(%s)",
                ([dead, alive, foreign],),
            ).fetchall()
        )
        assert status == {dead: "failed", alive: "doing", foreign: "doing"}
    finally:
        # The `alive` worker stops heartbeating once this test ends: left behind, its job turns
        # stalled a few seconds later and the next test's `handle_stalled` counts it.
        _drop_maintenance_jobs(admin_sql, [dead, alive, foreign])


async def test_a_worker_killed_mid_job_is_retried_and_the_document_finishes_once(
    new_doc: Callable[..., Awaitable[UUID]],
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
    tmp_path: Path,
) -> None:
    """The ADR 0011 acceptance test, with a real process and a hard kill."""
    doc_id = await new_doc()
    _purge_queue(admin_sql, "parse", {doc_id})
    marker = tmp_path / "started"
    # This interpreter and a fixed test module; started once, so blocking Popen is fine.
    worker = subprocess.Popen(  # noqa: S603, ASYNC220
        [
            sys.executable,
            "-m",
            "tests.crash_worker",
            "in-work",
            db.url("parse_driver"),
            str(marker),
        ],
        cwd=API_DIR,
    )
    try:
        for _ in range(600):
            if marker.exists() or worker.poll() is not None:
                break
            await asyncio.sleep(0.1)
        assert marker.read_text(encoding="utf-8") == str(doc_id)
    finally:
        worker.kill()  # SIGKILL / TerminateProcess: no cleanup runs
        worker.wait(timeout=30)
    assert _doc(admin_sql, doc_id) == ("received", "ok", None, 1)
    assert [j[2] for j in _jobs(admin_sql, doc_id)] == ["doing"]

    await asyncio.sleep(2.5)  # let the dead worker's heartbeat go stale
    app = queue.create_app(libpq_dsn(db.url("maintenance")))
    async with app.open_async():
        assert (
            await maintenance.handle_stalled(
                app, sessions_for("maintenance"), NO_WAIT, seconds_since_heartbeat=2
            )
            == 1
        )

    worker_app = queue.create_app(libpq_dsn(db.url("parse_driver")))
    runner = StageRunner("parse", _ok, sessions_for("parse_driver"), NO_WAIT)
    queue.register_stage(worker_app, "parse", runner, NO_WAIT)
    await asyncio.wait_for(queue.run_worker(worker_app, ["parse"], wait=False), timeout=60)

    assert _doc(admin_sql, doc_id) == ("parsed", "ok", None, 1)
    assert _runs(admin_sql, doc_id) == [
        (1, "parse", 1, "retrying", "WorkerLost"),
        (1, "parse", 2, "succeeded", None),
    ]
    assert admin_sql.execute(
        "SELECT count(*) FROM artefacts WHERE document_id = %s", (doc_id,)
    ).fetchone() == (1,)
    assert [j[2] for j in _jobs(admin_sql, doc_id)] == ["succeeded", "todo"]


# -- review 1.3 regressions ---------------------------------------------------------------


async def test_a_callers_temp_table_cannot_stand_in_for_documents(
    db: Db, admin_sql: psycopg.Connection
) -> None:
    """H1: a SECURITY DEFINER function that searched `pg_temp` first ran the caller's tables with
    the owner's rights. Services can't create temporary tables at all, and even a role that can
    gets no further."""
    database = admin_sql.execute("SELECT current_database()").fetchone()
    assert database is not None
    fake = uuid4()
    with psycopg.connect(libpq_dsn(db.url("api"))) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("CREATE TEMP TABLE documents (id uuid)")
        conn.rollback()
    admin_sql.execute(f'GRANT TEMPORARY ON DATABASE "{database[0]}" TO api')
    try:
        with psycopg.connect(libpq_dsn(db.url("api"))) as conn:
            conn.execute("CREATE TEMP TABLE documents (id uuid, tenant_id uuid, generation int)")
            conn.execute("GRANT SELECT ON pg_temp.documents TO PUBLIC")
            conn.execute("INSERT INTO pg_temp.documents VALUES (%s, %s, 1)", (fake, TENANT_A))
            conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(TENANT_A),))
            with pytest.raises(psycopg.errors.NoDataFound):
                conn.execute("SELECT intake_enqueue_stage('parse', %s, 1)", (fake,))
            conn.rollback()
    finally:
        admin_sql.execute(f'REVOKE TEMPORARY ON DATABASE "{database[0]}" FROM api')
    assert _jobs(admin_sql, fake) == []


async def test_a_failure_in_the_finishing_transaction_is_recorded_and_never_swept_back(
    new_doc: Callable[..., Awaitable[UUID]],
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    """H2: a bad artefact fails the finishing transaction. That is recorded like any other
    failure, it is permanent (the same artefact fails again), and the sweeper leaves it dead."""

    async def bad_artefact(job: StageJob) -> StageResult:
        digest = uuid4().hex * 2
        return StageResult(
            "parsed",
            [NewArtefact("bogus_kind", "t", f"{job.document.tenant_id}/{digest}", digest, 1)],
        )

    doc_id = await new_doc()
    with pytest.raises(DBAPIError):
        await StageRunner("parse", bad_artefact, sessions_for("parse_driver"), NO_WAIT).run(
            JobInfo(None, 1), TENANT_A, doc_id, 1
        )
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)
    assert _runs(admin_sql, doc_id) == [(1, "parse", 1, "dead", "IntegrityError")]
    assert admin_sql.execute(
        "SELECT count(*) FROM artefacts WHERE document_id = %s", (doc_id,)
    ).fetchone() == (0,)
    assert not queue.is_transient(StageStateError("x"))


async def test_the_sweeper_kills_an_ok_stage_whose_job_already_failed(
    new_doc: Callable[..., Awaitable[UUID]],
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    """H2 / L10: a failure the stage never recorded (a crash between failing the job and marking
    the stage) must not restart the attempts."""
    doc_id = await new_doc()
    admin_sql.execute(
        "UPDATE procrastinate_jobs SET status = 'failed' WHERE args->>'document_id' = %s",
        (str(doc_id),),
    )
    admin_sql.execute(
        "UPDATE documents SET updated_at = now() - interval '1 hour' WHERE id = %s", (doc_id,)
    )
    await maintenance.sweep(sessions_for("maintenance"), grace_s=60)
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)
    assert [j[2] for j in _jobs(admin_sql, doc_id)] == ["failed"]


async def test_a_stale_run_of_a_job_run_twice_writes_nothing(
    new_doc: Callable[..., Awaitable[UUID]],
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    """M3: delivery is at least once. A stalled-but-alive first run finishes after the second
    run took over: the fence keeps it from writing."""
    doc_id = await new_doc()
    started, release = asyncio.Event(), asyncio.Event()

    async def work(job: StageJob) -> StageResult:
        if job.job.attempt == 1:
            started.set()
            await release.wait()
        return _parsed(job)

    runner = StageRunner("parse", work, sessions_for("parse_driver"), NO_WAIT)
    first = asyncio.create_task(runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1))
    await asyncio.wait_for(started.wait(), timeout=10)
    assert await runner.run(JobInfo(None, 2), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    release.set()
    assert await asyncio.wait_for(first, timeout=10) is Outcome.FENCED
    assert _runs(admin_sql, doc_id) == [
        (1, "parse", 1, "retrying", "WorkerLost"),
        (1, "parse", 2, "succeeded", None),
    ]
    assert admin_sql.execute(
        "SELECT count(*) FROM artefacts WHERE document_id = %s", (doc_id,)
    ).fetchone() == (1,)


async def test_maintenance_runs_its_periodic_jobs_and_cleanup_with_its_own_rights(
    new_doc: Callable[..., Awaitable[UUID]],
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
) -> None:
    """M4: the maintenance worker's schedule and cleanup, as the `maintenance` role."""
    from intake_api.worker import register_maintenance

    old = await new_doc()
    admin_sql.execute(
        "UPDATE procrastinate_jobs SET status = 'succeeded' WHERE args->>'document_id' = %s",
        (str(old),),
    )
    # Every event of the job (deferred, and the status change's) is older than the retention.
    admin_sql.execute(
        "UPDATE procrastinate_events SET at = now() - interval '30 days' WHERE job_id IN"
        " (SELECT id FROM procrastinate_jobs WHERE args->>'document_id' = %s)",
        (str(old),),
    )
    app = queue.create_app(libpq_dsn(db.url("maintenance")))
    register_maintenance(app, sessions_for("maintenance"), NO_WAIT)
    async with app.open_async():
        await maintenance.cleanup(app)
        # The periodic deferrer runs as the worker starts: it must be able to defer all three.
        worker = asyncio.create_task(
            app.run_worker_async(queues=["maintenance"], wait=True, delete_jobs="never")
        )
        try:
            for _ in range(100):
                deferred = admin_sql.execute(
                    "SELECT count(DISTINCT task_name) FROM procrastinate_periodic_defers"
                    " WHERE task_name LIKE 'intake.maintenance.%%'"
                ).fetchone()
                if deferred and deferred[0] >= 2:
                    break
                await asyncio.sleep(0.1)
        finally:
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
    assert _jobs(admin_sql, old) == []
    assert deferred is not None and deferred[0] >= 2
