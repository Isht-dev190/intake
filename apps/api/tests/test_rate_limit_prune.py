"""Ended rate-limit windows are deleted (follow-up 540; `maintenance.prune_rate_limits`,
migration 0031), against real Postgres: every tenant's ended counters of each kind go, a live
window or one inside the margin never does, batches and the pass are bounded, a deleted counter
starts again at 1, and `maintenance` deletes under the tenant policy only, reading no count;
no other role may delete."""

from collections.abc import Callable
from uuid import UUID

import psycopg
import pytest
from pydantic_settings import BaseSettings
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from intake_api import maintenance
from intake_api.drive import DriveSettings
from intake_api.maintenance import RATE_LIMIT_MARGIN_S, prune_rate_limits
from intake_api.ratelimit import (
    DEV_SCOPE,
    MAX_WINDOW_S,
    TENANT_SCOPE,
    callback_scope,
    check_write,
    mailbox_scope,
    read_scope,
)
from intake_api.settings import Settings
from intake_api.sheets import SheetsSettings
from intake_api.tenancy import tenant_session
from tests.conftest import SessionsFor

KEEP_S = MAX_WINDOW_S + RATE_LIMIT_MARGIN_S
# Seconds before now each row's window started.
LIVE = 0
INSIDE_MARGIN = KEEP_S - 120
ENDED = KEEP_S + 120
LONG_ENDED = 30 * 24 * 3600


def _put(admin_sql: psycopg.Connection, tenant: UUID, scope: str, age_s: int) -> None:
    admin_sql.execute(
        "INSERT INTO rate_limits (tenant_id, scope, window_start, hits)"
        " VALUES (%s, %s, now() - make_interval(secs => %s), 3)",
        (tenant, scope, age_s),
    )


def _scopes(admin_sql: psycopg.Connection, tenant: UUID) -> set[str]:
    rows = admin_sql.execute("SELECT scope FROM rate_limits WHERE tenant_id = %s", (tenant,))
    return {row[0] for row in rows}


def test_no_window_setting_can_outlast_the_prune_bound() -> None:
    """A window longer than `MAX_WINDOW_S` would let the pass delete a live count."""
    fields: list[tuple[type[BaseSettings], str]] = [
        (Settings, "rate_limit_window_s"),
        (DriveSettings, "callback_window_s"),
        (SheetsSettings, "callback_window_s"),
    ]
    for model, name in fields:
        bounds = [m.le for m in model.model_fields[name].metadata if hasattr(m, "le")]
        assert bounds and max(bounds) <= MAX_WINDOW_S, (model.__name__, name)
    window_fields = {
        (model.__name__, name)
        for model in (Settings, DriveSettings, SheetsSettings)
        for name in model.model_fields
        if "window_s" in name
    }
    assert window_fields == {(m.__name__, n) for m, n in fields}


async def test_deletes_only_ended_windows_of_every_tenant_and_kind(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    a, b = new_tenant(), new_tenant()
    ended_a = {
        read_scope(DEV_SCOPE),
        read_scope(TENANT_SCOPE),
        callback_scope("drive", "203.0.113.7"),
        callback_scope("sheets", "2001:db8::1"),
        mailbox_scope("receipts"),
        "key:abcdefgh",
    }
    for scope in ended_a:
        _put(admin_sql, a, scope, ENDED)
    _put(admin_sql, a, "user:00000000-0000-4000-8000-0000000000aa", LONG_ENDED)
    kept_a = {DEV_SCOPE: LIVE, TENANT_SCOPE: INSIDE_MARGIN, "key:bcdefghi": INSIDE_MARGIN}
    for scope, age in kept_a.items():
        _put(admin_sql, a, scope, age)
    _put(admin_sql, b, callback_scope("drive", "198.51.100.9"), ENDED)
    _put(admin_sql, b, TENANT_SCOPE, LIVE)

    # Other tests in this database may have left ended rows of their own tenants: at least these.
    assert await prune_rate_limits(sessions_for("maintenance")) >= len(ended_a) + 2
    assert _scopes(admin_sql, a) == set(kept_a)
    assert _scopes(admin_sql, b) == {TENANT_SCOPE}
    # The counts of the rows kept are untouched.
    hits = admin_sql.execute(
        "SELECT DISTINCT hits FROM rate_limits WHERE tenant_id IN (%s, %s)", (a, b)
    ).fetchall()
    assert hits == [(3,)]
    # Nothing left to do: a second pass deletes nothing.
    assert await prune_rate_limits(sessions_for("maintenance")) == 0


async def test_a_deleted_counter_starts_again_at_one(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    _put(admin_sql, tenant, DEV_SCOPE, ENDED)
    assert await prune_rate_limits(sessions_for("maintenance")) >= 1
    decision = await check_write(
        sessions_for("api"), tenant, DEV_SCOPE, window_s=60, caller_limit=1, tenant_limit=0
    )
    assert decision.allowed
    row = admin_sql.execute(
        "SELECT hits FROM rate_limits WHERE tenant_id = %s AND scope = %s", (tenant, DEV_SCOPE)
    ).fetchone()
    assert row == (1,)


async def test_batches_and_the_pass_are_bounded(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With one tenant in view, a limit of 5 over 7 ended rows leaves exactly 2."""
    tenant = new_tenant()
    for i in range(7):
        _put(admin_sql, tenant, f"imap:box-{i}", ENDED)
    monkeypatch.setattr(
        maintenance,
        "_TENANT_IDS",
        text("SELECT CAST(:t AS uuid) AS id").bindparams(t=str(tenant)),
    )
    assert await prune_rate_limits(sessions_for("maintenance"), batch=3, limit=5) == 5
    assert len(_scopes(admin_sql, tenant)) == 2
    assert await prune_rate_limits(sessions_for("maintenance"), batch=3, limit=5) == 2
    assert _scopes(admin_sql, tenant) == set()


async def test_maintenance_deletes_under_the_tenant_policy_only(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Negative: in one tenant's transaction, another tenant's ended rows are out of reach,
    and `maintenance` can neither read a count nor change one."""
    a, b = new_tenant(), new_tenant()
    _put(admin_sql, a, DEV_SCOPE, ENDED)
    _put(admin_sql, b, DEV_SCOPE, ENDED)
    sessions = sessions_for("maintenance")
    async with tenant_session(sessions, a) as session, session.begin():
        result = await session.execute(
            text("DELETE FROM rate_limits WHERE window_start < now() - interval '1 hour'")
        )
        assert result.rowcount == 1
    assert _scopes(admin_sql, a) == set()
    assert _scopes(admin_sql, b) == {DEV_SCOPE}
    for statement in (
        "SELECT hits FROM rate_limits",
        "UPDATE rate_limits SET window_start = now()",
        "INSERT INTO rate_limits (tenant_id, scope, window_start, hits)"
        " VALUES (CAST(:t AS uuid), 'dev', now(), 1)",
    ):
        with pytest.raises(DBAPIError) as refused:
            async with tenant_session(sessions, b) as session, session.begin():
                await session.execute(text(statement), {"t": str(b)})
        assert getattr(refused.value.orig, "sqlstate", None) == "42501", statement
    assert _scopes(admin_sql, b) == {DEV_SCOPE}


@pytest.mark.parametrize("role", ["api", "importer", "exporter", "deliver"])
async def test_no_other_role_deletes_a_counter(
    role: str,
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
) -> None:
    tenant = new_tenant()
    _put(admin_sql, tenant, DEV_SCOPE, ENDED)
    with pytest.raises(DBAPIError) as refused:
        async with tenant_session(sessions_for(role), tenant) as session, session.begin():
            await session.execute(text("DELETE FROM rate_limits"))
    assert getattr(refused.value.orig, "sqlstate", None) == "42501"
    assert _scopes(admin_sql, tenant) == {DEV_SCOPE}
