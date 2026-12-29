"""Follow-up 220, against the real Postgres and object store: the eval's page-image reader
(`intake_evals.adapters.ExtractRoleReader.read_pages`) reads, as `extract`, the `page_image`
artefacts of the parse generation that wrote a given parsed_text (by its sha256 and producer),
in page order, as the extract worker reads them, and refuses what the worker refuses.

Every document, artefact row and object here is made by the test."""

from collections.abc import Callable
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert

from intake_api.blobstore import ARTEFACTS, BlobCorruptError, S3BlobStore, blob_key, sha256_hex
from intake_api.importer import import_file
from intake_api.schema import artefacts
from intake_api.settings import Settings
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID, tenant_session
from intake_evals.adapters import ExtractRoleReader, ParseCacheError
from tests.conftest import Db, SessionsFor, service_settings

pytestmark = pytest.mark.anyio

MAX = 1024 * 1024
StoreFor = Callable[[str], S3BlobStore]
PRODUCER = "docling-test+src.0123456789ab"
OTHER = "docling-other+src.0123456789ab"
PNG = b"\x89PNG\r\n\x1a\n"


def _settings(db: Db, role: str) -> Settings:
    return service_settings(role, database_url=db.url(role))


async def _add(
    sessions_for: SessionsFor,
    store_for: StoreFor,
    document_id: UUID,
    generation: int,
    kind: str,
    data: bytes,
    producer: str = PRODUCER,
    page: int | None = None,
) -> str:
    """One parse artefact, stored as the parse driver stores it; returns its sha256."""
    sha = sha256_hex(data)
    key = blob_key(PUBLIC_SAMPLES_TENANT_ID, sha)
    content_type = "image/png" if kind == "page_image" else "text/plain; charset=utf-8"
    await store_for("parse_driver").put(ARTEFACTS, key, data, content_type)
    async with (
        tenant_session(sessions_for("parse_driver"), PUBLIC_SAMPLES_TENANT_ID) as session,
        session.begin(),
    ):
        await session.execute(
            insert(artefacts).values(
                tenant_id=PUBLIC_SAMPLES_TENANT_ID,
                document_id=document_id,
                generation=generation,
                kind=kind,
                producer=producer,
                page=page,
                object_key=key,
                sha256=sha,
                size_bytes=len(data),
                metadata={"parser": {"name": "docling"}},
            )
        )
    return sha


async def _document(sessions_for: SessionsFor, store_for: StoreFor) -> UUID:
    png = PNG + uuid4().bytes
    found = await import_file(
        sessions_for("importer"), store_for("importer"), png, "p.png", max_bytes=MAX
    )
    return found.document_id


async def test_the_pages_of_the_parse_that_wrote_the_text_in_page_order(
    db: Db, sessions_for: SessionsFor, store_for: StoreFor
) -> None:
    doc = await _document(sessions_for, store_for)
    text = await _add(sessions_for, store_for, doc, 1, "parsed_text", f"T {uuid4()}".encode())
    second, first = PNG + b"page 2 " + uuid4().bytes, PNG + b"page 1 " + uuid4().bytes
    await _add(sessions_for, store_for, doc, 1, "page_image", second, page=2)
    await _add(sessions_for, store_for, doc, 1, "page_image", first, page=1)
    # Another generation's page (a later re-parse with other text) is not this text's.
    await _add(sessions_for, store_for, doc, 2, "parsed_text", f"U {uuid4()}".encode())
    await _add(sessions_for, store_for, doc, 2, "page_image", PNG + uuid4().bytes, page=1)
    reader = ExtractRoleReader(_settings(db, "extract"))
    assert await reader.read_pages(doc, text, PRODUCER) == (first, second)


async def test_a_parse_with_no_page_image_gives_none(
    db: Db, sessions_for: SessionsFor, store_for: StoreFor
) -> None:
    doc = await _document(sessions_for, store_for)
    text = await _add(sessions_for, store_for, doc, 1, "parsed_text", f"T {uuid4()}".encode())
    reader = ExtractRoleReader(_settings(db, "extract"))
    assert await reader.read_pages(doc, text, PRODUCER) == ()


async def test_text_of_another_producer_or_not_in_the_database_is_refused(
    db: Db, sessions_for: SessionsFor, store_for: StoreFor
) -> None:
    """Negative: the pages are found only through the exact text and producer cached."""
    doc = await _document(sessions_for, store_for)
    text = await _add(sessions_for, store_for, doc, 1, "parsed_text", f"T {uuid4()}".encode())
    reader = ExtractRoleReader(_settings(db, "extract"))
    with pytest.raises(ParseCacheError, match="not in this database"):
        await reader.read_pages(doc, text, OTHER)
    with pytest.raises(ParseCacheError, match="not in this database"):
        await reader.read_pages(doc, "0" * 64, PRODUCER)
    with pytest.raises(ParseCacheError, match="not in this database"):
        await reader.read_pages(uuid4(), text, PRODUCER)


async def test_a_generation_with_two_producers_is_refused(
    db: Db, sessions_for: SessionsFor, store_for: StoreFor
) -> None:
    """Negative (as the worker, follow-up 43): pages by another producer are never mixed in."""
    doc = await _document(sessions_for, store_for)
    text = await _add(sessions_for, store_for, doc, 1, "parsed_text", f"T {uuid4()}".encode())
    await _add(sessions_for, store_for, doc, 1, "page_image", PNG + uuid4().bytes, OTHER, page=1)
    reader = ExtractRoleReader(_settings(db, "extract"))
    with pytest.raises(ParseCacheError, match="more than one parse producer"):
        await reader.read_pages(doc, text, PRODUCER)


async def test_a_page_object_that_does_not_match_its_row_is_refused(
    db: Db, sessions_for: SessionsFor, store_for: StoreFor
) -> None:
    """Negative: an object whose bytes are not its key's hash is never returned (the store's
    own check refuses it before the reader's check against the row, as for the worker)."""
    doc = await _document(sessions_for, store_for)
    text = await _add(sessions_for, store_for, doc, 1, "parsed_text", f"T {uuid4()}".encode())
    page = PNG + uuid4().bytes
    sha = await _add(sessions_for, store_for, doc, 1, "page_image", page, page=1)
    key = blob_key(PUBLIC_SAMPLES_TENANT_ID, sha)
    await store_for("parse_driver").put(ARTEFACTS, key, PNG + b"swapped", "image/png")
    reader = ExtractRoleReader(_settings(db, "extract"))
    with pytest.raises(BlobCorruptError, match="does not match its key"):
        await reader.read_pages(doc, text, PRODUCER)
