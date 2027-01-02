"""Google Drive disconnect revokes the grant at Google (S6.2, follow-up 148; ADR 0024, proposed).

Its own migration because migration 0019 had already been pushed (CLAUDE.md §6: never edit a
shipped migration). A database at 0019 upgrades to this one in place; nothing is re-run.

- `drive_connections.revoke_status` (disconnected rows only, a CHECK) is the queued revoke of
  the grant at Google: `pending` from the disconnect until the poller has called Google's
  revoke endpoint and deleted the token, then `revoked`, `failed` (Google refused it or it kept
  failing: the person removes the access by hand), `superseded` (the tenant connected again
  first, so the old token is deleted unrevoked) or `skipped_shared` (the tenant still had a
  live Google Sheets target, which uses the same OAuth client: Google's revoke may end that
  grant too, so the token is deleted unrevoked; ADR 0024 and 0025). The same `next_poll_at`,
  lease and failure count schedule it as a poll. `api` may update it.
- `drive_tokens` rows are now deleted when the revoke ends, not at the disconnect.
- `intake_drive_due(limit)` also returns the connections with a pending revoke; its partial
  index follows. CREATE OR REPLACE keeps the function's owner and grants (`api` only).

Revision ID: 0020
Revises: 0019
"""

from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

PUBLIC_SAMPLES = "00000000-0000-4000-8000-000000000001"  # intake_api.tenancy
REVOKE_STATUSES = ("pending", "revoked", "failed", "superseded", "skipped_shared")


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _due_function(where: str) -> str:
    return f"""
CREATE OR REPLACE FUNCTION intake_drive_due(p_limit integer)
  RETURNS TABLE (tenant_id uuid, connection_id uuid)
  LANGUAGE sql
  STABLE
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
  SELECT c.tenant_id, c.id
  FROM public.drive_connections c
  WHERE {where}
    AND c.next_poll_at <= pg_catalog.now()
    AND c.tenant_id <> '{PUBLIC_SAMPLES}'::uuid
  ORDER BY c.next_poll_at
  LIMIT LEAST(GREATEST(p_limit, 0), 1000)
$$
"""


OLD_DUE = "c.status = 'active'\n    AND c.folder_id IS NOT NULL"
NEW_DUE = "((c.status = 'active' AND c.folder_id IS NOT NULL) OR c.revoke_status = 'pending')"
OLD_INDEX = "status = 'active' AND folder_id IS NOT NULL"
NEW_INDEX = "(status = 'active' AND folder_id IS NOT NULL) OR revoke_status = 'pending'"


def upgrade() -> None:
    op.execute(f"""
        ALTER TABLE drive_connections
          ADD COLUMN revoke_status text CHECK (revoke_status IN ({_in(REVOKE_STATUSES)})),
          ADD CONSTRAINT drive_connections_revoke_check
            CHECK (revoke_status IS NULL OR status = 'disconnected')
    """)
    op.execute("GRANT UPDATE (revoke_status) ON drive_connections TO api")
    op.execute(_due_function(NEW_DUE))
    op.execute("DROP INDEX drive_connections_due")
    op.execute(
        f"CREATE INDEX drive_connections_due ON drive_connections (next_poll_at) WHERE {NEW_INDEX}"
    )


def downgrade() -> None:
    op.execute("DROP INDEX drive_connections_due")
    op.execute(
        f"CREATE INDEX drive_connections_due ON drive_connections (next_poll_at) WHERE {OLD_INDEX}"
    )
    op.execute(_due_function(OLD_DUE))
    # Dropping the column drops its CHECKs and its column grant.
    op.execute("ALTER TABLE drive_connections DROP COLUMN revoke_status")
