"""Follow-ups 301 and 141 for page images, against real Postgres and the object store: the image
is streamed from the store, never read whole; the store holds a corrupt object's last chunk back,
so its bytes are never all relayed; an over-cap object ends the stream; and a row naming an
object key other than its tenant's and hash's is never read, though the object it names is
stored and matches its hash.

Every tenant, document, artefact row and object here is made by the test."""

import json
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy import literal

import intake_api.page_images as page_images
from intake_api.blobstore import (
    ARTEFACTS,
    BlobCorruptError,
    BlobNotFoundError,
    BlobTooLargeError,
    S3BlobStore,
    blob_key,
    sha256_hex,
)
from intake_api.page_images import PNG_SIGNATURE
from intake_api.schema import artefacts
from tests.conftest import ClientFor, api_settings, parse_row

pytestmark = pytest.mark.anyio

NewTenant = Callable[[], UUID]
StoreFor = Callable[[str], S3BlobStore]


def _document(sql: psycopg.Connection, tenant: UUID) -> UUID:
    digest = uuid4().hex * 2
    row = sql.execute(
        "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes, sha256,"
        " object_key, position) VALUES"
        " (%s, 'upload', 'r.png', 'image/png', 10, %s, %s, 'needs_review') RETURNING id",
        (tenant, digest, f"{tenant}/{digest}"),
    ).fetchone()
    assert row is not None
    return UUID(str(row[0]))


def _row(sql: psycopg.Connection, tenant: UUID, doc: UUID, digest: str, size: int) -> None:
    parse_row(sql, tenant, doc)
    sql.execute(
        "INSERT INTO artefacts (tenant_id, document_id, generation, kind, producer, page,"
        " object_key, sha256, size_bytes, metadata)"
        " VALUES (%s, %s, 1, 'page_image', 'test-parser-1', 1, %s, %s, %s, %s)",
        (tenant, doc, blob_key(tenant, digest), digest, size, json.dumps({})),
    )


async def _chunks(store: S3BlobStore, key: str, **kwargs: Any) -> tuple[list[bytes], Exception]:
    """The chunks a stream handed on before it ended, and the error it ended with."""
    got: list[bytes] = []
    try:
        async for chunk in store.stream(ARTEFACTS, key, **kwargs):
            got.append(chunk)
    except Exception as exc:
        return got, exc
    raise AssertionError("the stream ended without an error")


async def test_the_store_streams_an_object_in_bounded_chunks(store_for: StoreFor) -> None:
    store = store_for("parse_driver")
    data = PNG_SIGNATURE + uuid4().bytes * 20
    key = blob_key(uuid4(), sha256_hex(data))
    await store.put(ARTEFACTS, key, data, "image/png")
    reader = store_for("api")
    chunks = [c async for c in reader.stream(ARTEFACTS, key, max_bytes=len(data), chunk_bytes=50)]
    assert b"".join(chunks) == data
    assert len(chunks) > 1 and max(len(c) for c in chunks) <= 50


async def test_a_corrupt_object_never_reaches_its_last_chunk(store_for: StoreFor) -> None:
    """Negative: bytes stored under another hash's key end the stream with BlobCorruptError
    before the last chunk is handed on."""
    data = PNG_SIGNATURE + uuid4().bytes * 20
    key = blob_key(uuid4(), sha256_hex(b"other bytes " + data))
    await store_for("parse_driver").put(ARTEFACTS, key, data, "image/png")
    got, error = await _chunks(store_for("api"), key, max_bytes=len(data), chunk_bytes=50)
    assert isinstance(error, BlobCorruptError)
    assert len(b"".join(got)) < len(data)


async def test_an_object_over_the_cap_ends_the_stream(store_for: StoreFor) -> None:
    data = PNG_SIGNATURE + uuid4().bytes * 20
    key = blob_key(uuid4(), sha256_hex(data))
    await store_for("parse_driver").put(ARTEFACTS, key, data, "image/png")
    got, error = await _chunks(store_for("api"), key, max_bytes=100, chunk_bytes=50)
    assert isinstance(error, BlobTooLargeError)
    assert len(b"".join(got)) <= 100
    missing, gone = await _chunks(
        store_for("api"), blob_key(uuid4(), "0" * 64), max_bytes=100, chunk_bytes=50
    )
    assert missing == [] and isinstance(gone, BlobNotFoundError)


async def test_the_page_image_is_streamed_and_never_read_whole(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    data = PNG_SIGNATURE + uuid4().bytes * 40
    digest = sha256_hex(data)
    await store_for("parse_driver").put(ARTEFACTS, blob_key(tenant, digest), data, "image/png")
    _row(admin_sql, tenant, doc, digest, len(data))

    async def whole_read_refused(self: S3BlobStore, bucket: str, key: str) -> bytes:
        raise AssertionError("the page image was read whole")

    monkeypatch.setattr(S3BlobStore, "get", whole_read_refused)
    monkeypatch.setattr(page_images, "STREAM_CHUNK_BYTES", 64)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        response = await client.get(f"/documents/{doc}/pages/1/image")
    assert response.status_code == 200, response.text
    assert response.content == data
    # The headers of the whole-object answer, kept.
    assert response.headers["content-type"] == "image/png"
    assert response.headers["cache-control"] == "private, max-age=300"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-disposition"] == "inline"
    assert response.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert response.headers["etag"] == f'"{digest}"'


async def test_a_corrupt_page_image_is_cut_off_before_its_last_chunk(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Negative: the PNG signature passes, the answer starts, and the hash check at the end
    fails: the response is never completed, so the client never holds the whole object."""
    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    data = PNG_SIGNATURE + uuid4().bytes * 40
    digest = sha256_hex(b"not these bytes " + data)  # the row's and key's hash: not the bytes'
    await store_for("parse_driver").put(ARTEFACTS, blob_key(tenant, digest), data, "image/png")
    _row(admin_sql, tenant, doc, digest, len(data))
    monkeypatch.setattr(page_images, "STREAM_CHUNK_BYTES", 64)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        with pytest.raises(Exception) as raised:
            await client.get(f"/documents/{doc}/pages/1/image")
    assert _has(raised.value, BlobCorruptError)


async def test_a_corrupt_page_image_in_one_chunk_is_a_502_with_no_bytes(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
) -> None:
    """Negative: an object that fits in the first chunk is checked whole before the answer
    starts, so a mismatch is still a JSON 502."""
    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    data = PNG_SIGNATURE + uuid4().bytes
    digest = sha256_hex(b"not these bytes " + data)
    await store_for("parse_driver").put(ARTEFACTS, blob_key(tenant, digest), data, "image/png")
    _row(admin_sql, tenant, doc, digest, len(data))
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        response = await client.get(f"/documents/{doc}/pages/1/image")
    assert response.status_code == 502
    assert data not in response.content
    assert response.headers["content-type"] == "application/json"


async def test_a_row_naming_another_tenants_object_is_never_read(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Follow-up 141, negative: migration 0018's CHECK keeps such a row out of the database, so
    the query here reports another tenant's key for the caller's own row (as a bug or a CHECK
    dropped by hand would). The other tenant's object is stored and matches its hash; the
    route refuses before any read."""
    mine, theirs = new_tenant(), new_tenant()
    doc = _document(admin_sql, mine)
    data = PNG_SIGNATURE + uuid4().bytes
    digest = sha256_hex(data)
    store = store_for("parse_driver")
    await store.put(ARTEFACTS, blob_key(mine, digest), data, "image/png")
    secret = PNG_SIGNATURE + uuid4().bytes
    their_key = blob_key(theirs, sha256_hex(secret))
    await store.put(ARTEFACTS, their_key, secret, "image/png")
    _row(admin_sql, mine, doc, digest, len(data))

    original = page_images._page_images

    def naming_their_key(parsed: dict[str, Any]) -> Any:
        query = original(parsed)
        columns = [c for c in artefacts.c if c.name != "object_key"]
        return query.with_only_columns(*columns, literal(their_key).label("object_key"))

    reads: list[str] = []
    real_stream = S3BlobStore.stream

    def counting_stream(self: S3BlobStore, bucket: str, key: str, **kwargs: Any) -> Any:
        reads.append(key)
        return real_stream(self, bucket, key, **kwargs)

    monkeypatch.setattr(page_images, "_page_images", naming_their_key)
    monkeypatch.setattr(S3BlobStore, "stream", counting_stream)
    async with client_for(api_settings(dev_tenant_id=mine)) as client:
        response = await client.get(f"/documents/{doc}/pages/1/image")
    assert response.status_code == 502
    assert secret not in response.content
    assert reads == []


def _has(error: BaseException, kind: type[BaseException]) -> bool:
    """Whether `error` is `kind`, or a group or chain holding one."""
    if isinstance(error, kind):
        return True
    if isinstance(error, BaseExceptionGroup):
        return any(_has(e, kind) for e in error.exceptions)
    cause = error.__cause__ or error.__context__
    return cause is not None and _has(cause, kind)
