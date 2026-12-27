"""Follow-up 305: `intake_api.schema.swept_objects` mirrors migration 0026's table exactly, as
the database has it after `intake-db setup`: the same columns in order, types, nullability,
defaults, primary key and foreign key. Read from the catalog of the real test database."""

import psycopg
import pytest
from sqlalchemy.dialects import postgresql

from intake_api import schema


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
