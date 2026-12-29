"""The Sheets OAuth callback limit shared across API processes (follow-up 163, its Sheets part),
mirroring Drive's tests in `test_read_and_callback_limits.py`, against real Postgres
(`rate_limits`, migration 0030's `cb:<integration>:<digest>` scope).

Every tenant and callback here is made by the test. No call reaches Google: each callback carries
a well-formed state this API never issued, which the state lookup refuses (400) after the counts."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import httpx
import psycopg
import pytest
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from intake_api.app import create_app
from intake_api.drive import BINDING_COOKIE as DRIVE_COOKIE
from intake_api.drive import DriveRuntime, DriveSettings
from intake_api.ratelimit import callback_scope
from intake_api.sheets import BINDING_COOKIE, CALLBACK_PATH, SheetsRuntime, SheetsSettings
from tests.conftest import api_settings
from tests.test_drive import _oauth as _drive_oauth
from tests.test_sheets import _oauth

pytestmark = pytest.mark.anyio

NewTenant = Callable[[], UUID]
DRIVE_CALLBACK = "/integrations/google-drive/callback"
PEER = "198.51.100.17"


def _state(tenant: UUID) -> str:
    """A well-formed state naming `tenant` that this API never issued (refused after the count)."""
    return f"{tenant.hex}.{'A' * 43}"


@asynccontextmanager
async def _process(
    tenant: UUID,
    *,
    limit: int,
    peer: str = PEER,
    proxy: bool = False,
    shared: bool = True,
    drive_shared: bool = False,
) -> AsyncIterator[httpx.AsyncClient]:
    """One API process: its own app, so its own per-process callback counts."""
    app = create_app(api_settings(dev_tenant_id=tenant, session_cookie_secure=False))
    app.state.sheets = SheetsRuntime(
        SheetsSettings(callback_limit=limit, callback_shared=shared), _oauth()
    )
    app.state.drive = DriveRuntime(
        DriveSettings(callback_limit=limit, callback_shared=drive_shared), _drive_oauth()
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
    client: httpx.AsyncClient,
    tenant: UUID,
    *,
    cookie: bool = True,
    extra: dict[str, str] | None = None,
) -> httpx.Response:
    """A Sheets callback with a well-formed state and (unless `cookie` is false) some binding
    cookie, which the state lookup then refuses: the shared count runs after the cookie's
    presence."""
    headers = dict(extra or {})
    if cookie:
        headers["cookie"] = f"{BINDING_COOKIE}=not-the-one"
    return await client.get(
        CALLBACK_PATH, params={"state": _state(tenant), "code": "c"}, headers=headers
    )


def _callback_rows(sql: psycopg.Connection, tenant: UUID) -> dict[str, int]:
    rows = sql.execute(
        "SELECT scope, hits FROM rate_limits WHERE tenant_id = %s AND scope LIKE 'cb:%%'",
        (tenant,),
    ).fetchall()
    return {str(scope): int(hits) for scope, hits in rows}


async def test_the_sheets_callback_count_is_shared_by_api_processes(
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
    assert rows == {callback_scope("sheets", PEER): 3}
    assert all(PEER not in scope for scope in rows)


async def test_by_default_the_sheets_callback_count_is_per_process_as_adr_0025_says(
    new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    """Negative: with `callback_shared` at its default (off, the amendment not accepted) a
    callback writes no counter row, another process starts its own count, and two addresses in
    one IPv6 /64 are counted apart."""
    assert SheetsSettings().callback_shared is False
    tenant = new_tenant()
    async with (
        _process(tenant, limit=1, shared=False) as one,
        _process(tenant, limit=1, shared=False) as two,
        _process(tenant, limit=1, shared=False, peer="2001:db8:5:6::10") as host,
        _process(tenant, limit=1, shared=False, peer="2001:db8:5:6::99") as same_64,
    ):
        assert (await _callback(one, tenant)).status_code == 400
        assert (await _callback(one, tenant)).status_code == 429
        assert (await _callback(two, tenant)).status_code == 400
        assert (await _callback(host, tenant)).status_code == 400
        assert (await _callback(same_64, tenant)).status_code == 400
    assert _callback_rows(admin_sql, tenant) == {}


def test_the_setting_is_read_from_its_environment_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("INTAKE_SHEETS_CALLBACK_SHARED", "true")
    assert SheetsSettings().callback_shared is True
    assert SheetsRuntime(SheetsSettings(), _oauth()).callbacks.integration == "sheets"
    monkeypatch.setenv("INTAKE_SHEETS_CALLBACK_SHARED", "false")
    assert SheetsRuntime(SheetsSettings(), _oauth()).callbacks.shared is False


async def test_a_sheets_callback_without_a_binding_cookie_writes_no_counter(
    new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    """Negative: a callback with no binding cookie is refused before any database work, so it
    adds no shared counter row; the per-process count still bounds the client."""
    tenant = new_tenant()
    async with _process(tenant, limit=1) as one:
        first = await _callback(one, tenant, cookie=False)
        assert first.status_code == 400, first.text
        assert (await _callback(one, tenant, cookie=False)).status_code == 429
    assert _callback_rows(admin_sql, tenant) == {}


async def test_sheets_and_drive_callbacks_are_counted_apart(
    new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    """One client's Drive callbacks don't spend its Sheets count, or the other way round: each
    integration has its own counter row (`cb:drive:...`, `cb:sheets:...`)."""
    tenant = new_tenant()
    async with _process(tenant, limit=1, drive_shared=True) as one:
        assert (await _callback(one, tenant)).status_code == 400
        drive = await one.get(
            DRIVE_CALLBACK,
            params={"state": _state(tenant), "code": "c"},
            headers={"cookie": f"{DRIVE_COOKIE}=not-the-one"},
        )
        assert drive.status_code == 400, drive.text
    assert _callback_rows(admin_sql, tenant) == {
        callback_scope("sheets", PEER): 1,
        callback_scope("drive", PEER): 1,
    }


async def test_the_sheets_client_is_the_address_the_proxy_config_trusts(
    new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    """`ratelimit.client_address`: X-Forwarded-For is taken only from a trusted peer."""
    tenant = new_tenant()
    async with (
        _process(tenant, limit=5, peer="127.0.0.1", proxy=True) as trusted,
        _process(tenant, limit=5, peer="192.0.2.51", proxy=True) as untrusted,
    ):
        for client in (trusted, untrusted):
            sent = await _callback(client, tenant, extra={"x-forwarded-for": "203.0.113.19"})
            assert sent.status_code == 400, sent.text
    assert _callback_rows(admin_sql, tenant) == {
        callback_scope("sheets", "203.0.113.19"): 1,
        callback_scope("sheets", "192.0.2.51"): 1,
    }
