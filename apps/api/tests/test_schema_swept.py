"""Follow-up 305: `intake_api.schema.swept_objects` mirrors migration 0026's table exactly, as
the database has it after `intake-db setup`: the same columns in order, types, nullability,
defaults, primary key and foreign key. Read from the catalog of the real test database."""

from collections.abc import Callable
from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy.dialects import postgresql

from intake_api import maintenance, schema
from intake_api.blobstore import UPLOADS
from intake_api.tenancy import tenant_session
from tests.conftest import SessionsFor


@pytest.fixture
def catalog(admin_sql: psycopg.Connection) -> dict[str, tuple[str, bool, bool]]:
    """Column -> (type, nullable, has a default), in column order."""
    rows = admin_sql.execute(
        "SELECT column_name, data_type, is_nullable = 'YES', column_default IS NOT NULL"
        " FROM information_schema.columns WHERE table_schema = 'public'"
        " AND table_name = 'swept_objects' ORDER BY ordinal_position"
    ).fetchall()
    return {name: (kind, nullable, default) for name, kind, nullable, default in rows}


def test_the_columns_match_the_migration(catalog: dict[str, tuple[str, bool, bool]]) -> None:
    table = schema.swept_objects
    assert list(catalog) == [c.name for c in table.columns]
    dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    names = {"UUID": "uuid", "TEXT": "text", "TIMESTAMP WITH TIME ZONE": "timestamp with time zone"}
    for column in table.columns:
        kind, nullable, default = catalog[column.name]
        assert names[column.type.compile(dialect=dialect)] == kind, column.name
        assert column.nullable == nullable, column.name
        # A database default is declared as one (`FetchedValue`), and only then.
        assert (column.server_default is not None) == default, column.name


def test_the_keys_match_the_migration(admin_sql: psycopg.Connection) -> None:
    primary = admin_sql.execute(
        "SELECT a.attname FROM pg_index i JOIN pg_attribute a"
        " ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey)"
        " WHERE i.indrelid = 'public.swept_objects'::regclass AND i.indisprimary"
        " ORDER BY array_position(i.indkey, a.attnum)"
    ).fetchall()
    assert [r[0] for r in primary] == [c.name for c in schema.swept_objects.primary_key.columns]
    foreign = admin_sql.execute(
        "SELECT confrelid::regclass::text, conkey, confkey FROM pg_constraint"
        " WHERE conrelid = 'public.swept_objects'::regclass AND contype = 'f'"
    ).fetchall()
    assert len(foreign) == 1 and foreign[0][0] == "tenants"
    [fk] = schema.swept_objects.foreign_keys
    assert (fk.parent.name, fk.column.table.name, fk.column.name) == ("tenant_id", "tenants", "id")
    assert "swept_objects" in schema.metadata.tables


# -- the sweep's tombstone queries are built on the table (follow-up 305) ----------------------


def test_the_tombstone_queries_are_built_on_the_schema_table() -> None:
    tenant = UUID("00000000-0000-4000-8000-00000000abcd")
    record = maintenance._record_swept(tenant, UPLOADS, "k")
    prune = maintenance._prune_swept(60)
    wait = maintenance._swept_wait(UPLOADS, "k")
    assert record.table is schema.swept_objects
    assert prune.table is schema.swept_objects
    assert wait.get_final_froms() == [schema.swept_objects]
    dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    assert "ON CONFLICT (tenant_id, bucket, blob_key) DO UPDATE" in str(
        record.compile(dialect=dialect)
    )


async def test_the_tombstone_queries_record_wait_and_prune_under_the_tenant_policy(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """A second record of the same key restarts its window (one row); the wait reads the rest
    of the window as the writer, and only the tenant's own record (RLS); the prune keeps a
    young record. Negatives: no record, or another tenant's, is the whole window."""
    owner, other = new_tenant(), new_tenant()
    key = f"{owner}/{uuid4().hex}"
    maint = sessions_for("maintenance")
    for _ in range(2):
        async with tenant_session(maint, owner) as session, session.begin():
            await session.execute(maintenance._record_swept(owner, UPLOADS, key))
    rows = admin_sql.execute(
        "SELECT count(*) FROM swept_objects WHERE blob_key = %s", (key,)
    ).fetchone()
    assert rows == (1,)

    api = sessions_for("api")
    window = maintenance.SWEPT_WINDOW_S
    assert window - 10 <= await maintenance.swept_wait_s(api, owner, UPLOADS, key) <= window
    admin_sql.execute(
        "UPDATE swept_objects SET swept_at = now() - make_interval(secs => 100)"
        " WHERE blob_key = %s",
        (key,),
    )
    left = await maintenance.swept_wait_s(api, owner, UPLOADS, key)
    assert window - 100 - 10 <= left <= window - 100
    assert await maintenance.swept_wait_s(api, other, UPLOADS, key) == window
    assert await maintenance.swept_wait_s(api, owner, UPLOADS, f"{owner}/none") == window

    async with tenant_session(maint, owner) as session, session.begin():
        await session.execute(maintenance._prune_swept(2 * window))
    assert admin_sql.execute(
        "SELECT count(*) FROM swept_objects WHERE blob_key = %s", (key,)
    ).fetchone() == (1,)
    async with tenant_session(maint, owner) as session, session.begin():
        await session.execute(maintenance._prune_swept(50))
    assert admin_sql.execute(
        "SELECT count(*) FROM swept_objects WHERE blob_key = %s", (key,)
    ).fetchone() == (0,)
