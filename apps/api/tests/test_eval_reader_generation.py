"""Follow-up 430, against the real Postgres and object store: since a re-parse puts a new
generation on the same public-samples document (follow-up 327), the eval's text reader
(`intake_evals.adapters.ExtractRoleReader`) reads only the document's current generation, so an
older generation's artefact by a pinned producer never stands in for the parse just run.

Every document, artefact row and object here is made by the test."""

import re
from collections.abc import Callable
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert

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
PINNED = "docling-pinned+src.0123456789ab"
OTHER = "docling-other+src.0123456789ab"


def _settings(db: Db, role: str) -> Settings:
    return service_settings(role, database_url=db.url(role))


async def _add_text(
    sessions_for: SessionsFor,
    store_for: StoreFor,
    document_id: UUID,
    generation: int,
    text: str,
    producer: str,
) -> None:
    """A parsed_text artefact of one generation, stored as the parse driver stores one."""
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
                document_id=document_id,
                generation=generation,
                kind="parsed_text",
                producer=producer,
                object_key=key,
                sha256=sha256_hex(data),
                size_bytes=len(data),
                metadata={"parser": {"name": "docling", "ocr": "tesseract-test"}},
            )
        )


async def test_an_older_generations_pinned_parse_is_never_read_for_the_current_one(
    db: Db, sessions_for: SessionsFor, store_for: StoreFor
) -> None:
    sessions, store = sessions_for("importer"), store_for("importer")
    png = b"\x89PNG\r\n\x1a\n" + uuid4().bytes
    first = await import_file(sessions, store, png, "g.png", max_bytes=MAX)
    assert first.generation == 1
    old = f"OLD TOTAL 10.000 {uuid4()}"
    await _add_text(sessions_for, store_for, first.document_id, 1, old, PINNED)

    again = await import_file(sessions, store, png, "g.png", max_bytes=MAX, reparse=True)
    assert (again.document_id, again.generation) == (first.document_id, 2)
    reader = ExtractRoleReader(_settings(db, "extract"))

    # Generation 2 not parsed yet: generation 1's text is not an answer, pinned or not.
    with pytest.raises(ParseCacheError, match="at generation 2") as unpinned:
        await reader.read(first.document_id)
    assert old not in str(unpinned.value)
    with pytest.raises(
        ParseCacheError, match=re.escape(f"no parsed_text by {PINNED} at generation 2")
    ):
        await reader.read(first.document_id, PINNED)

    # The stack now runs another producer: the pinned producer's newest artefact is generation
    # 1's, and it is refused (before follow-up 430 it was returned).
    new = f"NEW TOTAL 10.000 {uuid4()}"
    await _add_text(sessions_for, store_for, first.document_id, 2, new, OTHER)
    with pytest.raises(ParseCacheError, match=r"at generation 2 \(the newest is generation 1's\)"):
        await reader.read(first.document_id, PINNED)
    with pytest.raises(ParseCacheError, match="is at generation 2, not 1"):
        await reader.read(first.document_id, PINNED, generation=1)

    # The control: the current generation's parse is read, and says which generation it is.
    stored = await reader.read(first.document_id, generation=2)
    assert (stored.text, stored.producer, stored.generation) == (new, OTHER, 2)
    assert (await reader.read(first.document_id, OTHER)).text == new
