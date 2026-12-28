"""The public-sample hold in SQL (follow-up 432) and held documents left waiting (431), against
the real Postgres: `intake_enqueue_stage` refuses extract for a held document, the importer's
retry no longer revives a held document dead at extract, a held document's deferred extract is
settled at `parsed` instead of waiting with no job, and migration 0029 settles the documents
0028 left waiting with no job."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from intake_api.dbadmin import libpq_dsn
from intake_api.importer import document_state, import_file, retry_dead
from intake_api.queue import Deferred, JobInfo
from intake_api.stages import Outcome, StageJob, StageResult, StageRunner, StageWork
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID, tenant_session
from tests.conftest import TENANT_A, SessionsFor
from tests.test_importer import MAX, StoreFor, _kill, _png, _waiting_jobs
from tests.test_importer_hold import _parse, _tasks
from tests.test_migrations import scratch  # noqa: F401
from tests.test_queue import NO_WAIT

pytestmark = pytest.mark.anyio
PUBLIC = PUBLIC_SAMPLES_TENANT_ID
_ENQUEUE = text("SELECT intake_enqueue_stage(:stage, :d, 1)")


def _drop_jobs(admin: psycopg.Connection, document_id: UUID) -> None:
    admin.execute(
        "DELETE FROM procrastinate_jobs WHERE args->>'document_id' = %s", (str(document_id),)
    )


def _state(admin: psycopg.Connection, document_id: UUID) -> tuple[str, str, str | None]:
    row = admin.execute(
        "SELECT position, stage_status, failed_stage FROM documents WHERE id = %s",
        (document_id,),
    ).fetchone()
    assert row is not None
    return (row[0], row[1], row[2])


async def _import(sessions_for: SessionsFor, store_for: StoreFor, *, extract: bool) -> UUID:
    doc = await import_file(
        sessions_for("importer"),
        store_for("importer"),
        _png(),
        "w.png",
        max_bytes=MAX,
        extract=extract,
    )
    assert doc.hold_at_parsed is not extract
    return doc.document_id


# -- 432: the hold in intake_enqueue_stage and the importer's retry ---------------------------


async def test_the_database_refuses_an_extract_job_for_a_held_document(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    """Negative: past `queue.enqueue`'s own check, the definer refuses it too, for every
    enqueuer; other stages of a held document, and extract of one not held, are queued."""
    held = await _import(sessions_for, store_for, extract=False)
    opted = await _import(sessions_for, store_for, extract=True)
    try:
        for role in ("importer", "parse_driver", "extract", "maintenance"):
            async with tenant_session(sessions_for(role), PUBLIC) as session:
                with pytest.raises(DBAPIError, match="held at parsed") as refused:
                    await session.execute(_ENQUEUE, {"stage": "extract", "d": held})
                assert getattr(refused.value.orig, "sqlstate", None) == "55000", role
        assert ("intake.extract", "todo") not in _tasks(admin_sql, held)
        driver = sessions_for("parse_driver")
        async with tenant_session(driver, PUBLIC) as session, session.begin():
            assert await session.scalar(_ENQUEUE, {"stage": "validate", "d": held})
            assert await session.scalar(_ENQUEUE, {"stage": "extract", "d": opted})
        assert ("intake.validate", "todo") in _tasks(admin_sql, held)
        assert ("intake.extract", "todo") in _tasks(admin_sql, opted)
    finally:
        for doc in (held, opted):  # leave no job for other tests' sweeps to see
            _drop_jobs(admin_sql, doc)


async def test_the_importer_retry_leaves_a_held_document_dead_at_extract(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    """Negative (follow-up 432): `intake-import --retry` of a held document dead at extract
    queues no extract job and leaves it dead, where the operator sees it; dead at parse it is
    retried as before."""
    sessions = sessions_for("importer")
    held = await _import(sessions_for, store_for, extract=False)
    admin_sql.execute("UPDATE documents SET position = 'parsed' WHERE id = %s", (held,))
    _kill(admin_sql, held, "extract")
    assert await retry_dead(sessions, held) is None
    assert _waiting_jobs(admin_sql, held) == []
    state = await document_state(sessions, held)
    assert state is not None
    assert (state.position, state.stage_status, state.hold_at_parsed) == ("parsed", "dead", True)

    at_parse = await _import(sessions_for, store_for, extract=False)
    _kill(admin_sql, at_parse, "parse")
    assert await retry_dead(sessions, at_parse) == "parse"
    assert _waiting_jobs(admin_sql, at_parse) == ["parse"]
    _drop_jobs(admin_sql, at_parse)


# -- 431: a held document's deferred extract ---------------------------------------------------


def _deferring(reason: str = "SpendCapReached") -> StageWork:
    async def work(job: StageJob) -> StageResult:
        raise Deferred(datetime.now(UTC) + timedelta(hours=1), reason)

    return work


def _extract_runs(admin: psycopg.Connection, document_id: UUID) -> list[tuple[str, str | None]]:
    rows = admin.execute(
        "SELECT outcome, error_class FROM stage_runs WHERE document_id = %s AND stage = 'extract'"
        " ORDER BY attempt",
        (document_id,),
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


@pytest.mark.parametrize("status", ["ok", "waiting", "retrying"])
async def test_a_held_documents_deferred_extract_settles_at_parsed(
    sessions_for: SessionsFor,
    store_for: StoreFor,
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
    status: str,
) -> None:
    """An extract job queued before the hold defers: the document is not left `waiting` with
    no job (the sweeper skips held documents at `parsed`); it is back at `parsed`, `ok`, and the
    run is recorded `deferred`."""
    held = await _import(sessions_for, store_for, extract=False)
    await _parse(sessions_for, held)
    _drop_jobs(admin_sql, held)
    if status != "ok":
        admin_sql.execute(
            "UPDATE documents SET stage_status = %s, failed_stage = 'extract' WHERE id = %s",
            (status, held),
        )
    runner = StageRunner("extract", _deferring(), sessions_for("extract"), NO_WAIT)
    with caplog.at_level("WARNING", logger="intake_api.stages"):
        outcome = await runner.run(JobInfo(None, 1), PUBLIC, held, 1)
    assert outcome is Outcome.DEFERRED
    assert _state(admin_sql, held) == ("parsed", "ok", None)
    assert _tasks(admin_sql, held) == []
    assert _extract_runs(admin_sql, held) == [("deferred", "SpendCapReached")]
    assert "not re-queued: the document is held at parsed" in caplog.text


async def test_a_document_not_held_still_waits_with_a_scheduled_job(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    """The control: `--extract` documents (and every other tenant's) defer as before."""
    opted = await _import(sessions_for, store_for, extract=True)
    await _parse(sessions_for, opted)
    _drop_jobs(admin_sql, opted)
    runner = StageRunner("extract", _deferring(), sessions_for("extract"), NO_WAIT)
    assert await runner.run(JobInfo(None, 1), PUBLIC, opted, 1) is Outcome.DEFERRED
    assert _state(admin_sql, opted) == ("parsed", "waiting", "extract")
    row = admin_sql.execute(
        "SELECT scheduled_at > now() FROM procrastinate_jobs WHERE args->>'document_id' = %s"
        " AND task_name = 'intake.extract' AND status = 'todo'",
        (str(opted),),
    ).fetchone()
    assert row == (True,)
    _drop_jobs(admin_sql, opted)


# -- 431: migration 0029 on a database 0028 left ----------------------------------------------


def _document(
    conn: psycopg.Connection,
    tenant: UUID,
    *,
    held: bool,
    position: str = "parsed",
    status: str = "waiting",
) -> UUID:
    digest = uuid4().hex * 2
    source = "dataset" if tenant == PUBLIC else "upload"
    row = conn.execute(
        "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes, sha256,"
        " object_key, position, stage_status, failed_stage, hold_at_parsed)"
        " VALUES (%s, %s, 'm.png', 'image/png', 10, %s, %s, %s, %s, %s, %s) RETURNING id",
        (
            tenant,
            source,
            digest,
            f"{tenant}/{digest}",
            position,
            status,
            None if status == "ok" else "extract",
            held,
        ),
    ).fetchone()
    assert row is not None
    return UUID(str(row[0]))


def _job(conn: psycopg.Connection, tenant: UUID, document_id: UUID, status: str) -> None:
    conn.execute(
        "INSERT INTO procrastinate_jobs (queue_name, task_name, lock, args, status, scheduled_at)"
        " VALUES ('extract', 'intake.extract', %s, jsonb_build_object('tenant_id', %s::text,"
        " 'document_id', %s::text, 'generation', 1), %s, now() + interval '1 hour')",
        (str(document_id), str(tenant), str(document_id), status),
    )


def test_migration_0029_settles_held_documents_left_waiting_with_no_job(
    scratch: tuple[Config, str],  # noqa: F811
) -> None:
    cfg, admin = scratch
    command.upgrade(cfg, "0028")
    with psycopg.connect(libpq_dsn(admin), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO tenants (id, slug, name) VALUES (%s, 'tenant-a', 'tenant-a')", (TENANT_A,)
        )
        no_job = _document(conn, PUBLIC, held=True)  # 0028 cancelled its deferred job
        retried = _document(conn, PUBLIC, held=True, status="ok")  # `--retry` after 0028 (432)
        _job(conn, PUBLIC, retried, "todo")
        deferred = _document(conn, PUBLIC, held=True)  # a retried job that deferred again
        _job(conn, PUBLIC, deferred, "todo")
        running = _document(conn, PUBLIC, held=True)
        _job(conn, PUBLIC, running, "doing")
        opted = _document(conn, PUBLIC, held=False)  # `--extract`: its deferral is live
        _job(conn, PUBLIC, opted, "todo")
        at_received = _document(conn, PUBLIC, held=True, position="received")
        other = _document(conn, TENANT_A, held=False)  # the sweeper's to requeue

        command.upgrade(cfg, "0029")

        def state(doc: UUID) -> tuple[str, str | None, list[str]]:
            row = conn.execute(
                "SELECT stage_status, failed_stage FROM documents WHERE id = %s", (doc,)
            ).fetchone()
            assert row is not None
            jobs = conn.execute(
                "SELECT status::text FROM procrastinate_jobs WHERE args->>'document_id' = %s",
                (str(doc),),
            ).fetchall()
            return (row[0], row[1], [j[0] for j in jobs])

        assert state(no_job) == ("ok", None, [])
        assert state(retried) == ("ok", None, ["cancelled"])
        assert state(deferred) == ("ok", None, ["cancelled"])
        assert state(running) == ("waiting", "extract", ["doing"])
        assert state(opted) == ("waiting", "extract", ["todo"])
        assert state(at_received) == ("waiting", "extract", [])
        assert state(other) == ("waiting", "extract", [])
        # RLS is forced on documents again after the upgrade.
        forced = conn.execute(
            "SELECT relforcerowsecurity FROM pg_class WHERE relname = 'documents'"
        ).fetchone()
        assert forced == (True,)

        def body(signature: str) -> str:
            row = conn.execute(
                "SELECT pg_get_functiondef(%s::regprocedure)", (signature,)
            ).fetchone()
            assert row is not None
            return str(row[0])

        enqueue = "intake_enqueue_stage(text, uuid, integer, timestamptz)"
        retry = "intake_retry_public_sample(uuid, integer)"
        assert "held at parsed" in body(enqueue) and "hold_at_parsed" in body(retry)
        # The downgrade restores both functions as 0009 and 0016 left them.
        command.downgrade(cfg, "0028")
        assert "hold_at_parsed" not in body(enqueue) + body(retry)
        assert "api does not act for public-samples" in body(enqueue)
