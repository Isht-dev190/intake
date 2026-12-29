"""Write rate limits (follow-ups 17, 66; `intake_api.ratelimit`), against real Postgres: 429 with
Retry-After once over, callers and tenants counted apart, the window rolls over, concurrent
requests each counted once, and the limiter fails open when its database work fails.

The API tests send a body the upload refuses (415) after the limiter has counted it, so they
need no object store."""

import asyncio
import logging
import secrets
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from fastapi import HTTPException
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from intake_api import documents
from intake_api.apikeys import create_key
from intake_api.dbadmin import libpq_dsn
from intake_api.ratelimit import DEV_SCOPE, TENANT_SCOPE, caller_scope, check_write
from intake_api.sessions import create_user
from intake_api.tenancy import session_factory
from tests.conftest import ClientFor, Db, SecretUrl, SessionsFor, api_settings

REMOTE = ("192.168.1.20", 40000)  # not loopback: only an API key authenticates


@pytest.fixture
def migrator(db: Db) -> str:
    return SecretUrl(libpq_dsn(db.url("migrator")))


async def _write(client: httpx.AsyncClient, key: str | None = None) -> httpx.Response:
    headers = {"content-type": "text/plain"}
    if key is not None:
        headers["authorization"] = f"Bearer {key}"
    return await client.post("/documents", content=b"not a form", headers=headers)


def _hits(admin_sql: psycopg.Connection, tenant_id: UUID, scope: str) -> int | None:
    row = admin_sql.execute(
        "SELECT hits FROM rate_limits WHERE tenant_id = %s AND scope = %s", (tenant_id, scope)
    ).fetchone()
    return None if row is None else int(row[0])


async def test_a_caller_over_its_limit_gets_429_with_retry_after_on_every_write_route(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    # The lowest caller limit the settings take (0 or at least 10, follow-up 281).
    settings = api_settings(
        dev_tenant_id=tenant, rate_limit_caller_writes=10, rate_limit_tenant_writes=0
    )
    async with client_for(settings) as client:
        assert [(await _write(client)).status_code for _ in range(10)] == [415] * 10
        refused = await _write(client)
        assert refused.status_code == 429, refused.text
        retry_after = int(refused.headers["retry-after"])
        assert 1 <= retry_after <= settings.rate_limit_window_s
        assert "this caller" in refused.json()["detail"]
        # The email route shares the caller's write counter.
        email = await client.post(
            "/emails", content=b"x", headers={"content-type": "message/rfc822"}
        )
        assert email.status_code == 429
        assert "retry-after" in email.headers
        # Reads are not limited.
        assert (await client.get("/documents")).status_code == 200
    # Refused requests count too; the tenant counter is off and never written.
    assert _hits(admin_sql, tenant, DEV_SCOPE) == 12
    assert _hits(admin_sql, tenant, TENANT_SCOPE) is None


async def test_keys_and_tenants_are_counted_apart(
    client_for: ClientFor, new_tenant: Callable[[], UUID], migrator: str
) -> None:
    mine, theirs = new_tenant(), new_tenant()
    first, _ = create_key(migrator, mine)
    second, _ = create_key(migrator, mine)
    other, _ = create_key(migrator, theirs)
    settings = api_settings(
        dev_tenant_id=None, rate_limit_caller_writes=10, rate_limit_tenant_writes=0
    )
    async with client_for(settings, client=REMOTE) as client:
        assert [(await _write(client, first)).status_code for _ in range(10)] == [415] * 10
        assert (await _write(client, first)).status_code == 429
        # Another key of the same tenant, and a key of another tenant, have their own counters.
        assert (await _write(client, second)).status_code == 415
        assert (await _write(client, other)).status_code == 415


async def test_a_signed_in_person_is_counted_under_their_account(
    client_for: ClientFor,
    new_tenant: Callable[[], UUID],
    migrator: str,
    admin_sql: psycopg.Connection,
) -> None:
    """The `user:<id>` scope a web session produces must pass the table's CHECK; if it did not,
    every write by a person would fail open with an ERROR line and their limit would be off."""
    tenant = new_tenant()
    email, password = f"r-{uuid4().hex[:10]}@example.test", secrets.token_urlsafe(18)
    user_id = create_user(migrator, tenant, email, password)
    settings = api_settings(
        dev_tenant_id=None, rate_limit_caller_writes=10, rate_limit_tenant_writes=0
    )
    async with client_for(settings, client=REMOTE) as client:
        signed_in = await client.post(
            "/auth/sessions",
            json={
                "workspace": str(tenant),
                "email": email,
                "password": password,
                "transport": "token",
            },
        )
        assert signed_in.status_code == 201, signed_in.text
        token = signed_in.json()["token"]
        assert [(await _write(client, token)).status_code for _ in range(10)] == [415] * 10
        refused = await _write(client, token)
    assert refused.status_code == 429 and "retry-after" in refused.headers
    assert _hits(admin_sql, tenant, f"user:{user_id}") == 11


async def test_the_tenant_limit_spans_its_callers_and_a_refused_caller_spends_none_of_it(
    client_for: ClientFor,
    new_tenant: Callable[[], UUID],
    migrator: str,
    admin_sql: psycopg.Connection,
) -> None:
    tenant = new_tenant()
    noisy, _ = create_key(migrator, tenant)
    busy, _ = create_key(migrator, tenant)
    quiet, quiet_info = create_key(migrator, tenant)
    # Each limit is 0 or at least one email's charge (10, follow-up 281).
    settings = api_settings(
        dev_tenant_id=None, rate_limit_caller_writes=10, rate_limit_tenant_writes=25
    )
    async with client_for(settings, client=REMOTE) as client:
        noisy_codes = [(await _write(client, noisy)).status_code for _ in range(14)]
        assert noisy_codes == [415] * 10 + [429] * 4
        assert _hits(admin_sql, tenant, TENANT_SCOPE) == 10
        busy_codes = [(await _write(client, busy)).status_code for _ in range(10)]
        assert busy_codes == [415] * 10
        assert _hits(admin_sql, tenant, TENANT_SCOPE) == 20
        quiet_codes = [(await _write(client, quiet)).status_code for _ in range(5)]
        assert quiet_codes == [415] * 5
        refused = await _write(client, quiet)
        assert refused.status_code == 429
        assert "this tenant" in refused.json()["detail"]
    assert _hits(admin_sql, tenant, f"key:{quiet_info.prefix}") == 6  # the refused one counts


async def test_the_window_rolls_over_and_a_late_request_never_resets_a_newer_one(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    sessions = sessions_for("api")
    limits: dict[str, Any] = {"window_s": 1, "caller_limit": 1, "tenant_limit": 0}
    assert (await check_write(sessions, tenant, DEV_SCOPE, **limits)).allowed
    refused = await check_write(sessions, tenant, DEV_SCOPE, **limits)
    assert not refused.allowed
    assert refused.limit == "caller"
    assert refused.retry_after_s == 1
    await asyncio.sleep(1.05)  # past the end of that one-second window
    assert (await check_write(sessions, tenant, DEV_SCOPE, **limits)).allowed
    assert _hits(admin_sql, tenant, DEV_SCOPE) == 1

    # A stored window later than the request's own (a request whose transaction started just
    # before a concurrent rollover): counted in the newer window, not reset to the older one.
    admin_sql.execute(
        "UPDATE rate_limits SET window_start = window_start + interval '1 hour', hits = 1"
        " WHERE tenant_id = %s AND scope = %s",
        (tenant, DEV_SCOPE),
    )
    late = await check_write(sessions, tenant, DEV_SCOPE, **{**limits, "caller_limit": 5})
    assert late.allowed
    assert _hits(admin_sql, tenant, DEV_SCOPE) == 2


@pytest.fixture
async def wide_api_sessions(db: Db) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(db.url("api"), pool_size=10, max_overflow=0)
    yield session_factory(engine)
    await engine.dispose()


async def test_concurrent_writes_are_each_counted_once(
    wide_api_sessions: async_sessionmaker[AsyncSession],
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
) -> None:
    tenant = new_tenant()
    decisions = await asyncio.gather(
        *(
            check_write(
                wide_api_sessions,
                tenant,
                DEV_SCOPE,
                window_s=3600,
                caller_limit=10,
                tenant_limit=1000,
            )
            for _ in range(25)
        )
    )
    assert sum(d.allowed for d in decisions) == 10
    assert _hits(admin_sql, tenant, DEV_SCOPE) == 25
    # Only the allowed ones reached the tenant counter.
    assert _hits(admin_sql, tenant, TENANT_SCOPE) == 10


async def test_the_limiter_fails_open_with_a_log_line(
    db: Db,
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    caplog: pytest.LogCaptureFixture,
) -> None:
    tenant = new_tenant()
    caplog.set_level(logging.WARNING, logger="intake_api.ratelimit")
    limits: dict[str, Any] = {"window_s": 60, "caller_limit": 1, "tenant_limit": 1}

    # Unreachable database: transient, a warning.
    url = make_url(db.url("api")).set(port=1)
    engine = create_async_engine(url, connect_args={"connect_timeout": 2})
    try:
        down = await check_write(session_factory(engine), tenant, DEV_SCOPE, **limits)
    finally:
        await engine.dispose()
    assert down.allowed
    assert any(
        r.levelno == logging.WARNING and "database unavailable" in r.getMessage()
        for r in caplog.records
    )

    # A refusal (a role without rights on rate_limits stands in for a misconfiguration): an
    # error, so turned-off limits don't go unnoticed.
    caplog.clear()
    for _ in range(3):
        refused = await check_write(sessions_for("parse_driver"), tenant, DEV_SCOPE, **limits)
        assert refused.allowed
    assert any(
        r.levelno == logging.ERROR and "database refused" in r.getMessage() for r in caplog.records
    )


async def test_limits_of_zero_are_off_and_touch_no_database() -> None:
    def no_database(**_: Any) -> AsyncSession:
        raise AssertionError("the database was used")

    decision = await check_write(
        no_database,  # type: ignore[arg-type]
        uuid4(),
        DEV_SCOPE,
        window_s=60,
        caller_limit=0,
        tenant_limit=0,
    )
    assert decision.allowed


def test_the_caller_scope_names_the_key_the_account_or_the_dev_tenant() -> None:
    user = uuid4()

    def request(**state: object) -> Any:
        return SimpleNamespace(state=SimpleNamespace(**state))

    assert caller_scope(request(api_key_prefix="abcdefgh")) == "key:abcdefgh"
    assert caller_scope(request(web_session=SimpleNamespace(user_id=user))) == f"user:{user}"
    assert caller_scope(request()) == DEV_SCOPE


async def test_a_write_over_the_process_cap_is_refused_before_its_body_is_read(
    client_for: ClientFor, new_tenant: Callable[[], UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    reads = 0

    async def held_read(request: Any, max_bytes: int) -> tuple[bytes, str | None]:
        nonlocal reads
        reads += 1
        entered.set()
        await release.wait()
        raise HTTPException(415, "refused by the test")

    monkeypatch.setattr(documents, "_read_single_file", held_read)
    settings = api_settings(dev_tenant_id=new_tenant(), write_concurrency=1)
    async with client_for(settings) as client:
        first = asyncio.create_task(_write(client))
        await asyncio.wait_for(entered.wait(), 5)
        busy = await _write(client)
        assert busy.status_code == 503, busy.text
        assert busy.headers["retry-after"] == "1"
        email = await client.post(
            "/emails", content=b"x", headers={"content-type": "message/rfc822"}
        )
        assert email.status_code == 503  # one cap over both write routes
        release.set()
        assert (await first).status_code == 415
        assert reads == 1
        # The slot is free again once the first write has finished, whatever its outcome.
        entered.clear()
        second = asyncio.create_task(_write(client))
        await asyncio.wait_for(entered.wait(), 5)
        second_result = await second
        assert second_result.status_code == 415
        assert reads == 2


async def test_a_charge_of_several_writes_is_all_or_nothing(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Review of 2026-12-26 (Low): several writes are counted in one transaction, and a refused
    charge is rolled back whole; one refused write still counts, as before."""
    tenant = new_tenant()
    sessions = sessions_for("api")
    limits: dict[str, Any] = {"window_s": 3600, "caller_limit": 5, "tenant_limit": 6}
    assert (await check_write(sessions, tenant, DEV_SCOPE, **limits, writes=4)).allowed
    assert _hits(admin_sql, tenant, DEV_SCOPE) == 4
    assert _hits(admin_sql, tenant, TENANT_SCOPE) == 4
    over = await check_write(sessions, tenant, DEV_SCOPE, **limits, writes=2)
    assert not over.allowed and over.limit == "caller"
    assert _hits(admin_sql, tenant, DEV_SCOPE) == 4  # rolled back, not 6
    assert _hits(admin_sql, tenant, TENANT_SCOPE) == 4
    # Over the tenant's limit: the caller's part of the same charge is rolled back too.
    other = await check_write(sessions, tenant, "key:abcdefgh", **limits, writes=3)
    assert not other.allowed and other.limit == "tenant"
    assert _hits(admin_sql, tenant, "key:abcdefgh") is None
    assert _hits(admin_sql, tenant, TENANT_SCOPE) == 4
    assert (await check_write(sessions, tenant, DEV_SCOPE, **limits, writes=0)).allowed
    assert _hits(admin_sql, tenant, DEV_SCOPE) == 4
