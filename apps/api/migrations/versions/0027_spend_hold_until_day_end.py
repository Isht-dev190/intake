"""A spend hold not settled lasts until the end of its UTC day (S2.3, ADR 0015; follow-up 213).

- `intake_reserve_model_spend(estimate, cap, lease_s)` is replaced, same signature and rights
  (`CREATE OR REPLACE` keeps its ACL: `extract` only): a hold now expires at the later of
  `lease_s` from now and the next UTC midnight, where it expired `lease_s` (600 s,
  `extract.SPEND_HOLD_S`) from now. Only `intake_settle_model_spend` drops a hold early, and the
  extract stage calls it once the call's run, with its cost, is recorded in `extraction_runs`.
  So a call whose cost was never recorded (its run's write failed, the stage timeout cut it
  off, or its worker was killed) keeps its estimate counted against the per-day cap for the rest
  of the UTC day it was made, the day whose spend the cap counts, instead of for ten minutes
  and then not at all. `lease_s` stays the least a hold lasts: a hold taken just before midnight
  still covers its call in flight across midnight, counted against the new day, as before.
- Conservative by design: the estimate (`extract.estimate_usd`) is about twice the expected
  cost. Harmless at the $0 caps (a free provider's estimate is $0). On a priced provider a
  worker that keeps dying mid-call can use up the day's cap with holds; documents then defer to
  the next UTC day rather than risk passing the cap. A hold whose call's run was recorded but
  whose settle failed is also kept until the day ends, so that call counts twice until then.
- The table's CHECK allows a hold of up to a day and an hour (it was an hour). The function's
  bounds on `lease_s` (1 to 3600) are unchanged.

Revision ID: 0027
Revises: 0026
"""

import importlib.util
from pathlib import Path

from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None

CHECK = "model_spend_reservations_check"

# Migration 0022's function, with the expiry changed; same definer hygiene (qualified names,
# pg_temp last).
RESERVE_FUNCTION = """
CREATE OR REPLACE FUNCTION intake_reserve_model_spend(
  p_estimate numeric, p_cap numeric, p_lease_s integer)
  RETURNS uuid
  LANGUAGE plpgsql
  VOLATILE
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_held numeric;
  v_id uuid;
  v_now timestamptz;
  v_day_end timestamptz;
BEGIN
  IF p_estimate IS NULL OR p_estimate < 0 OR p_cap IS NULL OR p_cap < 0 THEN
    RAISE EXCEPTION 'spend estimate and cap must not be negative' USING ERRCODE = '22023';
  END IF;
  IF p_lease_s IS NULL OR p_lease_s < 1 OR p_lease_s > 3600 THEN
    RAISE EXCEPTION 'reservation lease must be 1 to 3600 seconds' USING ERRCODE = '22023';
  END IF;
  -- One reservation at a time across every extract worker: the check and the insert are one
  -- step. Conflicts with itself and with a settle's delete, never with extraction_runs.
  LOCK TABLE public.model_spend_reservations IN SHARE ROW EXCLUSIVE MODE;
  -- The clock after the lock wait, not the transaction's start.
  v_now := pg_catalog.clock_timestamp();
  -- The next UTC midnight: the end of the day whose spend the per-day cap counts.
  v_day_end := (pg_catalog.date_trunc('day', v_now AT TIME ZONE 'UTC') + interval '1 day')
    AT TIME ZONE 'UTC';
  DELETE FROM public.model_spend_reservations WHERE expires_at <= v_now;
  SELECT coalesce(sum(amount_usd), 0) INTO v_held FROM public.model_spend_reservations;
  IF public.intake_model_spend_today() + v_held + p_estimate > p_cap THEN
    RETURN NULL;
  END IF;
  INSERT INTO public.model_spend_reservations (amount_usd, created_at, expires_at)
  VALUES (
    p_estimate,
    v_now,
    greatest(v_now + pg_catalog.make_interval(secs => p_lease_s), v_day_end))
  RETURNING id INTO v_id;
  RETURN v_id;
END
$$
"""


def upgrade() -> None:
    op.execute(f"ALTER TABLE model_spend_reservations DROP CONSTRAINT {CHECK}")
    op.execute(f"""
        ALTER TABLE model_spend_reservations ADD CONSTRAINT {CHECK}
          CHECK (expires_at > created_at
                 AND expires_at <= created_at + interval '1 day' + interval '1 hour')
    """)
    op.execute(RESERVE_FUNCTION)


def _migration_0022_function() -> str:
    path = Path(__file__).with_name("0022_provider_containment.py")
    spec = importlib.util.spec_from_file_location("intake_migration_0022", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("migration 0022 not found")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return str(module.RESERVE_FUNCTION).replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)


def downgrade() -> None:
    op.execute(_migration_0022_function())
    # Holds made under this migration may last past an hour: cut them to 0022's bound.
    op.execute(
        "UPDATE model_spend_reservations"
        " SET expires_at = least(expires_at, created_at + interval '1 hour')"
    )
    op.execute(f"ALTER TABLE model_spend_reservations DROP CONSTRAINT {CHECK}")
    op.execute(f"""
        ALTER TABLE model_spend_reservations ADD CONSTRAINT {CHECK}
          CHECK (expires_at > created_at AND expires_at <= created_at + interval '1 hour')
    """)
