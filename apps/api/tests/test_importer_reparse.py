"""The importer's re-parse (follow-up 144), against the real Postgres and object store: bytes
imported before go in again as a new public-samples document with its own parse job, so the
parser running now reads them; plain imports still deduplicate; the eval reads a pinned
parser's artefact only. The old documents are kept (follow-up 327)."""

from uuid import uuid4

import psycopg
import pytest

from intake_api.blobstore import UPLOADS, blob_key
from intake_api.importer import ImportRefusedError, import_file, open_importer
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID
from intake_evals.adapters import ExtractRoleReader, ImporterPipeline, ParseCacheError
from tests.conftest import Db, SessionsFor
from tests.test_importer import (
    MAX,
    StoreFor,
    _add_parsed_text,
    _count,
    _label,
    _parse_jobs,
    _png,
    _settings,
)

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


async def test_a_reparse_of_imported_bytes_is_a_new_document_with_its_own_parse_job(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    sessions, store, data = sessions_for("importer"), store_for("importer"), _png()
    first = await import_file(sessions, store, data, "a.png", max_bytes=MAX, label=LABEL)
    again = await import_file(
        sessions, store, data, "a.png", max_bytes=MAX, label=LABEL, reparse=True
    )
    assert again.created and again.document_id != first.document_id
    assert again.sha256 == first.sha256 and again.generation == 1
    assert _count(admin_sql, first.sha256) == 2
    key = blob_key(PUBLIC_SAMPLES_TENANT_ID, first.sha256)
    # In public-samples (the importer has no tenant argument), on the same stored bytes.
    assert _row(admin_sql, again.document_id) == (
        PUBLIC_SAMPLES_TENANT_ID,
        True,
        "dataset",
        key,
        "received",
        1,
    )
    assert await store_for("parse_driver").get(UPLOADS, key) == data
    tenant = str(PUBLIC_SAMPLES_TENANT_ID)
    assert _parse_jobs(admin_sql, again.document_id) == [("parse", tenant)]
    # The old document is untouched: its one job, its label, its place.
    assert _parse_jobs(admin_sql, first.document_id) == [("parse", tenant)]
    assert _label(admin_sql, first.document_id) == _label(admin_sql, again.document_id) == LABEL
    assert _row(admin_sql, first.document_id)[4:] == ("received", 1)

    # A plain re-import still deduplicates, to the oldest document.
    plain = await import_file(sessions, store, data, "a.png", max_bytes=MAX)
    assert (plain.created, plain.document_id) == (False, first.document_id)
    assert _count(admin_sql, first.sha256) == 2


async def test_a_reparse_of_new_bytes_is_an_import(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    data = _png()
    result = await import_file(
        sessions_for("importer"), store_for("importer"), data, "n.png", max_bytes=MAX, reparse=True
    )
    assert result.created and _count(admin_sql, result.sha256) == 1
    assert _parse_jobs(admin_sql, result.document_id) == [("parse", str(PUBLIC_SAMPLES_TENANT_ID))]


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
    assert again.created and again.document_id != first.document_id
    assert _count(admin_sql, first.sha256) == 2


def test_the_eval_pipeline_reparses_in_process(db: Db, admin_sql: psycopg.Connection) -> None:
    pipeline = ImporterPipeline(settings=_settings(db, "importer"))
    try:
        data = _png()
        first = pipeline.submit("cord-v2-dev-0001.png", data)
        assert pipeline.submit("cord-v2-dev-0001.png", data).created is False
        again = pipeline.reparse("cord-v2-dev-0001.png", data)
        assert again.created and again.document_id != first.document_id
        assert pipeline.state(again.document_id) == ("received", "ok")
        assert _count(admin_sql, first.sha256) == 2
    finally:
        pipeline.close()
