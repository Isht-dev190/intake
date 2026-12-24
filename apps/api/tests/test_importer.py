"""The dataset importer (ADR 0017) and the eval's extract-role reader, against the real
Postgres and object store: documents land in `public-samples` as the `importer` role, flagged
as public samples by the schema, deduplicated by content, with their parse job; nobody else
sees them; the data guard (ADR 0004) treats them as public."""

import asyncio
from collections.abc import Callable
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import insert, select
from sqlalchemy.exc import DBAPIError

from intake_api.blobstore import ARTEFACTS, UPLOADS, S3BlobStore, blob_key, sha256_hex
from intake_api.importer import ImportRefusedError, document_state, import_file
from intake_api.providers import DataGuardRefusal, FakeProvider, ProviderRouter, fake_config
from intake_api.schema import artefacts, documents
from intake_api.settings import Settings
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID, tenant_session
from intake_evals.adapters import ExtractRoleReader, ImporterPipeline, ParseCacheError
from tests.conftest import TENANT_A, Db, SessionsFor, service_settings

# Marked here as well as by conftest: anyio must see the marker before parametrize runs.
pytestmark = pytest.mark.anyio

MAX = 1024 * 1024
StoreFor = Callable[[str], S3BlobStore]


def _png() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + uuid4().bytes


def _settings(db: Db, role: str) -> Settings:
    return service_settings(role, database_url=db.url(role))


def _count(admin: psycopg.Connection, sha256: str) -> int:
    row = admin.execute("SELECT count(*) FROM documents WHERE sha256 = %s", (sha256,)).fetchone()
    assert row is not None
    return int(row[0])


def _parse_jobs(admin: psycopg.Connection, document_id: UUID) -> list[tuple[str, str]]:
    rows = admin.execute(
        "SELECT queue_name, args->>'tenant_id' FROM procrastinate_jobs"
        " WHERE args->>'document_id' = %s",
        (str(document_id),),
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


def _tenant_a_document(admin: psycopg.Connection) -> UUID:
    row = admin.execute(
        "SELECT id FROM documents WHERE tenant_id = %s ORDER BY created_at LIMIT 1", (TENANT_A,)
    ).fetchone()
    assert row is not None
    return UUID(str(row[0]))


async def test_import_creates_a_public_sample_with_its_parse_job(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    data = _png()
    result = await import_file(
        sessions_for("importer"), store_for("importer"), data, "dir/cord-0001.png", max_bytes=MAX
    )
    assert result.created and result.generation == 1 and result.sha256 == sha256_hex(data)
    row = admin_sql.execute(
        "SELECT tenant_id, is_public_sample, source, filename, content_type, object_key, position"
        " FROM documents WHERE id = %s",
        (result.document_id,),
    ).fetchone()
    assert row == (
        PUBLIC_SAMPLES_TENANT_ID,
        True,
        "dataset",
        "cord-0001.png",
        "image/png",
        blob_key(PUBLIC_SAMPLES_TENANT_ID, result.sha256),
        "received",
    )
    # The parse driver finds the upload under the public-samples key.
    assert await store_for("parse_driver").get(UPLOADS, row[5]) == data
    # One parse job, for public-samples, created in the same transaction.
    assert _parse_jobs(admin_sql, result.document_id) == [("parse", str(PUBLIC_SAMPLES_TENANT_ID))]
    state = await document_state(sessions_for("importer"), result.document_id)
    assert state is not None
    assert (state.position, state.stage_status, state.is_public_sample) == (
        "received",
        "ok",
        True,
    )


async def test_reimporting_the_same_bytes_returns_the_existing_document(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    sessions, store, data = sessions_for("importer"), store_for("importer"), _png()
    first = await import_file(sessions, store, data, "a.png", max_bytes=MAX)
    again = await import_file(sessions, store, data, "renamed.png", max_bytes=MAX)
    assert (again.created, again.document_id) == (False, first.document_id)
    assert _count(admin_sql, first.sha256) == 1
    assert len(_parse_jobs(admin_sql, first.document_id)) == 1  # nothing queued again


async def test_concurrent_imports_of_the_same_bytes_create_one_document(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    data = _png()
    results = await asyncio.gather(
        *(
            import_file(
                sessions_for("importer"), store_for("importer"), data, "c.png", max_bytes=MAX
            )
            for _ in range(3)
        )
    )
    assert sorted(r.created for r in results) == [False, False, True]
    assert len({r.document_id for r in results}) == 1
    assert _count(admin_sql, sha256_hex(data)) == 1


@pytest.mark.parametrize(
    ("content", "match"),
    [(b"", "empty"), (b"%PDF" + b"x" * MAX, "cap"), (b"GIF89a not accepted", "accepted type")],
    ids=["empty", "too-large", "gif"],
)
async def test_refused_files_store_nothing(
    sessions_for: SessionsFor,
    store_for: StoreFor,
    admin_sql: psycopg.Connection,
    content: bytes,
    match: str,
) -> None:
    with pytest.raises(ImportRefusedError, match=match):
        await import_file(
            sessions_for("importer"), store_for("importer"), content, "x.bin", max_bytes=MAX
        )
    assert _count(admin_sql, sha256_hex(content)) == 0


async def test_importer_cannot_create_a_document_in_another_tenant(
    sessions_for: SessionsFor,
) -> None:
    async with tenant_session(sessions_for("importer"), PUBLIC_SAMPLES_TENANT_ID) as session:
        with pytest.raises(DBAPIError, match="row-level security"):
            async with session.begin():
                await session.execute(
                    insert(documents).values(
                        tenant_id=TENANT_A,
                        source="dataset",
                        filename="x.png",
                        content_type="image/png",
                        size_bytes=1,
                        sha256="1" * 64,
                        object_key="k",
                    )
                )


async def test_other_tenants_cannot_see_public_samples(
    sessions_for: SessionsFor, store_for: StoreFor, client: httpx.AsyncClient
) -> None:
    result = await import_file(
        sessions_for("importer"), store_for("importer"), _png(), "p.png", max_bytes=MAX
    )
    # The API's own tenant (tenant A in tests, local-dev in development) doesn't see it...
    async with tenant_session(sessions_for("api"), TENANT_A) as session:
        found = await session.execute(
            select(documents.c.id).where(documents.c.id == result.document_id)
        )
        assert found.one_or_none() is None
    # ... and neither does the HTTP API: another tenant's document is a 404.
    assert (await client.get(f"/documents/{result.document_id}")).status_code == 404
    # The importer, for its part, finds nothing outside public-samples.
    assert await document_state(sessions_for("importer"), uuid4()) is None


async def test_data_guard_accepts_imported_documents_and_refuses_private_ones(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    """Unit level, no model call: the flag the extract stage passes to the router comes from
    the database, so an imported document may use a provider that allows human review."""
    result = await import_file(
        sessions_for("importer"), store_for("importer"), _png(), "g.png", max_bytes=MAX
    )
    imported = await document_state(sessions_for("importer"), result.document_id)
    assert imported is not None and imported.is_public_sample
    router = ProviderRouter([FakeProvider(fake_config("gemini", allows_human_review=True), [])])
    assert router.choose(is_public_sample=imported.is_public_sample).config.name == "gemini"

    private_id = _tenant_a_document(admin_sql)
    async with tenant_session(sessions_for("api"), TENANT_A) as session:
        private = (
            await session.execute(
                select(documents.c.is_public_sample).where(documents.c.id == private_id)
            )
        ).scalar_one()
    assert private is False
    with pytest.raises(DataGuardRefusal):
        router.choose(is_public_sample=private)
    with pytest.raises(DataGuardRefusal):
        router.choose(is_public_sample=private, preferred="gemini")


async def _add_parsed_text(
    sessions_for: SessionsFor,
    store_for: StoreFor,
    tenant_id: UUID,
    document_id: UUID,
    text: str,
    *,
    recorded_sha256: str | None = None,
) -> None:
    """A parsed_text artefact as the parse driver stores one: the object with its keys, the row
    as its role."""
    data = text.encode("utf-8")
    key = blob_key(tenant_id, sha256_hex(data))
    await store_for("parse_driver").put(ARTEFACTS, key, data, "text/plain; charset=utf-8")
    async with (
        tenant_session(sessions_for("parse_driver"), tenant_id) as session,
        session.begin(),
    ):
        await session.execute(
            insert(artefacts).values(
                tenant_id=tenant_id,
                document_id=document_id,
                generation=1,
                kind="parsed_text",
                producer="docling-test",
                object_key=key,
                sha256=recorded_sha256 or sha256_hex(data),
                size_bytes=len(data),
                metadata={"parser": {"name": "docling", "ocr": "tesseract-test"}},
            )
        )


async def test_extract_role_reader_reads_public_samples_only(
    db: Db, sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    reader = ExtractRoleReader(_settings(db, "extract"))
    sessions, store = sessions_for("importer"), store_for("importer")

    public = await import_file(sessions, store, _png(), "r.png", max_bytes=MAX)
    text = f"TOTAL 30.000 {uuid4()}"
    await _add_parsed_text(
        sessions_for, store_for, PUBLIC_SAMPLES_TENANT_ID, public.document_id, text
    )
    stored = await reader.read(public.document_id)
    assert (stored.text, stored.producer) == (text, "docling-test")
    assert stored.sha256 == sha256_hex(text.encode())
    assert stored.parser["ocr"] == "tesseract-test"

    # A document of another tenant (with its own parsed text) is not found, never read.
    private_id = _tenant_a_document(admin_sql)
    await _add_parsed_text(sessions_for, store_for, TENANT_A, private_id, f"private {uuid4()}")
    with pytest.raises(ParseCacheError, match="no parsed_text in public-samples"):
        await reader.read(private_id)

    # A row whose recorded hash doesn't match the stored bytes is refused.
    tampered = await import_file(sessions, store, _png(), "t.png", max_bytes=MAX)
    await _add_parsed_text(
        sessions_for,
        store_for,
        PUBLIC_SAMPLES_TENANT_ID,
        tampered.document_id,
        f"TOTAL 1.000 {uuid4()}",
        recorded_sha256="0" * 64,
    )
    with pytest.raises(ParseCacheError, match="does not match its hash"):
        await reader.read(tampered.document_id)


def test_importer_pipeline_imports_and_polls_in_process(
    db: Db, admin_sql: psycopg.Connection
) -> None:
    """The eval's path, synchronously, on its own event loop (no running loop here)."""
    pipeline = ImporterPipeline(settings=_settings(db, "importer"))
    try:
        data = _png()
        submitted = pipeline.submit("cord-v2-dev-0001.png", data)
        assert submitted.created and submitted.sha256 == sha256_hex(data)
        assert pipeline.state(submitted.document_id) == ("received", "ok")
        assert pipeline.submit("again.png", data).created is False
        # A document outside public-samples is refused, never followed.
        with pytest.raises(ParseCacheError, match="not a public-samples document"):
            pipeline.state(_tenant_a_document(admin_sql))
    finally:
        pipeline.close()
    pipeline.close()  # idempotent
