"""Ending a stalled export job closes its export (follow-up 962; 6.6, ADR 0026).

Maintenance ends a stalled `intake.export` job once it is out of attempts
(`maintenance._handle_stalled_export`). Before this migration that left the export `queued` (no
job left to run it) or its webhook delivery row `pending` or `failed` instead of `dead`, because
the `maintenance` role writes neither `exports` nor `deliveries`. Granting it those tables would
let it change any export or delivery of a tenant it sets; instead one definer does exactly the
two writes the export job itself does on its last attempt (`ExportJob._fail`, `ExportJob._bury`):

- `intake_end_stalled_export(p_export_id uuid) RETURNS text`, `maintenance` only. Under the
  tenant the caller set (`app.tenant_id`), and only while that export's own job is `doing` (the
  job maintenance is about to end; its arguments name the tenant and the export), it:
  - closes a `queued` export as `failed`, error class `StalledOutOfAttempts`, and returns
    `failed`;
  - for a `handed_off` webhook export, sets its delivery row `dead` if it is `pending` or
    `failed` (never a delivered one), and returns `buried` (`unchanged` when the row was
    already delivered or dead);
  - otherwise changes nothing and returns `unchanged` (a Sheets or Drive row is its exporter's;
    a closed export stays closed). No job of its own `doing`: `no_job`, nothing changed.
- It checks that the job is `doing`, not that its worker is gone: maintenance calls it only for
  a job Procrastinate listed as stalled, and the export job's own hand-off treats `failed` as
  final if a slow job resumes. It returns a word only, never a row.
- Same definer hygiene as migration 0002: qualified names, `pg_temp` last, EXECUTE revoked from
  PUBLIC.

Revision ID: 0038
Revises: 0037
"""

from alembic import op

revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None

SIGNATURE = "intake_end_stalled_export(uuid)"
FUNCTION = """
CREATE FUNCTION intake_end_stalled_export(p_export_id uuid)
  RETURNS text
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_tenant uuid := NULLIF(current_setting('app.tenant_id', true), '')::uuid;
  v_status text;
  v_kind text;
  v_delivery uuid;
  v_rows integer;
BEGIN
  IF v_tenant IS NULL THEN
    RAISE EXCEPTION 'no tenant set' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM public.procrastinate_jobs
     WHERE task_name = 'intake.export' AND status = 'doing'
       AND args->>'export_id' = p_export_id::text AND args->>'tenant_id' = v_tenant::text
  ) THEN
    RETURN 'no_job';
  END IF;
  SELECT status, destination_kind, delivery_id INTO v_status, v_kind, v_delivery
    FROM public.exports WHERE id = p_export_id AND tenant_id = v_tenant FOR UPDATE;
  IF NOT FOUND THEN
    RETURN 'unchanged';
  END IF;
  IF v_status = 'queued' THEN
    UPDATE public.exports
       SET status = 'failed', error_class = 'StalledOutOfAttempts', updated_at = now()
     WHERE id = p_export_id AND tenant_id = v_tenant;
    RETURN 'failed';
  END IF;
  IF v_status = 'handed_off' AND v_kind = 'webhook' AND v_delivery IS NOT NULL THEN
    UPDATE public.deliveries SET status = 'dead', updated_at = now()
     WHERE id = v_delivery AND tenant_id = v_tenant AND status IN ('pending', 'failed');
    GET DIAGNOSTICS v_rows = ROW_COUNT;
    IF v_rows > 0 THEN
      RETURN 'buried';
    END IF;
  END IF;
  RETURN 'unchanged';
END;
$$
"""


def upgrade() -> None:
    op.execute(FUNCTION)
    op.execute(f"REVOKE EXECUTE ON FUNCTION {SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {SIGNATURE} TO maintenance")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {SIGNATURE}")
