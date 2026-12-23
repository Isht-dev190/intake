"""Catalog checks (ADR 0017): forced RLS everywhere, no bypass, grants match the committed list."""

from collections.abc import Iterator

import psycopg
import pytest

from intake_api.dbadmin import libpq_dsn
from tests.conftest import Db

SERVICE_ROLES = ("api", "parse_driver", "extract", "validate", "deliver", "importer", "maintenance")

# The committed grants list (migration 0001). A change to grants changes this test in the same PR.
TRANSITION = {"position", "stage_status", "failed_stage", "updated_at"}
STAGE_RUN = {"outcome", "error_class", "finished_at"}
EXPECTED_TABLE = {
    ("maintenance", "tenants", "SELECT"),
    ("api", "documents", "SELECT"),
    ("api", "documents", "INSERT"),
    ("importer", "documents", "SELECT"),
    ("importer", "documents", "INSERT"),
    *((r, "documents", "SELECT") for r in ("parse_driver", "extract", "validate", "deliver")),
    ("maintenance", "documents", "SELECT"),
    *((r, "artefacts", "SELECT") for r in ("api", "parse_driver", "extract", "validate")),
    ("parse_driver", "artefacts", "INSERT"),
    ("api", "stage_runs", "SELECT"),
    ("maintenance", "stage_runs", "SELECT"),
    *(
        (r, "stage_runs", p)
        for r in ("parse_driver", "extract", "validate", "deliver")
        for p in ("SELECT", "INSERT")
    ),
}
EXPECTED_UPDATE_COLUMNS = {
    ("api", "documents"): TRANSITION | {"generation", "rejected_reason"},
    **{
        (r, "documents"): TRANSITION
        for r in ("parse_driver", "extract", "validate", "deliver", "maintenance")
    },
    **{(r, "stage_runs"): STAGE_RUN for r in ("parse_driver", "extract", "validate", "deliver")},
}


@pytest.fixture
def admin(db: Db) -> Iterator[psycopg.Connection]:
    with psycopg.connect(libpq_dsn(db.admin)) as conn:
        yield conn


def test_every_tenant_table_has_forced_rls(admin: psycopg.Connection) -> None:
    rows = admin.execute("""
        SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
        FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid
        WHERE a.attname = 'tenant_id' AND c.relkind = 'r'
          AND c.relnamespace = 'public'::regnamespace
    """).fetchall()
    assert {r[0] for r in rows} >= {"documents", "artefacts", "stage_runs"}
    assert [r[0] for r in rows if not (r[1] and r[2])] == []


def test_no_service_role_owns_a_table_or_bypasses_rls(admin: psycopg.Connection) -> None:
    owners = admin.execute(
        "SELECT DISTINCT tableowner FROM pg_tables WHERE schemaname = 'public'"
    ).fetchall()
    assert {o[0] for o in owners} == {"migrator"}
    bad = admin.execute(
        "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)"
        " AND (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb)",
        (list(SERVICE_ROLES),),
    ).fetchall()
    assert bad == []
    migrator = admin.execute(
        "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = 'migrator'"
    ).fetchone()
    assert migrator is not None
    assert tuple(migrator) == (False, False)


def test_grants_match_the_committed_list(admin: psycopg.Connection) -> None:
    table = admin.execute(
        "SELECT grantee, table_name, privilege_type FROM information_schema.role_table_grants"
        " WHERE table_schema = 'public' AND grantee = ANY(%s)",
        (list(SERVICE_ROLES),),
    ).fetchall()
    assert set(table) == EXPECTED_TABLE

    columns: dict[tuple[str, str], set[str]] = {}
    for grantee, table_name, column, privilege in admin.execute(
        "SELECT grantee, table_name, column_name, privilege_type"
        " FROM information_schema.column_privileges"
        " WHERE table_schema = 'public' AND grantee = ANY(%s) AND privilege_type = 'UPDATE'",
        (list(SERVICE_ROLES),),
    ).fetchall():
        assert privilege == "UPDATE"
        columns.setdefault((grantee, table_name), set()).add(column)
    assert columns == EXPECTED_UPDATE_COLUMNS
