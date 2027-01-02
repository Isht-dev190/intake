"""Tenant names are unique by their key: NFKC, whitespace collapsed, trimmed, lower-cased
(follow-up 570).

`intake-tenants` refused a name already used (`tenants.name_key`, `tenants.NAME_KEY_SQL`), but
only the slug was unique in the schema, so an admin INSERT could repeat a name the web header
shows. A unique expression index now holds the same key as `tenants.NAME_KEY_SQL` (spelled out
here: a migration never imports the code it outlives; a test checks the two agree). Postgres
`lower()` is the database's case mapping under its collation, not Python's `casefold` ("ß"
stays "ß"; with a C or POSIX collation only ASCII folds), so the CLI keeps its own stricter
check too; the index is the backstop for every other writer.

The upgrade refuses when rows already share a key, saying how many groups and tenants clash
(never the names, which may hold anything) and how to list them: which of two tenants keeps its
name is the operator's call, never guessed here. Rename all but one of each group
(`UPDATE tenants SET name = ...` as the admin) and run the upgrade again. Nothing is changed
before the check.

Revision ID: 0032
Revises: 0031
"""

from alembic import op
from sqlalchemy import text

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None

KEY = r"lower(btrim(regexp_replace(normalize(name, NFKC), '\s+', ' ', 'g')))"
INDEX = "tenants_name_key_unique"


def upgrade() -> None:
    row = (
        op.get_bind()
        .execute(
            text(
                "SELECT count(*), coalesce(sum(n), 0) FROM"
                f" (SELECT count(*) AS n FROM tenants GROUP BY {KEY} HAVING count(*) > 1) g"
            )
        )
        .one()
    )
    groups, tenants = int(row[0]), int(row[1])
    if groups:
        raise RuntimeError(
            f"migration 0032: {tenants} tenants in {groups} group(s) share a name once"
            " normalised (NFKC, spaces collapsed, lower case), so the unique index on tenant"
            " names cannot be built. Rename all but one tenant of each group and run the"
            " upgrade again; list them as the admin with"
            f" SELECT {KEY} AS key, array_agg(slug ORDER BY slug) FROM tenants GROUP BY 1"
            " HAVING count(*) > 1. Nothing was changed."
        )
    op.execute(f"CREATE UNIQUE INDEX {INDEX} ON tenants (({KEY}))")


def downgrade() -> None:
    op.execute(f"DROP INDEX {INDEX}")
