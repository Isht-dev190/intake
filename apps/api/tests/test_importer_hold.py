"""Public samples are held at `parsed` unless the import asks for extraction (follow-up 64),
against the real Postgres: an imported document's parse queues no extract job, so an extract
worker in a model mode makes no model call on it; `extract=True` (`intake-import --extract`) is
the opt-in, recorded on the row; the sweeper leaves a held document alone; only a public
sample can be held; migration 0028 holds the dataset documents already there."""

from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from intake_api import importer, maintenance, queue
from intake_api.dbadmin import libpq_dsn
from intake_api.importer import import_file
from intake_api.queue import JobInfo
from intake_api.stages import Outcome, StageRunner
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID, tenant_session
from tests.conftest import TENANT_A, SessionsFor
from tests.test_importer import MAX, StoreFor, _png, _tenant_a_document
from tests.test_migrations import scratch  # noqa: F401
from tests.test_queue import NO_WAIT, _ok

pytestmark = pytest.mark.anyio
PUBLIC = PUBLIC_SAMPLES_TENANT_ID


def _tasks(admin: psycopg.Connection, document_id: UUID) -> list[tuple[str, str]]:
    rows = admin.execute(
        "SELECT task_name, status::text FROM procrastinate_jobs"
        " WHERE args->>'document_id' = %s ORDER BY id",
        (str(document_id),),
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


def _held(admin: psycopg.Connection, document_id: UUID) -> bool:
    row = admin.execute(
        "SELECT hold_at_parsed FROM documents WHERE id = %s", (document_id,)
    ).fetchone()
    assert row is not None
    return bool(row[0])


async def _parse(sessions_for: SessionsFor, document_id: UUID, generation: int = 1) -> None:
    runner = StageRunner("parse", _ok, sessions_for("parse_driver"), NO_WAIT)
    outcome = await runner.run(JobInfo(None, 1), PUBLIC, document_id, generation)
    assert outcome is Outcome.SUCCEEDED


async def test_an_imported_document_stops_at_parsed_with_no_extract_job(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    doc = await import_file(
        sessions_for("importer"), store_for("importer"), _png(), "h.png", max_bytes=MAX
    )
    assert doc.hold_at_parsed and _held(admin_sql, doc.document_id)
    await _parse(sessions_for, doc.document_id)
    # Only the import's own parse job (the runner was called directly, so it stays queued).
    assert _tasks(admin_sql, doc.document_id) == [("intake.parse", "todo")]
    row = admin_sql.execute(
        "SELECT position, stage_status FROM documents WHERE id = %s", (doc.document_id,)
    ).fetchone()
    assert row == ("parsed", "ok")


async def test_the_opt_in_queues_extract_after_parse(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    doc = await import_file(
        sessions_for("importer"),
        store_for("importer"),
        _png(),
        "o.png",
        max_bytes=MAX,
        extract=True,
    )
    assert not doc.hold_at_parsed and not _held(admin_sql, doc.document_id)
    await _parse(sessions_for, doc.document_id)
    assert _tasks(admin_sql, doc.document_id) == [
        ("intake.parse", "todo"),
        ("intake.extract", "todo"),
    ]


async def test_a_reparse_records_the_choice_again(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    """A held document is released by `--reparse --extract`, and a plain re-parse holds an
    opted-in one again; a plain re-import changes neither."""
    sessions, store, data = sessions_for("importer"), store_for("importer"), _png()
    doc = await import_file(sessions, store, data, "r.png", max_bytes=MAX)
    plain = await import_file(sessions, store, data, "r.png", max_bytes=MAX, extract=True)
    assert (plain.created, plain.hold_at_parsed) == (False, True)
    assert _held(admin_sql, doc.document_id)

    released = await import_file(
        sessions, store, data, "r.png", max_bytes=MAX, reparse=True, extract=True
    )
    assert (released.generation, released.hold_at_parsed) == (2, False)
    await _parse(sessions_for, doc.document_id, 2)
    assert ("intake.extract", "todo") in _tasks(admin_sql, doc.document_id)

    held = await import_file(sessions, store, data, "r.png", max_bytes=MAX, reparse=True)
    assert (held.generation, held.hold_at_parsed) == (3, True)
    # The second generation's extract job, still waiting, is cancelled with the re-parse.
    extract_jobs = [t for t in _tasks(admin_sql, doc.document_id) if t[0] == "intake.extract"]
    assert extract_jobs == [("intake.extract", "cancelled")]
    await _parse(sessions_for, doc.document_id, 3)
    extract_jobs = [t for t in _tasks(admin_sql, doc.document_id) if t[0] == "intake.extract"]
    assert extract_jobs == [("intake.extract", "cancelled")]


async def test_enqueue_refuses_extract_for_a_held_document_only(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    sessions, store = sessions_for("importer"), store_for("importer")
    held = await import_file(sessions, store, _png(), "q.png", max_bytes=MAX)
    admin_sql.execute("UPDATE documents SET position = 'parsed' WHERE id = %s", (held.document_id,))
    driver = sessions_for("parse_driver")
    async with tenant_session(driver, PUBLIC) as session, session.begin():
        assert await queue.enqueue(session, "extract", held.document_id, 1) is None
        # Other stages of a held document are queued as usual.
        assert await queue.enqueue(session, "validate", held.document_id, 1) is not None
    assert ("intake.extract", "todo") not in _tasks(admin_sql, held.document_id)
    # Another tenant's document is never held: its extract is queued.
    digest = uuid4().hex * 2
    row = admin_sql.execute(
        "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes, sha256,"
        " object_key, position) VALUES (%s, 'upload', 'u.png', 'image/png', 10, %s, %s,"
        " 'parsed') RETURNING id",
        (TENANT_A, digest, f"{TENANT_A}/{digest}"),
    ).fetchone()
    assert row is not None
    async with tenant_session(driver, TENANT_A) as session, session.begin():
        assert await queue.enqueue(session, "extract", row[0], 1) is not None
    for doc in (held.document_id, row[0]):  # leave no job for other tests' sweeps to see
        admin_sql.execute(
            "DELETE FROM procrastinate_jobs WHERE args->>'document_id' = %s", (str(doc),)
        )


async def test_the_sweeper_leaves_a_held_document_at_parsed(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    sessions, store = sessions_for("importer"), store_for("importer")
    held = await import_file(sessions, store, _png(), "s.png", max_bytes=MAX)
    opted = await import_file(sessions, store, _png(), "t.png", max_bytes=MAX, extract=True)
    for doc in (held, opted):
        admin_sql.execute(
            "DELETE FROM procrastinate_jobs WHERE args->>'document_id' = %s",
            (str(doc.document_id),),
        )
        admin_sql.execute(
            "UPDATE documents SET position = 'parsed', updated_at = now() - interval '1 hour'"
            " WHERE id = %s",
            (doc.document_id,),
        )
    await maintenance.sweep(sessions_for("maintenance"), grace_s=60)
    assert _tasks(admin_sql, held.document_id) == []
    assert _tasks(admin_sql, opted.document_id) == [("intake.extract", "todo")]
    row = admin_sql.execute(
        "SELECT position, stage_status FROM documents WHERE id = %s", (held.document_id,)
    ).fetchone()
    assert row == ("parsed", "ok")


def test_only_a_public_sample_can_be_held(admin_sql: psycopg.Connection) -> None:
    other = _tenant_a_document(admin_sql)
    with pytest.raises(psycopg.errors.CheckViolation, match="documents_hold_only_public_samples"):
        admin_sql.execute("UPDATE documents SET hold_at_parsed = true WHERE id = %s", (other,))


def test_the_cli_opt_in_needs_files(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["intake-import", "--extract", "--retry", str(TENANT_A)])
    with pytest.raises(SystemExit) as stopped:
        importer.main()
    assert stopped.value.code == 2


def test_migration_0028_holds_the_dataset_documents_already_there(
    scratch: tuple[Config, str],  # noqa: F811
) -> None:
    """At the revision before 0028, a public-samples dataset document with a waiting extract
    job, and another tenant's document with one: the upgrade holds the first and cancels its
    job, and leaves the other tenant's document and job as they were."""
    cfg, admin = scratch
    before = ScriptDirectory.from_config(cfg).get_revision("0028").down_revision
    assert isinstance(before, str)
    command.upgrade(cfg, before)
    with psycopg.connect(libpq_dsn(admin), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO tenants (id, slug, name) VALUES (%s, 'tenant-a', 'tenant-a')", (TENANT_A,)
        )
        docs = {}
        for tenant, source in ((PUBLIC, "dataset"), (TENANT_A, "upload")):
            digest = (str(tenant).replace("-", "") * 2)[:64]
            row = conn.execute(
                "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes,"
                " sha256, object_key, position) VALUES (%s, %s, 'm.png', 'image/png', 10, %s,"
                " %s, 'parsed') RETURNING id",
                (tenant, source, digest, f"{tenant}/{digest}"),
            ).fetchone()
            assert row is not None
            docs[tenant] = row[0]
            conn.execute(
                "INSERT INTO procrastinate_jobs (queue_name, task_name, lock, args, status)"
                " VALUES ('extract', 'intake.extract', %s, jsonb_build_object("
                "'tenant_id', %s::text, 'document_id', %s::text, 'generation', 1), 'todo')",
                (str(row[0]), str(tenant), str(row[0])),
            )
        command.upgrade(cfg, "0028")
        rows = {
            r[0]: (r[1], r[2])
            for r in conn.execute(
                "SELECT d.id, d.hold_at_parsed, j.status::text FROM documents d"
                " JOIN procrastinate_jobs j ON j.args->>'document_id' = d.id::text"
            ).fetchall()
        }
        assert rows == {docs[PUBLIC]: (True, "cancelled"), docs[TENANT_A]: (False, "todo")}
