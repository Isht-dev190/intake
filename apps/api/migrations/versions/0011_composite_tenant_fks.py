"""Composite tenant foreign keys (follow-up 42).

Seven foreign keys between tenant tables named only the parent's `id`. Postgres checks a
foreign key with RLS off, so a buggy writer acting for one tenant could point a row at another
tenant's stage run, artefact, extraction run or validation result: the insert succeeded, the
link then blocked deleting that row, and the insert's outcome told the writer whether a guessed
ID existed in another tenant. Each key now names `(tenant_id, x_id)` and references the parent's
`(tenant_id, id)`, so the database refuses a link across tenants. The parents get the
`UNIQUE (tenant_id, id)` a composite key needs (documents and review_tasks already have it).

Existing data is checked first: if any row already links to another tenant's row, the upgrade
stops with the count per key and changes nothing; it never drops or rewrites rows. The check
needs to see every tenant, and `migrator` (the tables' owner, never BYPASSRLS) is exempt from
RLS only while it is not forced, so FORCE is off inside this migration's transaction for the
check and for the key changes, and back on before it ends. The key changes need it too: adding a
foreign key validates the existing rows as the owner under RLS, so with FORCE on the parent rows
look absent and the upgrade (or downgrade) fails on any database with linked rows
(test_migrations.py, the 0010 downgrade test, runs both with data).

ON DELETE and ON UPDATE stay NO ACTION, as before. MATCH SIMPLE (the default) leaves a row with
a NULL `x_id` unchecked, as before. Downgrade restores the single-column keys under their old
names and drops the added unique constraints.

Revision ID: 0011
Revises: 0010
"""

from collections.abc import Iterator
from contextlib import contextmanager

from alembic import op
from sqlalchemy import text

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

# (table, column, referenced table): the seven keys of follow-up 42.
KEYS = [
    ("extraction_runs", "stage_run_id", "stage_runs"),
    ("extraction_runs", "parse_artefact_id", "artefacts"),
    ("validation_results", "stage_run_id", "stage_runs"),
    ("validation_results", "extraction_run_id", "extraction_runs"),
    ("validation_results", "parse_artefact_id", "artefacts"),
    ("review_tasks", "stage_run_id", "stage_runs"),
    ("review_tasks", "validation_result_id", "validation_results"),
]
# Referenced tables that lack UNIQUE (tenant_id, id) before this migration.
PARENTS = ["stage_runs", "artefacts", "extraction_runs", "validation_results"]


def _old_name(table: str, column: str) -> str:
    return f"{table}_{column}_fkey"  # Postgres's default name, as migrations 0003, 0004, 0006 got


def _new_name(table: str, column: str) -> str:
    return f"{table}_tenant_id_{column}_fkey"  # the style of the existing document keys


def _unique_name(table: str) -> str:
    return f"{table}_tenant_id_id_key"


TABLES = sorted({t for t, _, _ in KEYS} | {p for _, _, p in KEYS})


@contextmanager
def _force_off() -> Iterator[None]:
    """FORCE ROW LEVEL SECURITY off on every table of the keys, so the owner sees every tenant;
    back on at the end. On an error the migration's transaction rolls back, FORCE included."""
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    yield
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def _cross_tenant_links() -> list[str]:
    """Each key with rows that link to another tenant's row, with the count (FORCE off)."""
    found = []
    connection = op.get_bind()
    for table, column, parent in KEYS:
        count = connection.execute(
            text(
                f"SELECT count(*) FROM {table} c JOIN {parent} p ON p.id = c.{column}"
                " WHERE p.tenant_id <> c.tenant_id"
            )
        ).scalar_one()
        if count:
            found.append(f"{table}.{column} -> {parent}: {count} row(s)")
    return found


def upgrade() -> None:
    with _force_off():
        found = _cross_tenant_links()
        if found:
            raise RuntimeError(
                "migration 0011: rows link to another tenant's row, so the composite tenant keys"
                " can't be added. Nothing was changed. Fix or remove these rows first: "
                + "; ".join(found)
            )
        for table in PARENTS:
            op.execute(
                f"ALTER TABLE {table} ADD CONSTRAINT {_unique_name(table)} UNIQUE (tenant_id, id)"
            )
        for table, column, parent in KEYS:
            op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {_old_name(table, column)}")
            op.execute(
                f"ALTER TABLE {table} ADD CONSTRAINT {_new_name(table, column)}"
                f" FOREIGN KEY (tenant_id, {column}) REFERENCES {parent} (tenant_id, id)"
            )


def downgrade() -> None:
    with _force_off():
        for table, column, parent in reversed(KEYS):
            op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {_new_name(table, column)}")
            op.execute(
                f"ALTER TABLE {table} ADD CONSTRAINT {_old_name(table, column)}"
                f" FOREIGN KEY ({column}) REFERENCES {parent} (id)"
            )
        for table in reversed(PARENTS):
            op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {_unique_name(table)}")
