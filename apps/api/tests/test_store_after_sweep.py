"""A stalled write stores its object again after its row commits (follow-up 306).

Migration 0026's guard refuses a row naming an object the orphan sweep removed, but only for
`maintenance.SWEPT_WINDOW_S`; a writer whose put and insert lay further apart could commit a
row whose object the sweep deleted meanwhile. The API's keys can't HEAD uploads (ADR 0013; the
first test shows the 403), so `documents.store_document` puts the bytes again when the write
took `documents.RESTORE_AFTER_S` or longer, and only then: inside the insert's transaction,
before the commit, so no other session sees the row or its parse job until the bytes are back
(review M1), and a failed second put rolls the insert back.
"""

import logging
from collections.abc import Callable
from typing import Any, cast
from uuid import UUID, uuid4

import psycopg
import pytest

from intake_api import documents
from intake_api.blobstore import (
    UPLOADS,
    BlobAccessDeniedError,
    BlobStore,
    BlobStoreError,
    BlobUnavailableError,
    S3BlobStore,
    blob_key,
    sha256_hex,
)
from intake_api.documents import IntakeError, store_document
from intake_api.maintenance import SWEPT_WINDOW_S
from tests.conftest import SessionsFor


class _Store:
    """In memory: `put` only, with the object swept right after the first put when `swept` is
    set (the sweep's delete between the put and the row), and the second put failing when
    `second_fails` is. `on_second_put` runs at the start of the second put."""

    def __init__(
        self,
        *,
        swept: bool = False,
        second_fails: BaseException | None = None,
        on_second_put: Callable[[str], None] | None = None,
    ) -> None:
        self.objects: dict[str, bytes] = {}
        self.puts = 0
        self.swept, self.second_fails, self.on_second_put = swept, second_fails, on_second_put

    async def put(self, bucket: str, key: str, data: bytes, content_type: str) -> None:
        self.puts += 1
        if self.puts == 2 and self.on_second_put is not None:
            self.on_second_put(key)
        if self.second_fails is not None and self.puts == 2:
            raise self.second_fails
        self.objects[key] = data
        if self.swept and self.puts == 1:
            del self.objects[key]


def _png() -> bytes:
    return b"\x89PNG\r\n\x1a\n" + uuid4().bytes


async def _store(sessions_for: SessionsFor, store: Any, tenant: UUID, data: bytes) -> bool:
    _, created = await store_document(
        sessions_for("api"),
        cast(BlobStore, store),
        tenant,
        data,
        "image/png",
        filename="r.png",
        source="upload",
        idempotency_key=None,
    )
    return created


def _rows(admin_sql: psycopg.Connection, tenant: UUID) -> int:
    row = admin_sql.execute(
        "SELECT count(*) FROM documents WHERE tenant_id = %s", (tenant,)
    ).fetchone()
    assert row is not None
    return int(row[0])


@pytest.fixture
def stalled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every write counts as stalled (the threshold at 0 s)."""
    monkeypatch.setattr(documents, "RESTORE_AFTER_S", 0.0)


async def test_the_api_keys_cannot_check_an_upload_so_no_check_is_made(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    store_for: Callable[[str], S3BlobStore],
) -> None:
    """Why the fix re-puts instead of checking: a HEAD of an upload with the API's keys is a
    403 (the real store)."""
    tenant, data = new_tenant(), _png()
    assert await _store(sessions_for, store_for("api"), tenant, data)
    with pytest.raises(BlobAccessDeniedError):
        await store_for("api").exists(UPLOADS, blob_key(tenant, sha256_hex(data)))


def test_the_threshold_is_half_the_guard_s_window() -> None:
    assert documents.RESTORE_AFTER_S == SWEPT_WINDOW_S / 2


@pytest.mark.usefixtures("stalled")
async def test_a_stalled_write_whose_object_was_swept_stores_it_again(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tenant, data, store = new_tenant(), _png(), _Store(swept=True)
    with caplog.at_level(logging.WARNING, logger="intake_api.documents"):
        assert await _store(sessions_for, store, tenant, data)
    assert store.puts == 2
    assert store.objects == {blob_key(tenant, sha256_hex(data)): data}
    assert any("storing again" in r.getMessage() for r in caplog.records)
    assert _rows(admin_sql, tenant) == 1


@pytest.mark.usefixtures("stalled")
async def test_with_the_real_store_a_stalled_write_puts_twice_and_the_object_is_there(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    store_for: Callable[[str], S3BlobStore],
) -> None:
    tenant, data = new_tenant(), _png()
    assert await _store(sessions_for, store_for("api"), tenant, data)
    reader = store_for("parse_driver")
    assert await reader.get(UPLOADS, blob_key(tenant, sha256_hex(data))) == data


async def test_an_ordinary_write_puts_once(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID]
) -> None:
    """Negative: well under the threshold, no second put (and a swept copy is the guard's
    business: it refuses the row inside its window)."""
    tenant, store = new_tenant(), _Store()
    assert await _store(sessions_for, store, tenant, _png())
    assert store.puts == 1


@pytest.mark.usefixtures("stalled")
async def test_the_row_and_its_parse_job_are_invisible_until_the_second_put(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Review M1: the second put runs before the insert commits, so a parse worker (or any
    other session) can't see the document or its job while the object is still missing."""
    tenant = new_tenant()
    seen: list[tuple[int, int]] = []

    def visible(key: str) -> tuple[int, int]:
        row = admin_sql.execute(
            "SELECT (SELECT count(*) FROM documents WHERE object_key = %s),"
            " (SELECT count(*) FROM procrastinate_jobs WHERE args ->> 'tenant_id' = %s)",
            (key, str(tenant)),
        ).fetchone()
        assert row is not None
        return int(row[0]), int(row[1])

    store = _Store(swept=True, on_second_put=lambda key: seen.append(visible(key)))
    data = _png()
    assert await _store(sessions_for, store, tenant, data)
    assert seen == [(0, 0)]  # neither the row nor its parse job while the bytes were missing
    assert store.puts == 2 and len(store.objects) == 1
    assert visible(blob_key(tenant, sha256_hex(data))) == (1, 1)  # both, once committed


@pytest.mark.usefixtures("stalled")
@pytest.mark.parametrize(
    ("error", "transient"),
    [
        (BlobUnavailableError("put uploads: 503"), True),
        (BlobAccessDeniedError("put uploads: 403"), False),
    ],
)
async def test_a_second_put_that_fails_rolls_the_insert_back(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
    error: BlobStoreError,
    transient: bool,
) -> None:
    """Negative: a second put that fails is an `IntakeError` (transient for an outage, so the
    caller retries: a 503 for an upload) and the transaction rolls back: no document, no job."""
    tenant, store = new_tenant(), _Store(second_fails=error)
    with (
        caplog.at_level(logging.WARNING, logger="intake_api.documents"),
        pytest.raises(IntakeError) as raised,
    ):
        await _store(sessions_for, store, tenant, _png())
    assert (raised.value.what, raised.value.transient) == ("object store", transient)
    assert store.puts == 2
    assert _rows(admin_sql, tenant) == 0
