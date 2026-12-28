"""The importer's re-parse (follow-ups 144, 327), against the real Postgres and object store:
bytes imported before go back to `received` as a new generation of their document, with a new
parse job, so the parser running now reads them, and no second document of the same bytes is
made; plain imports still deduplicate; the eval reads a pinned parser's artefact only."""

from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from intake_api.blobstore import ARTEFACTS, UPLOADS, S3BlobStore, blob_key, sha256_hex
from intake_api.importer import ImportRefusedError, import_file, open_importer
from intake_api.queue import JobInfo
from intake_api.stages import NewArtefact, Outcome, StageJob, StageResult, StageRunner, StageWork
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID, tenant_session
from intake_evals.adapters import ExtractRoleReader, ImporterPipeline, ParseCacheError
from tests.conftest import TENANT_A, Db, SessionsFor
from tests.test_importer import (
    MAX,
    StoreFor,
    _add_parsed_text,
    _count,
    _label,
    _png,
    _settings,
    _tenant_a_document,
)
from tests.test_queue import NO_WAIT

pytestmark = pytest.mark.anyio

LABEL = "cord-v2@" + "a1b2c3d4" * 5


def _row(admin: psycopg.Connection, document_id: object) -> tuple[object, ...]:
    row = admin.execute(
        "SELECT tenant_id, is_public_sample, source, object_key, position, generation"
        " FROM documents WHERE id = %s",
        (document_id,),
    ).fetchone()
    assert row is not None
    return tuple(row)


def _jobs(admin: psycopg.Connection, document_id: UUID) -> list[tuple[str, int, str]]:
    rows = admin.execute(
        "SELECT task_name, (args->>'generation')::integer, status::text FROM procrastinate_jobs"
        " WHERE args->>'document_id' = %s ORDER BY id",
        (str(document_id),),
    ).fetchall()
    return [(r[0], r[1], r[2]) for r in rows]


async def test_a_reparse_sends_the_document_back_at_a_new_generation_with_its_parse_job(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    sessions, store, data = sessions_for("importer"), store_for("importer"), _png()
    first = await import_file(sessions, store, data, "a.png", max_bytes=MAX, label=LABEL)
    again = await import_file(
        sessions, store, data, "a.png", max_bytes=MAX, label="other@1", reparse=True
    )
    assert (again.created, again.reparsed, again.document_id) == (True, True, first.document_id)
    assert again.sha256 == first.sha256 and again.generation == 2
    # No second document of the same bytes (follow-up 327).
    assert _count(admin_sql, first.sha256) == 1
    key = blob_key(PUBLIC_SAMPLES_TENANT_ID, first.sha256)
    assert _row(admin_sql, first.document_id) == (
        PUBLIC_SAMPLES_TENANT_ID,
        True,
        "dataset",
        key,
        "received",
        2,
    )
    assert await store_for("parse_driver").get(UPLOADS, key) == data
    # The first generation's parse job, still waiting, is cancelled; the new one waits.
    assert _jobs(admin_sql, first.document_id) == [
        ("intake.parse", 1, "cancelled"),
        ("intake.parse", 2, "todo"),
    ]
    assert _label(admin_sql, first.document_id) == LABEL  # the first import's label stays

    # A plain re-import still deduplicates, to the same document, and queues nothing.
    plain = await import_file(sessions, store, data, "a.png", max_bytes=MAX)
    assert (plain.created, plain.reparsed, plain.document_id) == (False, False, first.document_id)
    assert plain.generation == 2
    assert len(_jobs(admin_sql, first.document_id)) == 2


def _parse_storing(store: S3BlobStore, text: str) -> StageWork:
    """A parse that stores `text` as the parse driver does: the object, then its artefact."""

    async def work(job: StageJob) -> StageResult:
        data = text.encode("utf-8")
        digest = sha256_hex(data)
        key = blob_key(job.document.tenant_id, digest)
        await store.put(ARTEFACTS, key, data, "text/plain; charset=utf-8")
        artefact = NewArtefact("parsed_text", "docling-test", key, digest, len(data))
        return StageResult("parsed", [artefact])

    return work


async def test_a_reparse_of_a_parsed_document_keeps_its_old_artefact_and_reads_the_new_one(
    db: Db, sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    sessions, store, data = sessions_for("importer"), store_for("importer"), _png()
    doc = await import_file(sessions, store, data, "b.png", max_bytes=MAX)
    driver, public = sessions_for("parse_driver"), PUBLIC_SAMPLES_TENANT_ID
    old_text, new_text = f"OLD {uuid4()}", f"NEW {uuid4()}"
    first = StageRunner(
        "parse", _parse_storing(store_for("parse_driver"), old_text), driver, NO_WAIT
    )
    assert await first.run(JobInfo(None, 1), public, doc.document_id, 1) is Outcome.SUCCEEDED
    assert _row(admin_sql, doc.document_id)[4:] == ("parsed", 1)

    again = await import_file(sessions, store, data, "b.png", max_bytes=MAX, reparse=True)
    assert (again.document_id, again.generation) == (doc.document_id, 2)
    assert _row(admin_sql, doc.document_id)[4:] == ("received", 2)
    # A stale job of the old generation does nothing now.
    assert await first.run(JobInfo(None, 1), public, doc.document_id, 1) is Outcome.SUPERSEDED
    second = StageRunner(
        "parse", _parse_storing(store_for("parse_driver"), new_text), driver, NO_WAIT
    )
    assert await second.run(JobInfo(None, 1), public, doc.document_id, 2) is Outcome.SUCCEEDED
    generations = admin_sql.execute(
        "SELECT generation FROM artefacts WHERE document_id = %s ORDER BY generation",
        (doc.document_id,),
    ).fetchall()
    assert [g[0] for g in generations] == [1, 2]  # the old parse is kept, never deleted
    # The eval's reader takes the new generation's text.
    reader = ExtractRoleReader(_settings(db, "extract"))
    assert (await reader.read(doc.document_id)).text == new_text
    assert (await reader.read(doc.document_id, "docling-test")).text == new_text


async def test_a_reparse_closes_an_older_generations_open_review_task(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    sessions, store, data = sessions_for("importer"), store_for("importer"), _png()
    doc = await import_file(sessions, store, data, "t.png", max_bytes=MAX)
    task = _open_task(admin_sql, doc.document_id)
    await import_file(sessions, store, data, "t.png", max_bytes=MAX, reparse=True)
    row = admin_sql.execute(
        "SELECT status, reason, decided_at IS NOT NULL FROM review_tasks WHERE id = %s", (task,)
    ).fetchone()
    assert row == ("superseded", "superseded by reprocess", True)


def _open_task(sql: psycopg.Connection, doc: UUID) -> UUID:
    """An open review task at generation 1, with the runs and result it hangs on."""
    tenant = PUBLIC_SAMPLES_TENANT_ID

    def one(query: str, args: tuple[object, ...]) -> UUID:
        row = sql.execute(query, args).fetchone()
        assert row is not None
        return UUID(str(row[0]))

    extract = one(
        "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt, outcome,"
        " finished_at) VALUES (%s, %s, 1, 'extract', 1, 'succeeded', now()) RETURNING id",
        (tenant, doc),
    )
    call = one(
        "INSERT INTO extraction_runs (tenant_id, document_id, generation, stage_run_id, provider,"
        " model_requested, model_served, input_mode, thinking, prompt_hash, schema_version,"
        " pipeline_version, output, outcome, latency_ms, cost_usd) VALUES (%s, %s, 1, %s,"
        " 'fake', 'fake-model:1', 'fake-model:1', 'text', false, %s, 'receipt-v2', 'test',"
        " '{}', 'valid', 1, 0) RETURNING id",
        (tenant, doc, extract, "a" * 64),
    )
    check = one(
        "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt, outcome,"
        " finished_at) VALUES (%s, %s, 1, 'validate', 1, 'succeeded', now()) RETURNING id",
        (tenant, doc),
    )
    result = one(
        "INSERT INTO validation_results (tenant_id, document_id, generation, stage_run_id,"
        " extraction_run_id, rules_version, decision, verdict) VALUES (%s, %s, 1, %s, %s,"
        " 'rules-test', 'needs_review', '{}') RETURNING id",
        (tenant, doc, check, call),
    )
    return one(
        "INSERT INTO review_tasks (tenant_id, document_id, generation, stage_run_id,"
        " validation_result_id) VALUES (%s, %s, 1, %s, %s) RETURNING id",
        (tenant, doc, check, result),
    )


async def test_a_reparse_takes_the_newest_of_older_duplicates(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    """A database re-parsed before migration 0028 can hold the same bytes twice: the re-parse
    takes the newest (the one the export lists), a plain import still returns the oldest."""
    sessions, store, data = sessions_for("importer"), store_for("importer"), _png()
    oldest = await import_file(sessions, store, data, "d.png", max_bytes=MAX)
    row = admin_sql.execute(
        "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes, sha256,"
        " object_key, hold_at_parsed, created_at) SELECT tenant_id, source, filename,"
        " content_type, size_bytes, sha256, object_key, true, created_at + interval '1 second'"
        " FROM documents WHERE id = %s RETURNING id",
        (oldest.document_id,),
    ).fetchone()
    assert row is not None
    newest = UUID(str(row[0]))
    again = await import_file(sessions, store, data, "d.png", max_bytes=MAX, reparse=True)
    assert (again.document_id, again.generation) == (newest, 2)
    assert _row(admin_sql, oldest.document_id)[4:] == ("received", 1)
    plain = await import_file(sessions, store, data, "d.png", max_bytes=MAX)
    assert plain.document_id == oldest.document_id
    assert _count(admin_sql, oldest.sha256) == 2


async def test_a_reparse_of_new_bytes_is_an_import(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    data = _png()
    result = await import_file(
        sessions_for("importer"), store_for("importer"), data, "n.png", max_bytes=MAX, reparse=True
    )
    assert (result.created, result.reparsed) == (True, False)
    assert _count(admin_sql, result.sha256) == 1
    assert _jobs(admin_sql, result.document_id) == [("intake.parse", 1, "todo")]


async def test_a_reparse_refuses_what_an_import_refuses(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    sessions, store = sessions_for("importer"), store_for("importer")
    with pytest.raises(ImportRefusedError, match="dataset label"):
        await import_file(
            sessions, store, _png(), "x.png", max_bytes=MAX, label="bad label", reparse=True
        )
    with pytest.raises(ImportRefusedError, match="not an accepted type"):
        await import_file(sessions, store, b"plain text", "x.txt", max_bytes=MAX, reparse=True)


_REPARSE = text("SELECT intake_reparse_public_sample(:d, :g, false)")


async def test_the_reparse_function_reaches_no_other_tenant_role_or_generation(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    sessions = sessions_for("importer")
    doc = await import_file(sessions, store_for("importer"), _png(), "f.png", max_bytes=MAX)
    # A stale generation changes nothing.
    async with tenant_session(sessions, PUBLIC_SAMPLES_TENANT_ID) as session, session.begin():
        assert await session.scalar(_REPARSE, {"d": doc.document_id, "g": 7}) is None
    assert _row(admin_sql, doc.document_id)[4:] == ("received", 1)
    # The importer with another tenant set: refused, even for that tenant's own document.
    other = _tenant_a_document(admin_sql)
    with pytest.raises(DBAPIError, match="only public-samples"):
        async with tenant_session(sessions, TENANT_A) as session, session.begin():
            await session.scalar(_REPARSE, {"d": other, "g": 1})
    # No other role may call it.
    for role in ("api", "parse_driver", "extract", "maintenance"):
        with pytest.raises(DBAPIError, match="permission denied"):
            async with (
                tenant_session(sessions_for(role), PUBLIC_SAMPLES_TENANT_ID) as session,
                session.begin(),
            ):
                await session.scalar(_REPARSE, {"d": doc.document_id, "g": 1})
    assert _row(admin_sql, doc.document_id)[4:] == ("received", 1)
    assert _row(admin_sql, other)[5] == 1


async def test_the_reader_reads_only_the_pinned_parsers_artefact(
    db: Db, sessions_for: SessionsFor, store_for: StoreFor
) -> None:
    """The eval's guard against an older parser's text: asked for one producer, the reader
    never falls back to another one's artefact."""
    sessions, store = sessions_for("importer"), store_for("importer")
    doc = await import_file(sessions, store, _png(), "p.png", max_bytes=MAX)
    old = f"OLD TOTAL {uuid4()}"
    await _add_parsed_text(
        sessions_for,
        store_for,
        PUBLIC_SAMPLES_TENANT_ID,
        doc.document_id,
        old,
        producer="docling-old",
    )
    reader = ExtractRoleReader(_settings(db, "extract"))
    with pytest.raises(ParseCacheError, match="no parsed_text by docling-new in public-samples"):
        await reader.read(doc.document_id, "docling-new")
    assert (await reader.read(doc.document_id, "docling-old")).text == old
    assert (await reader.read(doc.document_id)).producer == "docling-old"


async def test_the_importer_exposes_the_reparse(db: Db, admin_sql: psycopg.Connection) -> None:
    async with open_importer(_settings(db, "importer")) as importer:
        data = _png()
        first = await importer.import_file(data, "a.png", LABEL)
        again = await importer.reparse_file(data, "a.png", LABEL)
        state = await importer.state(first.document_id)
    assert again.created and again.document_id == first.document_id
    assert state is not None and (state.generation, state.hold_at_parsed) == (2, True)
    assert _count(admin_sql, first.sha256) == 1


def test_the_eval_pipeline_reparses_in_process(db: Db, admin_sql: psycopg.Connection) -> None:
    """`ParseCache` re-parses on a miss over an image imported before: the re-parse answers
    `created`, and the document waits at `received` for the new parse."""
    pipeline = ImporterPipeline(settings=_settings(db, "importer"))
    try:
        data = _png()
        first = pipeline.submit("cord-v2-dev-0001.png", data)
        assert pipeline.submit("cord-v2-dev-0001.png", data).created is False
        again = pipeline.reparse("cord-v2-dev-0001.png", data)
        assert again.created and again.document_id == first.document_id
        assert pipeline.state(again.document_id) == ("received", "ok")
        assert _count(admin_sql, first.sha256) == 1
    finally:
        pipeline.close()
