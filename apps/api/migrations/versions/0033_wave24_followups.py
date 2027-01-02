"""Wave 24 follow-ups: the review task list index, cross-tenant upkeep through definer
functions, an `expired` Drive revoke, and a queued Sheets revoke.

- Follow-up 165: `review_tasks_list` on `review_tasks (tenant_id, created_at, id)` with no
  WHERE clause. `GET /review/tasks` pages on (created_at, id) over all of a tenant's tasks or
  one status; the only index on that order was `review_tasks_open` (open tasks only), so a
  tenant-wide list, or a status other than `open`, sorted the tenant's tasks on every page.
- Follow-up 490: `drive_connections.revoke_status` gains `expired`: a queued revoke past its
  deadline with no poller holding it (follow-up 174), which deletes the token without a revoke
  at Google. It used to be recorded as `failed` with the error class `RevokeDeadline`; those
  rows become `expired` here (the class is kept).
- Follow-up 174: `intake_expire_drive_revokes(deadline_s)` ends every tenant's queued revokes
  past the deadline, as `drive._expire_revokes` does for one tenant, so a workspace that never
  opens the Drive screen again doesn't keep its token for good. Only `maintenance` may call it
  (`maintenance.expire_drive_revokes`); it returns tenant and connection IDs only, never a
  token. The deadline has a floor of 600 s (`DriveSettings.revoke_deadline_s`'s own), and a
  revoke a poller holds (a live lease or a backoff time ahead) is left to it, as for one
  tenant. Policies let its owner (`migrator`) mark a pending revoke `expired` and read and
  delete the tokens of expired revokes only; every service role still sees one tenant.
- Follow-up 319: `intake_prune_swept_objects(keep_s)` deletes every tenant's `swept_objects`
  records older than `keep_s` (at least the 5-minute window the guard reads, migration 0026)
  in one statement, instead of one transaction per tenant. Only `maintenance` may call it;
  policies let its owner read and delete only records past that window.
- Follow-up 168 (behind `INTAKE_SHEETS_REVOKE_ON_DISCONNECT`, off by default: ADR 0025 as
  accepted does not revoke; the amendment is proposed, waiting for the maintainer):
  `sheets_revokes` holds a disconnected target's refresh token until the exporter has revoked
  the grant at Google, as Drive's `revoke_status` does (migration 0020): `pending`, then
  `revoked`, `failed` (Google refused it or it kept failing: the person removes the access by
  hand), `superseded` (the tenant connected Sheets again first) or `skipped_shared` (the tenant
  has a live Drive connection, which uses the same OAuth client: Google's revoke may end that
  grant too; the mirror of Drive's rule, ADR 0024 and 0025). The token is kept only while
  `pending` (a CHECK). `intake_sheets_queue_revoke()` (`api` only) moves the newest token of the
  caller's tenant's target into a pending revoke and deletes the target, in the caller's
  transaction, so the API never reads a token; `intake_sheets_supersede_revokes()` (`api` only)
  ends the caller's tenant's pending revokes when it connects again, except one an exporter
  holds a live lease on (it says how many, and the reconnect is a 409). `deliver` reads every
  column but the token: `intake_sheets_claim_revoke(id, lease_s)` leases one due revoke of the
  caller's tenant and is the only way to its token. `intake_sheets_revokes_due(limit)` and
  `intake_drive_shares_grant()` (`deliver` only) list due revokes (IDs only) and say whether
  the caller's tenant has a live Drive connection (a boolean only; refused with no tenant).
  The downgrade is refused while a revoke is pending: dropping the table would lose a token
  whose grant was never revoked.

Same definer hygiene as migration 0002: qualified names, `pg_temp` last, EXECUTE revoked from
PUBLIC. `sheets_revokes` is tenant-owned: RLS forced, the tenant policy,
`api_not_public_samples` (migration 0009) and a CHECK refusing the public-samples tenant.

Revision ID: 0033
Revises: 0032
"""

from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
FN_TENANT = "NULLIF(pg_catalog.current_setting('app.tenant_id', true), '')::uuid"
PUBLIC_SAMPLES = "00000000-0000-4000-8000-000000000001"  # intake_api.tenancy
DRIVE_OLD_STATUSES = ("pending", "revoked", "failed", "superseded", "skipped_shared")
DRIVE_STATUSES = (*DRIVE_OLD_STATUSES, "expired")
REVOKE_DEADLINE_CLASS = "RevokeDeadline"  # intake_api.drive.REVOKE_DEADLINE_CLASS
DRIVE_DEADLINE_FLOOR_S = 600  # DriveSettings.revoke_deadline_s's lower bound
SWEPT_WINDOW = "5 minutes"  # migration 0026, maintenance.SWEPT_WINDOW_S
SWEPT_WINDOW_S = 300
SHEETS_REVOKE_STATUSES = ("pending", "revoked", "failed", "superseded", "skipped_shared")

EXPIRE_SIGNATURE = "intake_expire_drive_revokes(integer)"
PRUNE_SIGNATURE = "intake_prune_swept_objects(integer)"
QUEUE_SIGNATURE = "intake_sheets_queue_revoke()"
REVOKES_DUE_SIGNATURE = "intake_sheets_revokes_due(integer)"
SHARES_SIGNATURE = "intake_drive_shares_grant()"
CLAIM_SIGNATURE = "intake_sheets_claim_revoke(uuid, integer)"
SUPERSEDE_SIGNATURE = "intake_sheets_supersede_revokes()"
LEASE_MAX_S = 3600  # SheetsSettings.lease_s's upper bound

SHEETS_REVOKE_GRANTS = [
    # The API: the status shows the latest revoke. Never the token, and no writes: a reconnect
    # supersedes through `intake_sheets_supersede_revokes`.
    "GRANT SELECT (id, tenant_id, status, last_error_class, created_at, finished_at)"
    " ON sheets_revokes TO api",
    # The exporter runs the revoke: every column but the token, which it gets only from its
    # claim (`intake_sheets_claim_revoke`). It may clear the token when the revoke ends.
    "GRANT SELECT (id, tenant_id, status, next_run_at, run_lease, consecutive_failures,"
    " last_error_class, created_at, updated_at, finished_at) ON sheets_revokes TO deliver",
    "GRANT UPDATE (status, refresh_token, next_run_at, run_lease, consecutive_failures,"
    " last_error_class, updated_at, finished_at) ON sheets_revokes TO deliver",
]


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


EXPIRED_ROW = """EXISTS (
      SELECT 1 FROM public.drive_connections c
      WHERE c.tenant_id = drive_tokens.tenant_id AND c.id = drive_tokens.connection_id
        AND c.revoke_status = 'expired')"""

EXPIRE_FUNCTION = f"""
CREATE FUNCTION intake_expire_drive_revokes(p_deadline_s integer)
  RETURNS TABLE (tenant_id uuid, connection_id uuid)
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_tenants uuid[];
  v_ids uuid[];
BEGIN
  IF p_deadline_s IS NULL OR p_deadline_s < {DRIVE_DEADLINE_FLOOR_S} THEN
    RAISE EXCEPTION 'the revoke deadline must be at least {DRIVE_DEADLINE_FLOOR_S} seconds'
      USING ERRCODE = 'invalid_parameter_value';
  END IF;
  -- A revoke a poller holds is left to it: `next_poll_at` is ahead only under a poller's
  -- claim or its backoff (drive._expire_revokes). Rows a poller has locked are skipped.
  WITH due AS (
    SELECT c.id FROM public.drive_connections c
    WHERE c.revoke_status = 'pending'
      AND c.disconnected_at < pg_catalog.now() - pg_catalog.make_interval(secs => p_deadline_s)
      AND c.next_poll_at <= pg_catalog.now()
      AND c.tenant_id <> '{PUBLIC_SAMPLES}'::uuid
    ORDER BY c.disconnected_at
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
  -- A second statement, so it sees the rows marked `expired` above (the token policy).
  DELETE FROM public.drive_tokens t
   WHERE t.connection_id = ANY (v_ids);
  RETURN QUERY SELECT u.tenant_id, u.connection_id
    FROM ROWS FROM (pg_catalog.unnest(v_tenants), pg_catalog.unnest(v_ids))
      AS u (tenant_id, connection_id);
END;
$$
"""

PRUNE_FUNCTION = f"""
CREATE FUNCTION intake_prune_swept_objects(p_keep_s integer)
  RETURNS bigint
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_deleted bigint;
BEGIN
  IF p_keep_s IS NULL OR p_keep_s < {SWEPT_WINDOW_S} THEN
    RAISE EXCEPTION 'swept records are kept at least the guard window ({SWEPT_WINDOW})'
      USING ERRCODE = 'invalid_parameter_value';
  END IF;
  DELETE FROM public.swept_objects s
   WHERE s.swept_at < pg_catalog.now() - pg_catalog.make_interval(secs => p_keep_s);
  GET DIAGNOSTICS v_deleted = ROW_COUNT;
  RETURN v_deleted;
END;
$$
"""

QUEUE_FUNCTION = f"""
CREATE FUNCTION intake_sheets_queue_revoke()
  RETURNS TABLE (target_id uuid, revoke_id uuid)
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_tenant uuid := {FN_TENANT};
  v_target uuid;
  v_revoke uuid;
BEGIN
  IF v_tenant IS NULL OR v_tenant = '{PUBLIC_SAMPLES}'::uuid THEN
    RAISE EXCEPTION 'no tenant for this disconnect' USING ERRCODE = 'insufficient_privilege';
  END IF;
  SELECT t.id INTO v_target FROM public.sheets_targets t
   WHERE t.tenant_id = v_tenant
   FOR UPDATE;
  IF NOT FOUND THEN
    RETURN;
  END IF;
  -- The newest token: older ones are left by a reconnect, and a revoke ends the whole grant.
  INSERT INTO public.sheets_revokes (tenant_id, refresh_token)
  SELECT v_tenant, k.refresh_token FROM public.sheets_tokens k
   WHERE k.tenant_id = v_tenant AND k.target_id = v_target
   ORDER BY k.created_at DESC, k.id DESC
   LIMIT 1
  RETURNING id INTO v_revoke;
  DELETE FROM public.sheets_targets t WHERE t.tenant_id = v_tenant AND t.id = v_target;
  RETURN QUERY SELECT v_target, v_revoke;
END;
$$
"""

REVOKES_DUE_FUNCTION = f"""
CREATE FUNCTION intake_sheets_revokes_due(p_limit integer)
  RETURNS TABLE (tenant_id uuid, revoke_id uuid)
  LANGUAGE sql
  STABLE
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
  SELECT r.tenant_id, r.id
  FROM public.sheets_revokes r
  WHERE r.status = 'pending'
    AND r.next_run_at <= pg_catalog.now()
    AND r.tenant_id <> '{PUBLIC_SAMPLES}'::uuid
  ORDER BY r.next_run_at
  LIMIT LEAST(GREATEST(p_limit, 0), 1000)
$$
"""

SHARES_FUNCTION = f"""
CREATE FUNCTION intake_drive_shares_grant()
  RETURNS boolean
  LANGUAGE plpgsql
  STABLE
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_tenant uuid := {FN_TENANT};
BEGIN
  -- With no tenant the answer would be a silent "no", and the revoke would go to Google.
  IF v_tenant IS NULL THEN
    RAISE EXCEPTION 'no tenant for this check' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN EXISTS (
    SELECT 1 FROM public.drive_connections c
    WHERE c.tenant_id = v_tenant AND c.status <> 'disconnected');
END;
$$
"""

CLAIM_FUNCTION = f"""
CREATE FUNCTION intake_sheets_claim_revoke(p_id uuid, p_lease_s integer)
  RETURNS TABLE (lease uuid, token text, failures integer)
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_tenant uuid := {FN_TENANT};
BEGIN
  IF v_tenant IS NULL THEN
    RAISE EXCEPTION 'no tenant for this claim' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF p_lease_s IS NULL OR p_lease_s < 1 OR p_lease_s > {LEASE_MAX_S} THEN
    RAISE EXCEPTION 'a lease is 1 to {LEASE_MAX_S} seconds'
      USING ERRCODE = 'invalid_parameter_value';
  END IF;
  -- Due only: a held lease pushes next_run_at past now, so a leased revoke is not claimed
  -- again until its lease runs out.
  RETURN QUERY
  UPDATE public.sheets_revokes r
     SET run_lease = pg_catalog.gen_random_uuid(),
         next_run_at = pg_catalog.now() + pg_catalog.make_interval(secs => p_lease_s),
         updated_at = pg_catalog.now()
   WHERE r.id = p_id
     AND r.tenant_id = v_tenant
     AND r.status = 'pending'
     AND r.next_run_at <= pg_catalog.now()
  RETURNING r.run_lease, r.refresh_token, r.consecutive_failures;
END;
$$
"""

SUPERSEDE_FUNCTION = f"""
CREATE FUNCTION intake_sheets_supersede_revokes()
  RETURNS TABLE (superseded integer, in_flight integer)
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_tenant uuid := {FN_TENANT};
  v_superseded integer;
  v_in_flight integer;
BEGIN
  IF v_tenant IS NULL OR v_tenant = '{PUBLIC_SAMPLES}'::uuid THEN
    RAISE EXCEPTION 'no tenant for this reconnect' USING ERRCODE = 'insufficient_privilege';
  END IF;
  -- A revoke an exporter holds a live lease on may be at Google now: left to it.
  UPDATE public.sheets_revokes r
     SET status = 'superseded', refresh_token = NULL, run_lease = NULL,
         finished_at = pg_catalog.now(), updated_at = pg_catalog.now()
   WHERE r.tenant_id = v_tenant
     AND r.status = 'pending'
     AND NOT (r.run_lease IS NOT NULL AND r.next_run_at > pg_catalog.now());
  GET DIAGNOSTICS v_superseded = ROW_COUNT;
  -- Counted after the update, in a new snapshot: a claim that committed while the update
  -- waited for its row is seen here.
  SELECT pg_catalog.count(*)::integer INTO v_in_flight FROM public.sheets_revokes r
   WHERE r.tenant_id = v_tenant
     AND r.status = 'pending'
     AND r.run_lease IS NOT NULL
     AND r.next_run_at > pg_catalog.now();
  RETURN QUERY SELECT v_superseded, v_in_flight;
END;
$$
"""


def _drive_revoke_check(values: tuple[str, ...]) -> None:
    op.execute(
        "ALTER TABLE drive_connections DROP CONSTRAINT drive_connections_revoke_status_check"
    )
    op.execute(f"""
        ALTER TABLE drive_connections ADD CONSTRAINT drive_connections_revoke_status_check
          CHECK (revoke_status IN ({_in(values)}))
    """)


def _function(body: str, signature: str, role: str) -> None:
    op.execute(body)
    op.execute(f"REVOKE EXECUTE ON FUNCTION {signature} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {role}")


def upgrade() -> None:
    # 165
    op.execute("CREATE INDEX review_tasks_list ON review_tasks (tenant_id, created_at, id)")

    # 490: `expired`, and the rows recorded before it existed. RLS is forced on the table, for
    # its owner too; lifted for this one update, as in migrations 0018 and 0028.
    _drive_revoke_check(DRIVE_STATUSES)
    op.execute("ALTER TABLE drive_connections NO FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        UPDATE drive_connections SET revoke_status = 'expired'
         WHERE revoke_status = 'failed' AND last_error_class = '{REVOKE_DEADLINE_CLASS}'
    """)
    op.execute("ALTER TABLE drive_connections FORCE ROW LEVEL SECURITY")

    # 174
    op.execute("""
        CREATE POLICY owner_expires_revokes ON drive_connections FOR UPDATE TO migrator
          USING (revoke_status = 'pending') WITH CHECK (revoke_status = 'expired')
    """)
    op.execute(
        f"CREATE POLICY owner_reads_expired ON drive_tokens FOR SELECT TO migrator"
        f" USING ({EXPIRED_ROW})"
    )
    op.execute(
        f"CREATE POLICY owner_deletes_expired ON drive_tokens FOR DELETE TO migrator"
        f" USING ({EXPIRED_ROW})"
    )
    _function(EXPIRE_FUNCTION, EXPIRE_SIGNATURE, "maintenance")

    # 319
    old = f"swept_at < now() - interval '{SWEPT_WINDOW}'"
    op.execute(
        f"CREATE POLICY owner_reads_old ON swept_objects FOR SELECT TO migrator USING ({old})"
    )
    op.execute(
        f"CREATE POLICY owner_prunes_old ON swept_objects FOR DELETE TO migrator USING ({old})"
    )
    _function(PRUNE_FUNCTION, PRUNE_SIGNATURE, "maintenance")

    # 168
    op.execute(f"""
        CREATE TABLE sheets_revokes (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          status text NOT NULL DEFAULT 'pending'
            CHECK (status IN ({_in(SHEETS_REVOKE_STATUSES)})),
          refresh_token text CHECK (length(refresh_token) BETWEEN 1 AND 2048),
          next_run_at timestamptz NOT NULL DEFAULT now(),
          run_lease uuid,
          consecutive_failures integer NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
          last_error_class text CHECK (last_error_class ~ '^[A-Za-z]{{1,64}}$'),
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          finished_at timestamptz,
          CONSTRAINT sheets_revokes_not_public_samples
            CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid),
          -- The token is kept only while the revoke may still use it.
          CONSTRAINT sheets_revokes_token_while_pending
            CHECK ((status = 'pending') = (refresh_token IS NOT NULL)),
          CONSTRAINT sheets_revokes_finished
            CHECK ((status = 'pending') = (finished_at IS NULL)),
          UNIQUE (tenant_id, id)
        )
    """)
    op.execute(
        "CREATE INDEX sheets_revokes_due ON sheets_revokes (next_run_at) WHERE status = 'pending'"
    )
    op.execute("CREATE INDEX sheets_revokes_tenant ON sheets_revokes (tenant_id, created_at)")
    op.execute("ALTER TABLE sheets_revokes ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE sheets_revokes FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        CREATE POLICY tenant_isolation ON sheets_revokes
          USING (tenant_id = {TENANT}) WITH CHECK (tenant_id = {TENANT})
    """)
    op.execute(f"""
        CREATE POLICY api_not_public_samples ON sheets_revokes AS RESTRICTIVE FOR ALL TO api
          USING (tenant_id <> '{PUBLIC_SAMPLES}'::uuid)
          WITH CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid)
    """)
    # For intake_sheets_revokes_due only (it runs as its owner): pending revokes.
    op.execute(
        "CREATE POLICY owner_lists_due ON sheets_revokes FOR SELECT TO migrator"
        " USING (status = 'pending')"
    )
    for grant in SHEETS_REVOKE_GRANTS:
        op.execute(grant)
    _function(QUEUE_FUNCTION, QUEUE_SIGNATURE, "api")
    _function(SUPERSEDE_FUNCTION, SUPERSEDE_SIGNATURE, "api")
    _function(REVOKES_DUE_FUNCTION, REVOKES_DUE_SIGNATURE, "deliver")
    _function(CLAIM_FUNCTION, CLAIM_SIGNATURE, "deliver")
    _function(SHARES_FUNCTION, SHARES_SIGNATURE, "deliver")


def downgrade() -> None:
    # A pending revoke holds a token whose grant Google still honours: dropping the table would
    # lose it with nothing revoked. Checked before anything is dropped, as 0025's downgrade
    # does. `owner_lists_due` lets the owner see every tenant's pending revokes.
    op.execute("""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM sheets_revokes WHERE status = 'pending') THEN
            RAISE EXCEPTION 'sheets_revokes has pending revokes: a downgrade would drop their'
              ' tokens unrevoked; refused' USING ERRCODE = '55000';
          END IF;
        END
        $$
    """)
    for signature in (
        SHARES_SIGNATURE,
        CLAIM_SIGNATURE,
        REVOKES_DUE_SIGNATURE,
        SUPERSEDE_SIGNATURE,
        QUEUE_SIGNATURE,
    ):
        op.execute(f"DROP FUNCTION {signature}")
    op.execute("DROP TABLE sheets_revokes")
    op.execute(f"DROP FUNCTION {PRUNE_SIGNATURE}")
    op.execute("DROP POLICY owner_prunes_old ON swept_objects")
    op.execute("DROP POLICY owner_reads_old ON swept_objects")
    op.execute(f"DROP FUNCTION {EXPIRE_SIGNATURE}")
    op.execute("DROP POLICY owner_deletes_expired ON drive_tokens")
    op.execute("DROP POLICY owner_reads_expired ON drive_tokens")
    op.execute("DROP POLICY owner_expires_revokes ON drive_connections")
    # Expired revokes go back to what they were recorded as before `expired` existed.
    op.execute("ALTER TABLE drive_connections NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "UPDATE drive_connections SET revoke_status = 'failed' WHERE revoke_status = 'expired'"
    )
    op.execute("ALTER TABLE drive_connections FORCE ROW LEVEL SECURITY")
    _drive_revoke_check(DRIVE_OLD_STATUSES)
    op.execute("DROP INDEX review_tasks_list")
