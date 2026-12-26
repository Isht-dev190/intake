"""Object keys tied to their row's tenant and hash (audit of 2026-12-26, tenancy).

`documents.object_key` and `artefacts.object_key` were free text (migration 0001). Every writer
builds the key with `blobstore.blob_key(tenant_id, sha256)`, but nothing in the database held
them to it: a writer acting for tenant A under RLS could store a row whose key names tenant B's
object and give that object's hash. The parse driver and the extract worker read the whole
bucket and check the bytes only against the row's own `sha256`, so they would read B's file for
A's row (a confused deputy), and the orphan sweep's `_held` assumes a key's prefix names its
owner. A CHECK on each table now requires `object_key = tenant_id::text || '/' || sha256`, the
same string `blob_key` builds (`str(UUID)` and `uuid::text` are both the lowercase hyphenated
form). With it, a row whose hash doesn't match the stored bytes can't name an intact object
either: the store's own check (`BlobCorruptError`) refuses bytes that don't match their key.

Existing data is checked first, as in migration 0011: if any row's key differs from the one its
tenant and hash give, the upgrade stops with the count per table and changes nothing; it never
rewrites keys (the object would have to move with it). The count needs to see every tenant, so
FORCE ROW LEVEL SECURITY is off for it inside this migration's transaction and back on before
it ends. Adding a CHECK validates the existing rows by scanning the table directly, not through
RLS, so the constraints themselves need nothing more.

Downgrade drops the two constraints.

Revision ID: 0018
Revises: 0017
"""

from alembic import op
from sqlalchemy import text

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None

TABLES = ["documents", "artefacts"]
KEY = "object_key = tenant_id::text || '/' || sha256"


def _name(table: str) -> str:
    return f"{table}_object_key_check"


def _mismatched_keys() -> list[str]:
    """Each table with rows whose key isn't `{tenant_id}/{sha256}`, with the count (FORCE off)."""
    found = []
    connection = op.get_bind()
    for table in TABLES:
        count = connection.execute(
            text(f"SELECT count(*) FROM {table} WHERE NOT ({KEY})")
        ).scalar_one()
        if count:
            found.append(f"{table}: {count} row(s)")
    return found


def upgrade() -> None:
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    found = _mismatched_keys()
    if found:
        # The migration's transaction rolls back, FORCE included.
        raise RuntimeError(
            "migration 0018: rows have an object_key other than {tenant_id}/{sha256}, so the"
            " key check can't be added. Nothing was changed. Fix or remove these rows first: "
            + "; ".join(found)
        )
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {_name(table)} CHECK ({KEY})")


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {_name(table)}")
