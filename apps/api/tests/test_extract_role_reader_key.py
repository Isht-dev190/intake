"""Follow-up 141, the eval's last reader: `ExtractRoleReader.read` (intake_evals.adapters) reads a
public-samples document's parsed_text only if the row's object key is `{tenant_id}/{sha256}` of
that row, against the real Postgres and object store.

Migration 0018's CHECK keeps a row naming another key out of the database, so the negative test
has the row query report another tenant's key (as a bug or a CHECK dropped by hand would). That
object is stored, the extract role's own store client would serve it, and its bytes match the
hash the row reports: only the key check stands between the reader and it.

Every tenant, document, artefact row and object here is made by the test."""

from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

import intake_api.stages as stages
from intake_api.blobstore import ARTEFACTS, S3BlobStore, blob_key, sha256_hex
from intake_api.importer import import_file
from intake_api.schema import artefacts
from intake_api.settings import Settings
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID, tenant_session
from intake_evals.adapters import ExtractRoleReader, ParseCacheError
from tests.conftest import Db, SessionsFor, service_settings

pytestmark = pytest.mark.anyio

MAX = 1024 * 1024
StoreFor = Callable[[str], S3BlobStore]
NewTenant = Callable[[], UUID]


def _settings(db: Db, role: str) -> Settings:
    return service_settings(role, database_url=db.url(role))


async def _public_document_with_text(
    sessions_for: SessionsFor, store_for: StoreFor, text: str
) -> UUID:
    """A public-samples document and its parsed_text, stored as the importer and the parse driver
    store them."""
    png = b"\x89PNG\r\n\x1a\n" + uuid4().bytes
    imported = await import_file(
        sessions_for("importer"), store_for("importer"), png, "r.png", max_bytes=MAX
    )
    data = text.encode("utf-8")
    key = blob_key(PUBLIC_SAMPLES_TENANT_ID, sha256_hex(data))
    await store_for("parse_driver").put(ARTEFACTS, key, data, "text/plain; charset=utf-8")
    async with (
        tenant_session(sessions_for("parse_driver"), PUBLIC_SAMPLES_TENANT_ID) as session,
        session.begin(),
    ):
        await session.execute(
            insert(artefacts).values(
                tenant_id=PUBLIC_SAMPLES_TENANT_ID,
                document_id=imported.document_id,
                generation=1,
                kind="parsed_text",
                producer="docling-test",
                object_key=key,
                sha256=sha256_hex(data),
                size_bytes=len(data),
                metadata={"parser": {"name": "docling", "ocr": "tesseract-test"}},
            )
        )
    return imported.document_id


async def test_reader_reads_a_row_whose_key_is_its_own(
    db: Db, sessions_for: SessionsFor, store_for: StoreFor
) -> None:
    """The control: a row whose key is its tenant's and hash's is read."""
    text = f"TOTAL 12.500 {uuid4()}"
    document_id = await _public_document_with_text(sessions_for, store_for, text)
    stored = await ExtractRoleReader(_settings(db, "extract")).read(document_id)
    assert stored.text == text


async def test_a_row_naming_another_tenants_object_is_never_read(
    db: Db,
    sessions_for: SessionsFor,
    store_for: StoreFor,
    new_tenant: NewTenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document_id = await _public_document_with_text(sessions_for, store_for, f"TOTAL {uuid4()}")
    theirs = new_tenant()
    secret = f"private receipt {uuid4()}".encode()
    their_key = blob_key(theirs, sha256_hex(secret))
    await store_for("parse_driver").put(ARTEFACTS, their_key, secret, "text/plain; charset=utf-8")
    # The store would serve it to the extract role's keys: the check, not the store, refuses.
    assert await store_for("extract").get(ARTEFACTS, their_key) == secret

    original = stages.current_artefact

    async def naming_their_key(
        session: AsyncSession, doc: UUID, kind: str, producer: str | None = None
    ) -> dict[str, Any] | None:
        row = await original(session, doc, kind, producer)
        assert row is not None
        # Their key, and the hash of the bytes stored there: the hash check alone would pass.
        return {**row, "object_key": their_key, "sha256": sha256_hex(secret)}

    reads: list[str] = []
    real_get = S3BlobStore.get

    async def counting_get(self: S3BlobStore, bucket: str, key: str, **kwargs: Any) -> bytes:
        reads.append(key)
        return await real_get(self, bucket, key, **kwargs)

    monkeypatch.setattr(stages, "current_artefact", naming_their_key)
    monkeypatch.setattr(S3BlobStore, "get", counting_get)
    with pytest.raises(ParseCacheError, match="object key is not its tenant's") as refused:
        await ExtractRoleReader(_settings(db, "extract")).read(document_id)
    assert reads == []
    assert secret.decode() not in str(refused.value)
