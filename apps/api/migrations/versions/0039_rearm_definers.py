"""The `api` role re-arms dead outbox rows only through definers (follow-up 968; 6.5, 6.6).

The retry routes (`POST /integrations/google-sheets/retry`, `/integrations/google-drive-output/
retry`) set a stopped target's `dead` rows back to `pending`. For that `api` held
UPDATE (status, updated_at) on `sheet_exports` (migration 0021) and `drive_files` (0036), which
also let it mark a pending row `exported`, so it would never be sent, or an exported one
`pending`. This migration takes both grants away and adds one definer per table:

- `intake_rearm_sheet_exports(p_target_id uuid) RETURNS integer` and
  `intake_rearm_drive_files(p_output_id uuid) RETURNS integer`, `api` only. Under the tenant the
  caller set (`app.tenant_id`; refused without one), the target's or output's `dead` rows become
  `pending`; nothing else changes. They return how many. Another tenant's target is 0 rows.
- Same definer hygiene as migration 0002: qualified names, `pg_temp` last, EXECUTE revoked from
  PUBLIC.

Code and schema change together for the two retry routes and
`POST /integrations/google-sheets/sheet` (which re-arms too): each answers 503 on older code after
this migration (permission denied) and on newer code before it (no such function). Apply it, then
restart the API on the new code (docs/runbooks/google-sheets.md). No other route is affected.

Revision ID: 0039
Revises: 0038
"""

from alembic import op

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None

FUNCTIONS = {
    "intake_rearm_sheet_exports": ("p_target_id", "sheet_exports", "target_id"),
    "intake_rearm_drive_files": ("p_output_id", "drive_files", "output_id"),
}


def _function(name: str) -> str:
    parameter, table, column = FUNCTIONS[name]
    return f"""
CREATE FUNCTION {name}({parameter} uuid)
  RETURNS integer
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_tenant uuid := NULLIF(current_setting('app.tenant_id', true), '')::uuid;
  v_rows integer;
BEGIN
  IF v_tenant IS NULL THEN
    RAISE EXCEPTION 'no tenant set' USING ERRCODE = 'insufficient_privilege';
  END IF;
  UPDATE public.{table} SET status = 'pending', updated_at = now()
   WHERE {column} = {parameter} AND tenant_id = v_tenant AND status = 'dead';
  GET DIAGNOSTICS v_rows = ROW_COUNT;
  RETURN v_rows;
END;
$$
"""


def upgrade() -> None:
    for name, (_, table, _) in FUNCTIONS.items():
        op.execute(_function(name))
        op.execute(f"REVOKE EXECUTE ON FUNCTION {name}(uuid) FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {name}(uuid) TO api")
        op.execute(f"REVOKE UPDATE (status, updated_at) ON {table} FROM api")


def downgrade() -> None:
    for name, (_, table, _) in FUNCTIONS.items():
        op.execute(f"GRANT UPDATE (status, updated_at) ON {table} TO api")
        op.execute(f"DROP FUNCTION {name}(uuid)")
