"""Retention of finished Sheets revokes (follow-up 168, migration 0034), against real Postgres:
`maintenance.prune_sheets_revokes` through the definer `intake_prune_sheets_revokes`. Rows are
arranged as the admin (outside RLS); no token is real, and finished rows hold none."""

from collections.abc import Callable
from uuid import UUID

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from intake_api import maintenance
from tests.conftest import SessionsFor

pytestmark = pytest.mark.anyio

DAY_S = 86_400


def _revoke(
    admin: psycopg.Connection,
    tenant: UUID,
    *,
    created_days_ago: float,
    finished_days_ago: float | None,
    status: str = "revoked",
) -> UUID:
    """One revoke row: finished (no token) `finished_days_ago` ago, or pending (a synthetic
    token) when that is None."""
    pending = finished_days_ago is None
    row = admin.execute(
        "INSERT INTO sheets_revokes (tenant_id, status, refresh_token, created_at, finished_at)"
        " VALUES (%s, %s, %s, now() - make_interval(secs => %s),"
        " CASE WHEN %s THEN NULL ELSE now() - make_interval(secs => %s) END)"
        " RETURNING id",
        (
            tenant,
            "pending" if pending else status,
            "synthetic-refresh-token" if pending else None,
            created_days_ago * DAY_S,
            pending,
            (finished_days_ago or 0) * DAY_S,
        ),
    ).fetchone()
    assert row is not None
    return UUID(str(row[0]))


def _left(admin: psycopg.Connection, ids: list[UUID]) -> set[UUID]:
    rows = admin.execute("SELECT id FROM sheets_revokes WHERE id = ANY(%s)", (ids,)).fetchall()
    return {UUID(str(r[0])) for r in rows}


async def test_the_prune_deletes_old_finished_revokes_of_every_tenant_and_keeps_the_rest(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Across tenants, with no tenant set: a finished revoke past the 30-day keep is deleted
    unless it is its tenant's newest (the Sheets status shows that one); a finished revoke
    inside the window stays, its tenant's newest or not (review M1: one finished 10 days ago
    under a newer one); a pending revoke is never deleted, however old and whether or not it is
    the newest."""
    a, b, c, d = (new_tenant() for _ in range(4))
    pruned = [
        _revoke(admin_sql, a, created_days_ago=60, finished_days_ago=59, status="failed"),
        _revoke(admin_sql, a, created_days_ago=50, finished_days_ago=49, status="superseded"),
        _revoke(admin_sql, b, created_days_ago=45, finished_days_ago=44, status="skipped_shared"),
        _revoke(admin_sql, d, created_days_ago=40, finished_days_ago=40),
    ]
    kept = [
        # a: the newest, itself past the window.
        _revoke(admin_sql, a, created_days_ago=35, finished_days_ago=34, status="failed"),
        # b: finished 10 days ago, inside the window though not b's newest.
        _revoke(admin_sql, b, created_days_ago=11, finished_days_ago=10, status="failed"),
        # b: finished inside the window (newest too), so b's older one goes.
        _revoke(admin_sql, b, created_days_ago=3, finished_days_ago=2),
        # c: a lone old revoke is its tenant's newest.
        _revoke(admin_sql, c, created_days_ago=90, finished_days_ago=89, status="failed"),
        # d: an old pending revoke that is not the newest, and the newest, pending too.
        _revoke(admin_sql, d, created_days_ago=70, finished_days_ago=None),
        _revoke(admin_sql, d, created_days_ago=1, finished_days_ago=None),
    ]

    deleted = await maintenance.prune_sheets_revokes(sessions_for("maintenance"))

    assert deleted >= len(pruned)  # other tests' rows may be old too; ours are checked below
    assert _left(admin_sql, pruned + kept) == set(kept)
    pending = admin_sql.execute(
        "SELECT count(*) FROM sheets_revokes WHERE tenant_id = %s AND status = 'pending'"
        " AND refresh_token IS NOT NULL",
        (d,),
    ).fetchone()
    assert pending == (2,)
    # A second pass finds nothing more of ours.
    await maintenance.prune_sheets_revokes(sessions_for("maintenance"))
    assert _left(admin_sql, kept) == set(kept)


async def test_the_prune_refuses_a_window_under_a_day_and_keeps_what_finished_today(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Negative: the function refuses to keep finished revokes less than a day (the floor is
    inside it and in the owner's delete policy), so a wrong argument can't empty the table; at
    the floor itself it runs, and a revoke that finished hours ago survives."""
    tenant = new_tenant()
    recent = _revoke(admin_sql, tenant, created_days_ago=0.6, finished_days_ago=0.5)
    _revoke(admin_sql, tenant, created_days_ago=0.1, finished_days_ago=0.05)
    assert maintenance.SHEETS_REVOKE_KEEP_FLOOR_S == DAY_S
    for keep_s in (0, 60, DAY_S - 1):
        with pytest.raises(DBAPIError, match="kept at least 1 day"):
            await maintenance.prune_sheets_revokes(sessions_for("maintenance"), keep_s=keep_s)
    async with sessions_for("maintenance")() as session:
        with pytest.raises(DBAPIError, match="kept at least 1 day"):
            await session.execute(text("SELECT intake_prune_sheets_revokes(NULL, 10)"))
    await maintenance.prune_sheets_revokes(sessions_for("maintenance"), keep_s=DAY_S)
    assert _left(admin_sql, [recent]) == {recent}


async def test_only_maintenance_may_prune_and_no_role_deletes_a_revoke_itself(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Negative: every other service role is refused the function, and no role (maintenance
    included) may delete a revoke row directly, even in its own tenant: the definer is the only
    way, with its rules."""
    tenant = new_tenant()
    old = _revoke(admin_sql, tenant, created_days_ago=60, finished_days_ago=59)
    _revoke(admin_sql, tenant, created_days_ago=50, finished_days_ago=49)
    for role in ("api", "deliver", "importer", "parse_driver", "extract", "validate"):
        async with sessions_for(role)() as session:
            with pytest.raises(DBAPIError, match="permission denied"):
                await session.execute(text("SELECT intake_prune_sheets_revokes(2592000, 10)"))
    for role in ("api", "deliver", "maintenance"):
        async with sessions_for(role)() as session:
            await session.execute(
                text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant)}
            )
            with pytest.raises(DBAPIError, match="permission denied"):
                await session.execute(text("DELETE FROM sheets_revokes"))
    assert _left(admin_sql, [old]) == {old}


async def test_one_call_deletes_at_most_max_rows_oldest_first(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Review L6: the cap is the function's argument (`maintenance.SHEETS_REVOKE_PRUNE_MAX_ROWS`
    by default). With `max_rows=1` one call deletes one row, the oldest finished (these finished
    ten years ago, older than anything else in the database); the next call takes the next.
    Negative: a cap of 0, or above the function's bound, is refused."""
    tenant = new_tenant()
    oldest = _revoke(admin_sql, tenant, created_days_ago=3652, finished_days_ago=3651)
    older = _revoke(admin_sql, tenant, created_days_ago=3651, finished_days_ago=3650)
    newest = _revoke(admin_sql, tenant, created_days_ago=1, finished_days_ago=1)
    sessions = sessions_for("maintenance")
    assert await maintenance.prune_sheets_revokes(sessions, max_rows=1) == 1
    assert _left(admin_sql, [oldest, older, newest]) == {older, newest}
    assert await maintenance.prune_sheets_revokes(sessions, max_rows=1) == 1
    assert _left(admin_sql, [oldest, older, newest]) == {newest}
    for max_rows in (0, maintenance.SHEETS_REVOKE_PRUNE_MAX_ROWS + 1):
        with pytest.raises(DBAPIError, match="a prune deletes 1 to 10000 rows"):
            await maintenance.prune_sheets_revokes(sessions, max_rows=max_rows)
