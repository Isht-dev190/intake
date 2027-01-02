"""Provider containment across processes (S2.3, ADR 0015; follow-ups 38, 104, 105).

- `provider_slots` (104): the per-provider bulkhead's slot leases, shared by every extract
  worker process. One row per provider and slot number (0 to the provider's cap - 1, at most
  64); a call holds a slot by its lease token until `lease_until`, written and released in short
  transactions, so no transaction is open while the model call runs. A killed worker's lease
  expires. Rows appear on first use and are never deleted (no DELETE grant); the key columns
  are never updated.
- `model_spend_reservations` (38): spend reserved before a model call and settled (deleted)
  after its cost is recorded in `extraction_runs`, so the per-day cap's check and charge are one
  step across processes. No service role has any right on the table: only the two definer
  functions below touch it. `intake_reserve_model_spend` takes a table lock, drops expired
  reservations, and inserts one only if today's recorded spend plus every live reservation plus
  this estimate stays within the cap (NULL back otherwise). A reservation left by a killed
  worker expires (at most one hour, a CHECK).
- Both tables are global, like `provider_pauses` (migration 0014): a provider's capacity and the
  per-day cap are one fact for every tenant, and neither table holds tenant or document data.
  No `tenant_id`, no RLS; named exceptions in tests/test_rls_matrix.py.
- `api` may read four columns of `provider_pauses` (105): the provider, the pause's end, the
  reason (an error class and HTTP status, never a provider message) and the probe lease's end,
  for `/healthz/ready` and `GET /runs/summary`. Nothing else, and never a write.

Revision ID: 0022
Revises: 0021
"""

from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

RESERVE_SIGNATURE = "intake_reserve_model_spend(numeric, numeric, integer)"
SETTLE_SIGNATURE = "intake_settle_model_spend(uuid)"

GRANTS = [
    "GRANT SELECT, INSERT ON provider_slots TO extract",
    # Only the lease: a slot row is never renamed to another provider or slot.
    "GRANT UPDATE (lease_token, lease_until, updated_at) ON provider_slots TO extract",
    "GRANT SELECT (provider, paused_until, reason, probe_until) ON provider_pauses TO api",
]

# Same definer hygiene as intake_model_spend_today (migration 0003): qualified names, pg_temp
# last. plpgsql runs each statement with a fresh snapshot, so the sums below see every
# reservation committed before this one took the lock.
RESERVE_FUNCTION = """
CREATE FUNCTION intake_reserve_model_spend(p_estimate numeric, p_cap numeric, p_lease_s integer)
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
  DELETE FROM public.model_spend_reservations WHERE expires_at <= v_now;
  SELECT coalesce(sum(amount_usd), 0) INTO v_held FROM public.model_spend_reservations;
  IF public.intake_model_spend_today() + v_held + p_estimate > p_cap THEN
    RETURN NULL;
  END IF;
  INSERT INTO public.model_spend_reservations (amount_usd, created_at, expires_at)
  VALUES (p_estimate, v_now, v_now + pg_catalog.make_interval(secs => p_lease_s))
  RETURNING id INTO v_id;
  RETURN v_id;
END
$$
"""

SETTLE_FUNCTION = """
CREATE FUNCTION intake_settle_model_spend(p_id uuid)
  RETURNS void
  LANGUAGE sql
  VOLATILE
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
  DELETE FROM public.model_spend_reservations WHERE id = p_id
$$
"""


def upgrade() -> None:
    op.execute("""
        CREATE TABLE provider_slots (
          provider text NOT NULL CHECK (provider ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$'),
          -- ProviderSettings caps a provider's concurrency at 64.
          slot integer NOT NULL CHECK (slot BETWEEN 0 AND 63),
          lease_token uuid,
          lease_until timestamptz,
          updated_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY (provider, slot),
          CHECK ((lease_token IS NULL) = (lease_until IS NULL))
        )
    """)
    op.execute("""
        CREATE TABLE model_spend_reservations (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          amount_usd numeric NOT NULL CHECK (amount_usd >= 0),
          created_at timestamptz NOT NULL DEFAULT now(),
          expires_at timestamptz NOT NULL,
          CHECK (expires_at > created_at AND expires_at <= created_at + interval '1 hour')
        )
    """)
    for grant in GRANTS:
        op.execute(grant)
    op.execute(RESERVE_FUNCTION)
    op.execute(SETTLE_FUNCTION)
    for signature in (RESERVE_SIGNATURE, SETTLE_SIGNATURE):
        op.execute(f"REVOKE EXECUTE ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO extract")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {SETTLE_SIGNATURE}")
    op.execute(f"DROP FUNCTION {RESERVE_SIGNATURE}")
    op.execute(
        "REVOKE SELECT (provider, paused_until, reason, probe_until) ON provider_pauses FROM api"
    )
    op.execute("DROP TABLE model_spend_reservations")
    op.execute("DROP TABLE provider_slots")
