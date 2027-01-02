"""Read limits on stored page data (follow-up 461) and the OAuth callback limit shared across API
processes (follow-up 163), against real Postgres (`rate_limits`, migration 0030).

Every tenant, document, artefact row and callback here is made by the test. The read-limit tests
mostly use rows whose size is over the route's bound (monkeypatched down), so an answer that is
counted ends at a 502 before any store read; one test reads a real layout from the store."""

import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

import intake_api.page_images as page_images
from intake_api.apikeys import create_key
from intake_api.app import create_app
from intake_api.blobstore import blob_key
from intake_api.dbadmin import libpq_dsn
from intake_api.drive import BINDING_COOKIE, CallbackLimiter, DriveRuntime, DriveSettings
from intake_api.ratelimit import (
    DEV_SCOPE,
    TENANT_SCOPE,
    callback_scope,
    check_callback,
    client_key,
    read_scope,
)
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID, session_factory
from tests.conftest import ClientFor, Db, SecretUrl, SessionsFor, api_settings, parse_row
from tests.test_drive import _oauth
from tests.test_page_layout import _layout, _page

pytestmark = pytest.mark.anyio

NewTenant = Callable[[], UUID]
REMOTE = ("192.168.1.20", 40000)  # not loopback: only an API key authenticates
CALLBACK = "/integrations/google-drive/callback"


def _hits(sql: psycopg.Connection, tenant: UUID, scope: str) -> int | None:
    row = sql.execute(
        "SELECT hits FROM rate_limits WHERE tenant_id = %s AND scope = %s", (tenant, scope)
    ).fetchone()
    return None if row is None else int(row[0])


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


def _artefact(sql: psycopg.Connection, tenant: UUID, doc: UUID, kind: str) -> str:
    """A row of `kind` claiming 10 bytes (no object behind it), with the parsed-text row the
    routes find its parse by (follow-up 920); returns its sha256."""
    parse_row(sql, tenant, doc)
    digest = uuid4().hex * 2
    sql.execute(
        "INSERT INTO artefacts (tenant_id, document_id, generation, kind, producer, page,"
        " object_key, sha256, size_bytes, metadata)"
        " VALUES (%s, %s, 1, %s, 'test-parser-1', %s, %s, %s, 10, %s)",
        (
            tenant,
            doc,
            kind,
            1 if kind == "page_image" else None,
            blob_key(tenant, digest),
            digest,
            json.dumps({}),
        ),
    )
    return digest


@pytest.fixture
def bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rows of 10 bytes are over both bounds: a counted answer is a 502, never a store read."""
    monkeypatch.setattr(page_images, "MAX_LAYOUT_BYTES", 1)
    monkeypatch.setattr(page_images, "MAX_IMAGE_BYTES", 1)


# -- 461: reads of stored page data -------------------------------------------------------


async def test_reads_past_the_callers_limit_are_a_429_with_retry_after_on_both_routes(
    client_for: ClientFor, new_tenant: NewTenant, admin_sql: psycopg.Connection, bounded: None
) -> None:
    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    _artefact(admin_sql, tenant, doc, "layout")
    _artefact(admin_sql, tenant, doc, "page_image")
    settings = api_settings(
        dev_tenant_id=tenant, rate_limit_caller_reads=2, rate_limit_tenant_reads=0
    )
    async with client_for(settings) as client:
        assert (await client.get(f"/documents/{doc}/layout")).status_code == 502
        assert (await client.get(f"/documents/{doc}/pages/1/image")).status_code == 502
        for path in (f"/documents/{doc}/layout", f"/documents/{doc}/pages/1/image"):
            refused = await client.get(path)
            assert refused.status_code == 429, refused.text
            assert 1 <= int(refused.headers["retry-after"]) <= settings.rate_limit_window_s
            assert "read rate limit for this caller" in refused.json()["detail"]
        # Other reads are not limited, and the write counter is apart: a write still passes
        # the limiter (and is then refused for its body).
        assert (await client.get(f"/documents/{doc}/pages")).status_code == 200
        write = await client.post(
            "/documents", content=b"not a form", headers={"content-type": "text/plain"}
        )
        assert write.status_code == 415
    assert _hits(admin_sql, tenant, read_scope(DEV_SCOPE)) == 4  # refused reads count too
    assert _hits(admin_sql, tenant, read_scope(TENANT_SCOPE)) is None  # off: never written
    assert _hits(admin_sql, tenant, DEV_SCOPE) == 1


async def test_a_304_a_404_and_a_409_are_not_counted(
    client_for: ClientFor, new_tenant: NewTenant, admin_sql: psycopg.Connection, bounded: None
) -> None:
    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    bare = _document(admin_sql, tenant)  # no layout and no image
    digest = _artefact(admin_sql, tenant, doc, "page_image")
    settings = api_settings(dev_tenant_id=tenant, rate_limit_caller_reads=1)
    async with client_for(settings) as client:
        for _ in range(3):
            cached = await client.get(
                f"/documents/{doc}/pages/1/image", headers={"if-none-match": f'"{digest}"'}
            )
            assert cached.status_code == 304
            assert (await client.get(f"/documents/{bare}/layout")).status_code == 409
            assert (await client.get(f"/documents/{bare}/pages/1/image")).status_code == 404
            assert (await client.get(f"/documents/{uuid4()}/layout")).status_code == 404
        # Nothing was counted, so the caller's one read is still there.
        assert (await client.get(f"/documents/{doc}/pages/1/image")).status_code == 502
        assert (await client.get(f"/documents/{doc}/pages/1/image")).status_code == 429
    assert _hits(admin_sql, tenant, read_scope(DEV_SCOPE)) == 2


async def test_the_tenants_read_limit_spans_its_callers(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    db: Db,
    bounded: None,
) -> None:
    tenant, other = new_tenant(), new_tenant()
    migrator = SecretUrl(libpq_dsn(db.url("migrator")))
    first, _ = create_key(migrator, tenant)
    second, _ = create_key(migrator, tenant)
    theirs, _ = create_key(migrator, other)
    doc, their_doc = _document(admin_sql, tenant), _document(admin_sql, other)
    _artefact(admin_sql, tenant, doc, "layout")
    _artefact(admin_sql, other, their_doc, "layout")
    settings = api_settings(
        dev_tenant_id=None, rate_limit_caller_reads=0, rate_limit_tenant_reads=2
    )

    def auth(key: str) -> dict[str, str]:
        return {"authorization": f"Bearer {key}"}

    async with client_for(settings, client=REMOTE) as client:
        assert (
            await client.get(f"/documents/{doc}/layout", headers=auth(first))
        ).status_code == 502
        assert (
            await client.get(f"/documents/{doc}/layout", headers=auth(second))
        ).status_code == 502
        refused = await client.get(f"/documents/{doc}/layout", headers=auth(first))
        assert refused.status_code == 429
        assert "this tenant" in refused.json()["detail"]
        # Another tenant has its own count.
        assert (
            await client.get(f"/documents/{their_doc}/layout", headers=auth(theirs))
        ).status_code == 502


async def test_a_layout_read_from_the_store_is_counted_and_served(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: Callable[[str], Any],
) -> None:
    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    line = {"text": "TOTAL 1.00", "bbox": [10.0, 10.0, 90.0, 20.0]}
    await _layout(admin_sql, store_for, tenant, doc, [_page([line])])
    settings = api_settings(dev_tenant_id=tenant, rate_limit_caller_reads=1)
    async with client_for(settings) as client:
        served = await client.get(f"/documents/{doc}/layout")
        assert served.status_code == 200, served.text
        assert served.json()["pages"][0]["lines"][0]["text"] == "TOTAL 1.00"
        etag = served.headers["etag"]
        # A revalidation is a 304 and costs nothing; a read without the ETag is over the limit.
        assert (
            await client.get(f"/documents/{doc}/layout", headers={"if-none-match": etag})
        ).status_code == 304
        assert (await client.get(f"/documents/{doc}/layout")).status_code == 429
    assert _hits(admin_sql, tenant, read_scope(DEV_SCOPE)) == 2


async def test_read_limits_of_zero_are_off(
    client_for: ClientFor, new_tenant: NewTenant, admin_sql: psycopg.Connection, bounded: None
) -> None:
    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    _artefact(admin_sql, tenant, doc, "layout")
    settings = api_settings(
        dev_tenant_id=tenant, rate_limit_caller_reads=0, rate_limit_tenant_reads=0
    )
    async with client_for(settings) as client:
        for _ in range(5):
            assert (await client.get(f"/documents/{doc}/layout")).status_code == 502
    assert _hits(admin_sql, tenant, read_scope(DEV_SCOPE)) is None


# -- 163: the callback limit across processes ------------------------------------------------


def _state(tenant: UUID) -> str:
    """A well-formed state naming `tenant` that this API never issued (refused after the count)."""
    return f"{tenant.hex}.{'A' * 43}"


@asynccontextmanager
async def _process(
    tenant: UUID,
    *,
    limit: int,
    peer: str = "198.51.100.7",
    proxy: bool = False,
    shared: bool = True,
) -> AsyncIterator[httpx.AsyncClient]:
    """One API process: its own app, so its own per-process callback count."""
    app = create_app(api_settings(dev_tenant_id=tenant, session_cookie_secure=False))
    app.state.drive = DriveRuntime(
        DriveSettings(callback_limit=limit, callback_shared=shared), _oauth()
    )
    inner: Any = app
    asgi: Any = ProxyHeadersMiddleware(inner, trusted_hosts="127.0.0.1") if proxy else app
    transport = httpx.ASGITransport(app=asgi, client=(peer, 50000))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client,
    ):
        yield client


async def _callback(
    client: httpx.AsyncClient, tenant: UUID, *, cookie: bool = True, **headers: str
) -> httpx.Response:
    """A callback with a well-formed state and (unless `cookie` is false) some binding cookie,
    which the state lookup then refuses: the shared count runs after the cookie's presence."""
    if cookie:
        headers = {"cookie": f"{BINDING_COOKIE}=not-the-one", **headers}
    return await client.get(
        CALLBACK, params={"state": _state(tenant), "code": "c"}, headers=headers
    )


def _callback_rows(sql: psycopg.Connection, tenant: UUID) -> dict[str, int]:
    rows = sql.execute(
        "SELECT scope, hits FROM rate_limits WHERE tenant_id = %s AND scope LIKE 'cb:%%'",
        (tenant,),
    ).fetchall()
    return {str(scope): int(hits) for scope, hits in rows}


async def test_the_callback_count_is_shared_by_api_processes(
    new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    async with _process(tenant, limit=2) as one, _process(tenant, limit=2) as two:
        assert [(await _callback(one, tenant)).status_code for _ in range(2)] == [400, 400]
        # The second process has seen nothing from this client, but the shared count has.
        refused = await _callback(two, tenant)
        assert refused.status_code == 429, refused.text
        assert 1 <= int(refused.headers["retry-after"]) <= 60
    rows = _callback_rows(admin_sql, tenant)
    assert rows == {callback_scope("drive", "198.51.100.7"): 3}
    # The address is not written out in plain text (an unkeyed digest; follow-up 540).
    assert all("198.51.100.7" not in scope for scope in rows)


async def test_by_default_the_callback_count_is_per_process_as_adr_0024_says(
    new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    """Negative: with `callback_shared` at its default (off, the amendment not accepted) a
    callback writes no counter row, another process starts its own count, and two addresses
    in one IPv6 /64 are counted apart."""
    assert DriveSettings().callback_shared is False
    tenant = new_tenant()
    async with (
        _process(tenant, limit=1, shared=False) as one,
        _process(tenant, limit=1, shared=False) as two,
        _process(tenant, limit=1, shared=False, peer="2001:db8:1:2::10") as host,
        _process(tenant, limit=1, shared=False, peer="2001:db8:1:2::99") as same_64,
    ):
        assert (await _callback(one, tenant)).status_code == 400
        assert (await _callback(one, tenant)).status_code == 429
        assert (await _callback(two, tenant)).status_code == 400
        assert (await _callback(host, tenant)).status_code == 400
        assert (await _callback(same_64, tenant)).status_code == 400
    assert _callback_rows(admin_sql, tenant) == {}
    limiter = CallbackLimiter(limit=1, window_s=60)
    assert limiter.check("2001:db8:1:2::10") is None
    assert limiter.check("2001:db8:1:2::99") is None


async def test_a_callback_without_a_binding_cookie_writes_no_counter(
    new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    """Negative: a callback with no binding cookie is refused before any database work (ADR
    0024), so it adds no shared counter row; the per-process count still bounds the client."""
    tenant = new_tenant()
    async with _process(tenant, limit=1) as one:
        first = await _callback(one, tenant, cookie=False)
        assert first.status_code == 400, first.text
        assert (await _callback(one, tenant, cookie=False)).status_code == 429
    assert _callback_rows(admin_sql, tenant) == {}


async def test_clients_are_counted_apart_and_an_ipv6_host_by_its_64(
    new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    async with (
        _process(tenant, limit=1, peer="2001:db8:1:2::10") as host,
        _process(tenant, limit=1, peer="2001:db8:1:2::99") as same_64,
        _process(tenant, limit=1, peer="2001:db8:1:3::10") as other_64,
        _process(tenant, limit=1, peer="203.0.113.4") as other,
    ):
        assert (await _callback(host, tenant)).status_code == 400
        # Another address in the same /64 shares the count (rotating addresses doesn't help).
        assert (await _callback(same_64, tenant)).status_code == 429
        assert (await _callback(other_64, tenant)).status_code == 400
        assert (await _callback(other, tenant)).status_code == 400
    assert len(_callback_rows(admin_sql, tenant)) == 3


async def test_the_client_is_the_address_the_proxy_config_trusts(
    new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    """uvicorn's proxy middleware (what `INTAKE_FORWARDED_ALLOW_IPS` configures; `intake-api`
    turns it on only when that lists a proxy, `tests/test_trusted_proxies.py`) rewrites the
    client from X-Forwarded-For only for a trusted peer; an untrusted peer can't name another
    address."""
    tenant = new_tenant()
    async with (
        _process(tenant, limit=5, peer="127.0.0.1", proxy=True) as trusted,
        _process(tenant, limit=5, peer="192.0.2.50", proxy=True) as untrusted,
    ):
        assert (
            await _callback(trusted, tenant, **{"x-forwarded-for": "203.0.113.9"})
        ).status_code == 400
        assert (
            await _callback(untrusted, tenant, **{"x-forwarded-for": "203.0.113.9"})
        ).status_code == 400
    assert _callback_rows(admin_sql, tenant) == {
        callback_scope("drive", "203.0.113.9"): 1,
        callback_scope("drive", "192.0.2.50"): 1,
    }


async def test_a_state_naming_no_tenant_is_not_counted_and_logs_no_error(
    sessions_for: SessionsFor, caplog: pytest.LogCaptureFixture
) -> None:
    """Negative: a forged state for a tenant that doesn't exist (or public-samples) writes no row
    and is no database error; the per-process count still bounds the client."""
    nobody = uuid4()
    sessions = sessions_for("api")
    with caplog.at_level(logging.INFO, logger="intake_api.ratelimit"):
        for tenant in (nobody, PUBLIC_SAMPLES_TENANT_ID):
            decision = await check_callback(
                sessions, tenant, "drive", "198.51.100.8", window_s=60, limit=1
            )
            assert decision.allowed
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    limiter = CallbackLimiter(limit=1, window_s=60)
    assert limiter.check("198.51.100.8") is None
    assert limiter.check("198.51.100.8") == 60


async def test_the_shared_callback_count_fails_open(
    db: Db, new_tenant: NewTenant, caplog: pytest.LogCaptureFixture
) -> None:
    """Negative: with its database unreachable the shared count lets the callback through, with
    a warning; the per-process count is the bound then."""
    url = make_url(db.url("api")).set(port=1)  # nothing listens there
    engine = create_async_engine(url, connect_args={"connect_timeout": 2})
    try:
        with caplog.at_level(logging.WARNING, logger="intake_api.ratelimit"):
            decision = await check_callback(
                session_factory(engine), new_tenant(), "drive", "198.51.100.9", window_s=60, limit=1
            )
    finally:
        await engine.dispose()
    assert decision.allowed
    assert any("rate limit not checked" in r.getMessage() for r in caplog.records)


def test_client_keys_group_an_ipv6_64_and_unmap_ipv4() -> None:
    assert client_key("203.0.113.4") == "203.0.113.4"
    assert (
        client_key("2001:db8:1:2::10") == client_key("2001:DB8:1:2:ffff::1") == "2001:db8:1:2::/64"
    )
    assert client_key("::ffff:203.0.113.4") == "203.0.113.4"
    assert client_key("fe80::1%eth0") == "fe80::/64"
    assert client_key("") == ""
    assert client_key("testclient") == "testclient"
    scope = callback_scope("drive", "203.0.113.4")
    assert scope.startswith("cb:drive:") and len(scope.split(":")[2]) == 32
