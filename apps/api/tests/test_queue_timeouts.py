"""S2.1 evidence (ADR 0015 §2.1): every service role runs with Postgres' `statement_timeout`
and `idle_in_transaction_session_timeout` set (migration 0001; first values, not measured), so
no stage, API request or maintenance pass can hold a statement or an open transaction for
ever. Read from the live database each role logs in to."""

import psycopg
import pytest

from intake_api.dbadmin import libpq_dsn
from tests.conftest import Db

SERVICE_ROLES = ("api", "parse_driver", "extract", "validate", "deliver", "importer", "maintenance")


@pytest.mark.parametrize("role", SERVICE_ROLES)
def test_every_service_role_has_postgres_timeouts(db: Db, role: str) -> None:
    with psycopg.connect(libpq_dsn(db.url(role))) as conn:
        statement = conn.execute("SHOW statement_timeout").fetchone()
        idle = conn.execute("SHOW idle_in_transaction_session_timeout").fetchone()
    assert statement == ("15s",)
    assert idle == ("30s",)


_LACKING = """
    SELECT r.rolname FROM pg_roles r
    WHERE r.rolcanlogin AND NOT r.rolsuper AND r.rolname <> 'migrator'
      AND NOT EXISTS (
        SELECT 1 FROM pg_db_role_setting s
        WHERE s.setrole = r.oid AND s.setdatabase = 0
          AND 'statement_timeout=15s' = ANY(s.setconfig)
          AND 'idle_in_transaction_session_timeout=30s' = ANY(s.setconfig))
    ORDER BY 1
"""


def test_no_other_login_role_lacks_the_timeouts(db: Db) -> None:
    """A login role added later without the timeouts fails here, not in production. The admin
    and `migrator` run migrations and bootstraps, not service traffic."""
    with psycopg.connect(libpq_dsn(db.admin)) as conn:
        assert conn.execute(_LACKING).fetchall() == []


def test_a_login_role_without_the_timeouts_is_caught(db: Db) -> None:
    """Negative: the check above finds a role that lacks them (created and rolled back here)."""
    with psycopg.connect(libpq_dsn(db.admin)) as conn:
        conn.execute("CREATE ROLE intake_timeout_probe LOGIN NOSUPERUSER")
        try:
            assert conn.execute(_LACKING).fetchall() == [("intake_timeout_probe",)]
        finally:
            conn.rollback()
