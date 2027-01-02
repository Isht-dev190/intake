"""Follow-up 90: upload Idempotency-Keys expire `IDEMPOTENCY_TTL_S` after their document was
created; email keys never do. Against real Postgres and SeaweedFS."""

import asyncio
import base64
from collections.abc import Callable
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import text

from intake_api.documents import IDEMPOTENCY_TTL_S
from intake_api.tenancy import tenant_session
from tests.conftest import ClientFor, SessionsFor, api_settings

pytestmark = pytest.mark.anyio

PNG = b"\x89PNG\r\n\x1a\n"


def _png() -> bytes:
    return PNG + uuid4().bytes


async def _upload(client: httpx.AsyncClient, data: bytes, key: str) -> httpx.Response:
    return await client.post(
        "/documents", files={"file": ("r.png", data, "image/png")}, headers={"Idempotency-Key": key}
    )


def _age(admin: psycopg.Connection, doc_id: str, seconds: int) -> None:
    admin.execute(
        "UPDATE documents SET created_at = now() - make_interval(secs => %s) WHERE id = %s",
        (seconds, doc_id),
    )


def _key_of(admin: psycopg.Connection, doc_id: str) -> str | None:
    row = admin.execute("SELECT idempotency_key FROM documents WHERE id = %s", (doc_id,)).fetchone()
    assert row is not None
    return row[0]  # type: ignore[no-any-return]


async def test_an_expired_key_creates_a_new_document(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    key, data = f"k-{uuid4()}", _png()
    async with client_for(api_settings(dev_tenant_id=new_tenant())) as client:
        first = (await _upload(client, data, key)).json()["id"]
        # Negative: just inside the window it still replays.
        _age(admin_sql, first, IDEMPOTENCY_TTL_S - 60)
        replay = await _upload(client, data, key)
        assert (replay.status_code, replay.json()["id"]) == (200, first)
        _age(admin_sql, first, IDEMPOTENCY_TTL_S + 60)
        fresh = await _upload(client, data, key)
        assert fresh.status_code == 201, fresh.text
        second = fresh.json()["id"]
        assert second != first
        # The old document lost the key; the new one replays from now on, other bytes are 422.
        assert (_key_of(admin_sql, first), _key_of(admin_sql, second)) == (None, key)
        assert (await _upload(client, data, key)).json()["id"] == second
        assert (await _upload(client, _png(), key)).status_code == 422


async def test_concurrent_uploads_with_an_expired_key_create_one_document(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    key, data = f"k-{uuid4()}", _png()
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        old = (await _upload(client, data, key)).json()["id"]
        _age(admin_sql, old, IDEMPOTENCY_TTL_S + 60)
        responses = await asyncio.gather(*(_upload(client, data, key) for _ in range(4)))
    assert sorted(r.status_code for r in responses) == [200, 200, 200, 201]
    assert len({r.json()["id"] for r in responses}) == 1
    count = admin_sql.execute(
        "SELECT count(*) FROM documents WHERE tenant_id = %s", (tenant,)
    ).fetchone()
    assert count == (2,)  # the expired one and exactly one new one


async def test_email_keys_never_expire(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    raw = (
        f"From: s@example.com\nMessage-ID: <exp-{uuid4()}@example.com>\nMIME-Version: 1.0\n"
        'Content-Type: multipart/mixed; boundary="b"\n\n--b\nContent-Type: image/png\n'
        'Content-Disposition: attachment; filename="r.png"\nContent-Transfer-Encoding: base64\n\n'
        f"{base64.b64encode(_png()).decode()}\n--b--\n"
    ).encode()
    headers = {"Content-Type": "message/rfc822"}
    async with client_for(api_settings(dev_tenant_id=new_tenant())) as client:
        first = await client.post("/emails", content=raw, headers=headers)
        assert first.status_code == 201, first.text
        doc_id = first.json()["documents"][0]["document"]["id"]
        _age(admin_sql, doc_id, 30 * 24 * 3600)
        again = await client.post("/emails", content=raw, headers=headers)
    assert again.status_code == 200, again.text
    assert again.json()["documents"][0]["document"]["id"] == doc_id


async def test_the_release_function_frees_only_expired_client_keys_of_its_tenant(
    client_for: ClientFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
) -> None:
    tenant, other = new_tenant(), new_tenant()
    key = f"k-{uuid4()}"
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        doc_id = (await _upload(client, _png(), key)).json()["id"]
    release = text("SELECT intake_release_idempotency_key(:key)")
    api = sessions_for("api")
    async with tenant_session(api, tenant) as session, session.begin():
        assert (await session.execute(release, {"key": key})).scalar_one() is False  # live
    _age(admin_sql, doc_id, IDEMPOTENCY_TTL_S + 60)
    async with tenant_session(api, other) as session, session.begin():
        assert (await session.execute(release, {"key": key})).scalar_one() is False  # not theirs
    assert _key_of(admin_sql, doc_id) == key
    async with tenant_session(api, tenant) as session, session.begin():
        assert (await session.execute(release, {"key": key})).scalar_one() is True
    assert _key_of(admin_sql, doc_id) is None
