"""Idempotency-Key on POST /documents (follow-up 83), against real Postgres and SeaweedFS."""

import asyncio
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest

from intake_api.blobstore import blob_key, sha256_hex
from intake_api.dbadmin import libpq_dsn
from tests.conftest import ClientFor, Db, api_settings
from tests.test_queue import _jobs

PNG = b"\x89PNG\r\n\x1a\n"
KEY = "Idempotency-Key"

pytestmark = pytest.mark.anyio


def _png() -> bytes:
    return PNG + uuid4().bytes


async def _upload(
    client: httpx.AsyncClient, data: bytes, key: Any = None, name: str = "r.png"
) -> httpx.Response:
    headers = (
        None if key is None else ([(KEY, k) for k in key] if isinstance(key, list) else {KEY: key})
    )
    return await client.post(
        "/documents", files={"file": (name, data, "image/png")}, headers=headers
    )


def _documents(admin: psycopg.Connection, tenant: UUID) -> list[tuple[Any, ...]]:
    return admin.execute(
        "SELECT id, idempotency_key FROM documents WHERE tenant_id = %s ORDER BY created_at",
        (tenant,),
    ).fetchall()


async def test_same_key_and_bytes_replay_the_original_document(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    data, key = _png(), str(uuid4())
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        first = await _upload(client, data, key, name="first.png")
        assert first.status_code == 201, first.text
        assert "idempotent-replayed" not in first.headers
        again = await _upload(client, data, key, name="renamed.png")
    assert again.status_code == 200, again.text
    assert again.headers["idempotent-replayed"] == "true"
    assert again.headers["location"] == f"/documents/{first.json()['id']}"
    # The original document, filename included: the fingerprint is the bytes, not the name.
    assert again.json() == first.json()
    [(doc_id, stored_key)] = _documents(admin_sql, tenant)
    assert (str(doc_id), stored_key) == (first.json()["id"], key)
    assert [job[1] for job in _jobs(admin_sql, doc_id)] == ["intake.parse"]


async def test_same_key_with_other_bytes_is_refused(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        assert (await _upload(client, _png(), "k-1")).status_code == 201
        refused = await _upload(client, _png(), "k-1")
    assert refused.status_code == 422, refused.text
    assert "different file" in refused.json()["detail"]
    assert "idempotent-replayed" not in refused.headers
    assert len(_documents(admin_sql, tenant)) == 1


async def test_concurrent_same_key_uploads_create_one_document_and_one_job(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    data = _png()
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        responses = await asyncio.gather(*(_upload(client, data, "same") for _ in range(5)))
    assert sorted(r.status_code for r in responses) == [200, 200, 200, 200, 201]
    assert len({r.json()["id"] for r in responses}) == 1
    [(doc_id, _)] = _documents(admin_sql, tenant)
    assert [job[1] for job in _jobs(admin_sql, doc_id)] == ["intake.parse"]


async def _blocked_insert(admin: psycopg.Connection) -> None:
    """Until an insert into documents waits on a lock (the unique index)."""
    for _ in range(200):
        waiting = admin.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
            " AND wait_event_type = 'Lock' AND query LIKE 'INSERT INTO documents%'"
        ).fetchone()
        if waiting is not None and waiting[0] > 0:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the upload never waited on the unique index")


@pytest.mark.parametrize("winner", ["commits", "rolls back"])
async def test_a_racing_upload_is_settled_by_the_unique_index(
    winner: str,
    db: Db,
    client_for: ClientFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
) -> None:
    """The deterministic race: another transaction inserted the key but hasn't committed, so the
    upload's read sees nothing and its insert waits on the index. It then replays the winner's
    document, or inserts its own if the winner rolled back; never a second document."""
    tenant = new_tenant()
    data = _png()
    sha256 = sha256_hex(data)
    with psycopg.connect(libpq_dsn(db.admin)) as racer:
        row = racer.execute(
            "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes,"
            " sha256, object_key, idempotency_key) VALUES (%s, 'upload', 'w.png', 'image/png',"
            " %s, %s, %s, 'raced') RETURNING id",
            (tenant, len(data), sha256, blob_key(tenant, sha256)),
        ).fetchone()
        assert row is not None
        async with client_for(api_settings(dev_tenant_id=tenant)) as client:
            pending = asyncio.ensure_future(_upload(client, data, "raced"))
            await _blocked_insert(admin_sql)
            if winner == "commits":
                racer.commit()
            else:
                racer.rollback()
            response = await pending
    if winner == "commits":
        assert response.status_code == 200, response.text
        assert response.json()["id"] == str(row[0])
    else:
        assert response.status_code == 201, response.text
        assert response.json()["id"] != str(row[0])
    [(doc_id, _)] = _documents(admin_sql, tenant)
    assert str(doc_id) == response.json()["id"]


async def test_different_tenants_may_use_the_same_key(
    client_for: ClientFor, new_tenant: Callable[[], UUID]
) -> None:
    ids = set()
    for tenant in (new_tenant(), new_tenant()):
        async with client_for(api_settings(dev_tenant_id=tenant)) as client:
            response = await _upload(client, _png(), "shared-key")
        assert response.status_code == 201, response.text
        ids.add(response.json()["id"])
    assert len(ids) == 2


@pytest.mark.parametrize(
    "key",
    ["", "k" * 256, b"caf\xc3\xa9", "tab\there", ["one", "two"]],
    ids=["empty", "too-long", "non-ascii", "control-char", "two-headers"],
)
async def test_an_invalid_key_is_422_and_creates_nothing(
    key: Any,
    client_for: ClientFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
) -> None:
    tenant = new_tenant()
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        response = await _upload(client, _png(), key)
        assert response.status_code == 422, response.text
        # The longest valid key, every printable ASCII character included.
        longest = ("".join(chr(c) for c in range(0x20, 0x7F)) * 3)[:255]
        assert (await _upload(client, _png(), longest)).status_code == 201
    assert len(_documents(admin_sql, tenant)) == 1


def test_the_database_refuses_an_invalid_key(
    admin_sql: psycopg.Connection, new_tenant: Callable[[], UUID]
) -> None:
    """The CHECK holds even for a writer that skips the API's validation."""
    tenant = new_tenant()
    with pytest.raises(psycopg.errors.CheckViolation):
        admin_sql.execute(
            "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes,"
            " sha256, object_key, idempotency_key) VALUES (%s, 'upload', 'r.png', 'image/png',"
            " 1, %s, %s, %s)",
            (tenant, "0" * 64, f"{tenant}/{'0' * 64}", "line\nbreak"),
        )
