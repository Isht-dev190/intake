"""A Drive revoke's deadline stored at the disconnect, and retention of finished Sheets revokes.

- Follow-up 174 (wave 26 review, M2): `drive_connections.revoke_deadline_at`, when a queued
  revoke ends unrevoked if no poller has run it. The API sets it at the disconnect from its own
  `INTAKE_DRIVE_REVOKE_DEADLINE_S` (`DriveSettings.revoke_deadline_s`), so the deadline is fixed
  then: a later change of the setting moves only new disconnects, and the maintenance worker's
  pass reads the row instead of a setting of its own that could differ from the API's.
  Pending revokes queued before this migration get `disconnected_at` plus 86 400 s, the
  setting's default (a deployment that ran another value had it on the API only; the default is
  what the maintenance pass of 0033 used unless set there too). Two CHECKs:
  `drive_connections_revoke_deadline_floor` keeps a stored deadline at least 600 s after the
  disconnect (the setting's lower bound, which `intake_expire_drive_revokes(deadline_s)` of 0033
  enforced as an argument; the floor is on the column now, so no caller can shorten one), and
  `drive_connections_revoke_deadline_pending` makes every pending revoke carry one, so none is
  left with no deadline. `intake_expire_drive_revokes()` replaces the 0033 function: no argument,
  it compares `revoke_deadline_at` with now, and is otherwise the same (maintenance only, IDs
  only, a revoke a poller holds left to it). `api` may update the column.
- Follow-up 168: `sheets_revokes` (migration 0033) keeps every revoke a disconnect queued, and no
  service role may delete one, so finished rows (`revoked`, `failed`, `superseded`,
  `skipped_shared`) stayed for good. `intake_prune_sheets_revokes(keep_s, max_rows)` deletes
  every tenant's finished revokes whose `finished_at` is more than `keep_s` ago, as
  `intake_prune_swept_objects` (migration 0033) does for `swept_objects`:
  - Only `maintenance` may call it (`maintenance.prune_sheets_revokes`, scheduled by the
    maintenance worker); it returns a count only, never a row or a token.
  - It refuses a keep window under `KEEP_FLOOR` (1 day), and the owner's delete policy has the
    same floor, so a wrong argument can't delete a revoke that finished today.
  - A `pending` revoke is never deleted: it holds a token whose grant Google may still honour.
  - A tenant's newest revoke is kept whatever its age: `GET /integrations/google-sheets` shows
    it (`sheets._latest_revoke`, newest by `created_at`, then `id`), and a `failed` or
    `skipped_shared` one tells the person to remove the access by hand. Pruning only older ones
    leaves what the screen shows unchanged and bounds the table at one row per tenant plus the
    window.
  - At most `max_rows` rows a call (1 to `MAX_ROWS`), oldest first; the rest go on the next.
  Two permissive policies for the owner (`migrator`), which the function runs as:
  `owner_reads_finished` (finished revokes; `owner_lists_due` of 0033 already shows it pending
  ones, which the newer-row check needs) and `owner_prunes_finished` (finished revokes past the
  floor). They add to the tenant policy, which still lets the owner act on one tenant's rows
  with that tenant set, as on every table it owns. Made RESTRICTIVE instead (review L1) they
  would grant nothing: with no tenant set no permissive policy lets the owner see or delete
  another tenant's finished rows, so the prune would delete nothing, and a restrictive SELECT
  would also hide the pending rows `intake_sheets_revokes_due` and the 0033 downgrade read. No
  migration deletes these rows as the owner.

Same definer hygiene as migration 0002: qualified names, `pg_temp` last, EXECUTE revoked from
PUBLIC. The downgrade restores 0033's `intake_expire_drive_revokes(integer)` and drops the
column, its CHECKs and its grant (pending revokes then count from `disconnected_at` again), and
drops the prune function and its two policies; Sheets revokes already pruned stay pruned.

Revision ID: 0034
Revises: 0033
"""

import importlib.util
from pathlib import Path

from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None

PUBLIC_SAMPLES = "00000000-0000-4000-8000-000000000001"  # intake_api.tenancy
REVOKE_DEADLINE_CLASS = "RevokeDeadline"  # intake_api.drive.REVOKE_DEADLINE_CLASS
DEADLINE_DEFAULT_S = 86_400  # DriveSettings.revoke_deadline_s's default
DEADLINE_FLOOR_S = 600  # DriveSettings.revoke_deadline_s's lower bound
KEEP_FLOOR_S = 86_400  # maintenance.SHEETS_REVOKE_KEEP_FLOOR_S
KEEP_FLOOR = "1 day"
MAX_ROWS = 10_000  # maintenance.SHEETS_REVOKE_PRUNE_MAX_ROWS
OLD_EXPIRE_SIGNATURE = "intake_expire_drive_revokes(integer)"
EXPIRE_SIGNATURE = "intake_expire_drive_revokes()"
PRUNE_SIGNATURE = "intake_prune_sheets_revokes(integer, integer)"

EXPIRE_FUNCTION = f"""
CREATE FUNCTION intake_expire_drive_revokes()
  RETURNS TABLE (tenant_id uuid, connection_id uuid)
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_tenants uuid[];
  v_ids uuid[];
BEGIN
  -- The deadline the disconnect stored (at least 600 s after it, a CHECK). A revoke a poller
  -- holds is left to it: `next_poll_at` is ahead only under a poller's claim or its backoff.
  WITH due AS (
    SELECT c.id FROM public.drive_connections c
    WHERE c.revoke_status = 'pending'
      AND c.revoke_deadline_at < pg_catalog.now()
      AND c.next_poll_at <= pg_catalog.now()
      AND c.tenant_id <> '{PUBLIC_SAMPLES}'::uuid
    ORDER BY c.revoke_deadline_at
    LIMIT 1000
    FOR UPDATE SKIP LOCKED
  ), expired AS (
    UPDATE public.drive_connections c
       SET revoke_status = 'expired', last_error_class = '{REVOKE_DEADLINE_CLASS}',
           poll_lease = NULL, updated_at = pg_catalog.now()
      FROM due
     WHERE c.id = due.id
    RETURNING c.tenant_id, c.id
  )
  SELECT pg_catalog.array_agg(e.tenant_id), pg_catalog.array_agg(e.id)
    INTO v_tenants, v_ids
    FROM expired e;
  IF v_ids IS NULL THEN
    RETURN;
  END IF;
  -- A second statement, so it sees the rows marked `expired` above (the token policy, 0033).
  DELETE FROM public.drive_tokens t
   WHERE t.connection_id = ANY (v_ids);
  RETURN QUERY SELECT u.tenant_id, u.connection_id
    FROM ROWS FROM (pg_catalog.unnest(v_tenants), pg_catalog.unnest(v_ids))
      AS u (tenant_id, connection_id);
END;
$$
"""

PRUNE_FUNCTION = f"""
CREATE FUNCTION intake_prune_sheets_revokes(p_keep_s integer, p_max_rows integer)
  RETURNS bigint
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_deleted bigint;
BEGIN
  IF p_keep_s IS NULL OR p_keep_s < {KEEP_FLOOR_S} THEN
    RAISE EXCEPTION 'finished Sheets revokes are kept at least {KEEP_FLOOR}'
      USING ERRCODE = 'invalid_parameter_value';
  END IF;
  IF p_max_rows IS NULL OR p_max_rows < 1 OR p_max_rows > {MAX_ROWS} THEN
    RAISE EXCEPTION 'a prune deletes 1 to {MAX_ROWS} rows'
      USING ERRCODE = 'invalid_parameter_value';
  END IF;
  -- The tenant's newest revoke stays: the Sheets status shows it (sheets._latest_revoke).
  DELETE FROM public.sheets_revokes r
   WHERE r.id IN (
     SELECT o.id FROM public.sheets_revokes o
      WHERE o.status <> 'pending'
        AND o.finished_at < pg_catalog.now() - pg_catalog.make_interval(secs => p_keep_s)
        AND EXISTS (
          SELECT 1 FROM public.sheets_revokes n
           WHERE n.tenant_id = o.tenant_id
             AND (n.created_at, n.id) > (o.created_at, o.id))
      ORDER BY o.finished_at
      LIMIT p_max_rows)
     AND r.status <> 'pending';
  GET DIAGNOSTICS v_deleted = ROW_COUNT;
  RETURN v_deleted;
END;
$$
"""


def _migration_0033_expire_function() -> str:
    """Migration 0033's `intake_expire_drive_revokes(integer)`, as it created it (the downgrade
    restores it exactly, as migration 0027 does for 0022's function)."""
    path = Path(__file__).with_name("0033_wave24_followups.py")
    spec = importlib.util.spec_from_file_location("intake_migration_0033", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("migration 0033 not found")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return str(module.EXPIRE_FUNCTION)


def _function(body: str, signature: str, role: str) -> None:
    op.execute(body)
    op.execute(f"REVOKE EXECUTE ON FUNCTION {signature} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {role}")


def upgrade() -> None:
    # 174: the deadline on the row. RLS is forced on the table, for its owner too; lifted for
    # the backfill only, as in migrations 0018, 0028 and 0033.
    op.execute("ALTER TABLE drive_connections ADD COLUMN revoke_deadline_at timestamptz")
    op.execute("ALTER TABLE drive_connections NO FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        UPDATE drive_connections
           SET revoke_deadline_at = disconnected_at + interval '{DEADLINE_DEFAULT_S} seconds'
         WHERE revoke_status = 'pending'
    """)
    op.execute("ALTER TABLE drive_connections FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        ALTER TABLE drive_connections
          ADD CONSTRAINT drive_connections_revoke_deadline_floor
            CHECK (revoke_deadline_at IS NULL OR (disconnected_at IS NOT NULL
              AND revoke_deadline_at >= disconnected_at + interval '{DEADLINE_FLOOR_S} seconds')),
          ADD CONSTRAINT drive_connections_revoke_deadline_pending
            CHECK (revoke_status IS DISTINCT FROM 'pending' OR revoke_deadline_at IS NOT NULL)
    """)
    op.execute("GRANT UPDATE (revoke_deadline_at) ON drive_connections TO api")
    op.execute(f"DROP FUNCTION {OLD_EXPIRE_SIGNATURE}")
    _function(EXPIRE_FUNCTION, EXPIRE_SIGNATURE, "maintenance")

    # 168
    op.execute(
        "CREATE POLICY owner_reads_finished ON sheets_revokes FOR SELECT TO migrator"
        " USING (status <> 'pending')"
    )
    op.execute(
        "CREATE POLICY owner_prunes_finished ON sheets_revokes FOR DELETE TO migrator"
        f" USING (status <> 'pending' AND finished_at < now() - interval '{KEEP_FLOOR}')"
    )
    _function(PRUNE_FUNCTION, PRUNE_SIGNATURE, "maintenance")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {PRUNE_SIGNATURE}")
    op.execute("DROP POLICY owner_prunes_finished ON sheets_revokes")
    op.execute("DROP POLICY owner_reads_finished ON sheets_revokes")
    op.execute(f"DROP FUNCTION {EXPIRE_SIGNATURE}")
    _function(_migration_0033_expire_function(), OLD_EXPIRE_SIGNATURE, "maintenance")
    # Dropping the column drops its CHECKs and its column grant.
    op.execute("ALTER TABLE drive_connections DROP COLUMN revoke_deadline_at")
