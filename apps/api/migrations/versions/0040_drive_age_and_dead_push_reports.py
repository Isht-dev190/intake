"""A backlog age for the Drive outbox, and one report per dead push (follow-up 961; 6.6).

- `intake_drive_files_pending_age() RETURNS (pending, oldest)`, `maintenance` only: how many
  `drive_files` rows wait and how old the oldest is, across tenants by design, for the
  queue-age alert (`maintenance.queue_age`), as `intake_sheets_pending_age` (migration 0025) is
  for `sheet_exports`. A count and an age only: no tenant, output or document. Its owner reads
  the table through the policy migration 0036 made for `intake_drive_outputs_due`.
- `exports.reported_dead_at`: when the end of a push that won't be retried was claimed for its
  one Sentry report, by whichever process ended it. The deliver worker sets it with the write
  that buries the push (`ExportJob._bury`, `_fail`; UPDATE on that column granted to `deliver`),
  maintenance through the definer below. Both lock the export row first, so a worker thought
  lost that fails after maintenance ended its job finds the claim and doesn't report again.
- `intake_end_stalled_export(uuid)` (migration 0038) replaced. The checks, the writes and the
  callers are the same; it now also takes that claim, and tells more ends apart:
  - `failed` or `buried`, as before; `already_dead`: the delivery row was dead before (an earlier
    push's), so this push never sent it (not when it was skipped for a disabled endpoint that is
    still disabled, which is the destination's state: `unchanged`); `gone`: the delivery row
    no longer exists. In each case this call took the claim, so the caller reports it.
  - `reported`: it ended (closed or buried here if it wasn't yet), but the claim was already
    taken: nothing to report. A worker that could not write the end could not take the claim
    either, so an outage at that moment can still cost two reports, never none.
  - `unchanged` and `no_job`, as before: nothing to report.

A database at 0039 upgrades in place; existing exports have no claim. Apply it, then restart the
deliver and maintenance workers on the matching code. On the older schema the new deliver worker
sends pushes but can't record one that fails for good (it reports it and the job ends `failed`;
another push sends it), and the new maintenance worker's age check fails; the older workers on
this schema work as before, and may report an end twice.

Revision ID: 0040
Revises: 0039
"""

from alembic import op

revision = "0040"
down_revision = "0039"
branch_labels = None
depends_on = None

AGE_SIGNATURE = "intake_drive_files_pending_age()"
AGE_FUNCTION = """
CREATE FUNCTION intake_drive_files_pending_age()
  RETURNS TABLE (pending bigint, oldest interval)
  LANGUAGE sql
  STABLE
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
  SELECT pg_catalog.count(*), pg_catalog.max(pg_catalog.now() - f.created_at)
  FROM public.drive_files f
  WHERE f.status = 'pending'
$$
"""

# CREATE OR REPLACE keeps the owner and the grants migration 0038 made.
_HEAD = """
CREATE OR REPLACE FUNCTION intake_end_stalled_export(p_export_id uuid)
  RETURNS text
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
"""
_JOB_CHECK = """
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
"""

END_FUNCTION = f"""{_HEAD}
DECLARE
  v_tenant uuid := NULLIF(current_setting('app.tenant_id', true), '')::uuid;
  v_status text;
  v_kind text;
  v_delivery uuid;
  v_reported timestamptz;
  v_row_status text;
  v_row_error text;
  v_endpoint uuid;
  v_rows integer;
  v_outcome text := 'unchanged';
BEGIN{_JOB_CHECK}
  SELECT status, destination_kind, delivery_id, reported_dead_at
    INTO v_status, v_kind, v_delivery, v_reported
    FROM public.exports WHERE id = p_export_id AND tenant_id = v_tenant FOR UPDATE;
  IF NOT FOUND THEN
    RETURN 'unchanged';
  END IF;
  IF v_status = 'queued' THEN
    UPDATE public.exports
       SET status = 'failed', error_class = 'StalledOutOfAttempts', updated_at = now()
     WHERE id = p_export_id AND tenant_id = v_tenant;
    v_outcome := 'failed';
  ELSIF v_status = 'handed_off' AND v_kind = 'webhook' AND v_delivery IS NOT NULL THEN
    UPDATE public.deliveries SET status = 'dead', updated_at = now()
     WHERE id = v_delivery AND tenant_id = v_tenant AND status IN ('pending', 'failed');
    GET DIAGNOSTICS v_rows = ROW_COUNT;
    IF v_rows > 0 THEN
      v_outcome := 'buried';
    ELSE
      SELECT status, last_error_class, endpoint_id INTO v_row_status, v_row_error, v_endpoint
        FROM public.deliveries WHERE id = v_delivery AND tenant_id = v_tenant;
      IF NOT FOUND THEN
        v_outcome := 'gone';
      ELSIF v_row_status = 'dead' AND (
        v_row_error IS DISTINCT FROM 'EndpointDisabled'
        OR EXISTS (
          SELECT 1 FROM public.webhook_endpoints
           WHERE id = v_endpoint AND tenant_id = v_tenant AND enabled
        )
      ) THEN
        v_outcome := 'already_dead';
      END IF;
    END IF;
  END IF;
  IF v_outcome = 'unchanged' THEN
    RETURN v_outcome;
  END IF;
  IF v_reported IS NOT NULL THEN
    RETURN 'reported';
  END IF;
  UPDATE public.exports SET reported_dead_at = now()
   WHERE id = p_export_id AND tenant_id = v_tenant;
  RETURN v_outcome;
END;
$$
"""

# Migration 0038's body, for the downgrade.
END_FUNCTION_0038 = f"""{_HEAD}
DECLARE
  v_tenant uuid := NULLIF(current_setting('app.tenant_id', true), '')::uuid;
  v_status text;
  v_kind text;
  v_delivery uuid;
  v_rows integer;
BEGIN{_JOB_CHECK}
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
    op.execute(AGE_FUNCTION)
    op.execute(f"REVOKE EXECUTE ON FUNCTION {AGE_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {AGE_SIGNATURE} TO maintenance")
    op.execute("ALTER TABLE exports ADD COLUMN reported_dead_at timestamptz")
    op.execute("GRANT UPDATE (reported_dead_at) ON exports TO deliver")
    op.execute(END_FUNCTION)


def downgrade() -> None:
    op.execute(END_FUNCTION_0038)
    # The column's grant goes with it.
    op.execute("ALTER TABLE exports DROP COLUMN reported_dead_at")
    op.execute(f"DROP FUNCTION {AGE_SIGNATURE}")
