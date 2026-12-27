"""The `exporter` role, the caller's tenant name, the orphan sweep's guard, and a Drive folder name.

- `exporter` (follow-up 123, maintainer decision A13 of 2026-12-27; ADR 0017 amendment): a login
  that only reads the `public-samples` tenant, for the showcase export
  (`scripts/export_recorded.py`, ADR 0023). It owns nothing, has no BYPASSRLS, can't create
  roles, databases or temporary objects, and holds SELECT only: on the columns of `documents`
  and `deliveries` the export's reads serve, and on the whole of `stage_runs`,
  `extraction_runs`, `validation_results`, `review_tasks` and `review_edits`. It sets the tenant
  per transaction like every service (ADR 0017), and the tenant policies apply to it as to
  everyone; a restrictive policy `exporter_public_samples_only` on each of those tables also
  limits it to `public-samples`, so naming another tenant shows it nothing. It may execute no
  function: it can't enqueue, retry or call a definer. It also reads the four `provider_pauses`
  columns `api` reads (provider health, a global table with no tenant data, ADR 0017's
  amendment of 2026-12-27), because `GET /runs/summary` reports it; the export drops it.
- `intake_current_tenant_name()` (follow-up 273, needed by the web header): a SECURITY DEFINER
  function returning the name of the tenant the transaction has set, and nothing for no tenant
  or `public-samples`. Only `api` may call it; `tenants` itself keeps no tenant policy and no
  grant to `api` (ADR 0021). The tenant is the one the API set for the request, so this reads
  no more than RLS lets the API read: the caller's own tenant.
- `swept_objects` and `intake_guard_swept_object` (follow-up 18, decision A12; ADR 0013
  amendment): the orphan sweep (`intake_api.maintenance.sweep_orphans`) records each object it
  is about to delete, in the same transaction that checked no row holds it and under an
  advisory lock on the object's bucket and key. A trigger on `documents` and `artefacts` takes
  the same lock before every insert and refuses (SQLSTATE 40001, a retryable error, so the
  writer answers 503 or retries its stage) a row whose object the sweep recorded within the
  last `SWEPT_WINDOW`. An upload of the same bytes whose put landed between the sweep's last
  checks and its delete therefore gets no row pointing at a missing object: it stores the
  object again on its retry. The lock makes "no row, so record it" and "no record, so insert"
  exclusive. Tenant-owned, so RLS forced, the tenant policy and `api_not_public_samples`;
  `maintenance` writes and prunes it; the writers (`api`, `importer`, `parse_driver`) read it
  through the tenant policy, which is what the trigger does as the inserting role.
- `drive_connections.folder_name` (S6.2, decision A3's "connect drive seamlessly"): the display
  name of the chosen folder, picked from the folder list `GET /integrations/google-drive/folders`
  serves; at most 200 characters, no control characters. Display only: the folder ID decides.

Revision ID: 0026
Revises: 0025
"""

from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None

PUBLIC_SAMPLES = "00000000-0000-4000-8000-000000000001"  # intake_api.tenancy
TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"

# What the export reads through the API's own read code, run in-process as `exporter`
# (`scripts/export_recorded.py`): DocumentOut and DeliveryOut, plus the join and filter columns.
EXPORTER_COLUMNS = {
    "documents": (
        "id",
        "tenant_id",
        "source",
        "filename",
        "content_type",
        "size_bytes",
        "sha256",
        "position",
        "stage_status",
        "failed_stage",
        "generation",
        "rejected_reason",
        "is_public_sample",
        "created_at",
        "updated_at",
    ),
    "deliveries": (
        "id",
        "tenant_id",
        "document_id",
        "endpoint_id",
        "generation",
        "event_id",
        "event_type",
        "status",
        "attempts",
        "last_status_code",
        "last_error_class",
        "created_at",
        "last_attempt_at",
        "delivered_at",
    ),
}
EXPORTER_TABLES = (
    "stage_runs",
    "extraction_runs",
    "validation_results",
    "review_tasks",
    "review_edits",
)
EXPORTER_POLICY = "exporter_public_samples_only"
PROVIDER_COLUMNS = "provider, paused_until, reason, probe_until"  # what `api` reads (0022)

TENANT_NAME_SIGNATURE = "intake_current_tenant_name()"
TENANT_NAME_FUNCTION = f"""
CREATE FUNCTION intake_current_tenant_name()
  RETURNS text
  LANGUAGE sql
  STABLE
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
  SELECT t.name FROM public.tenants t
  WHERE t.id = NULLIF(pg_catalog.current_setting('app.tenant_id', true), '')::uuid
    AND t.id <> '{PUBLIC_SAMPLES}'::uuid
$$
"""

# intake_api.maintenance.SWEPT_WINDOW_S: how long after the sweep records an object a row
# naming it is refused. A first value, not measured: far longer than an upload's put-to-insert
# gap, short enough that a person re-uploading the same file waits at most this long.
SWEPT_WINDOW = "5 minutes"
GUARD_SIGNATURE = "intake_guard_swept_object()"
GUARD_FUNCTION = f"""
CREATE FUNCTION intake_guard_swept_object()
  RETURNS trigger
  LANGUAGE plpgsql
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_bucket text := TG_ARGV[0];
BEGIN
  -- The sweep holds this lock while it checks for a row and records the object.
  PERFORM pg_catalog.pg_advisory_xact_lock(
    pg_catalog.hashtextextended(v_bucket || ':' || NEW.object_key, 0));
  IF EXISTS (
    SELECT 1 FROM public.swept_objects s
    WHERE s.bucket = v_bucket AND s.blob_key = NEW.object_key
      AND s.swept_at > pg_catalog.now() - interval '{SWEPT_WINDOW}'
  ) THEN
    -- No key in the message: it reaches logs.
    RAISE EXCEPTION 'the orphan sweep removed this object; store it again and retry'
      USING ERRCODE = '40001';
  END IF;
  RETURN NEW;
END
$$
"""
GUARDED = {"documents": "uploads", "artefacts": "artefacts"}
SWEPT_READERS = ("api", "importer", "parse_driver")


def upgrade() -> None:
    # Roles are cluster-wide, so another database (tests) may have created it already.
    op.execute("""
        DO $$
        BEGIN
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'exporter') THEN
            CREATE ROLE exporter LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
          END IF;
          -- Per-role timeouts (ADR 0015), as migration 0001 sets for every service role.
          ALTER ROLE exporter SET statement_timeout = '15s';
          ALTER ROLE exporter SET idle_in_transaction_session_timeout = '30s';
        END $$;
    """)
    op.execute("GRANT USAGE ON SCHEMA public TO exporter")
    for table, columns in EXPORTER_COLUMNS.items():
        op.execute(f"GRANT SELECT ({', '.join(columns)}) ON {table} TO exporter")
    for table in EXPORTER_TABLES:
        op.execute(f"GRANT SELECT ON {table} TO exporter")
    op.execute(f"GRANT SELECT ({PROVIDER_COLUMNS}) ON provider_pauses TO exporter")
    for table in (*EXPORTER_COLUMNS, *EXPORTER_TABLES):
        op.execute(f"""
            CREATE POLICY {EXPORTER_POLICY} ON {table} AS RESTRICTIVE FOR SELECT TO exporter
              USING (tenant_id = '{PUBLIC_SAMPLES}'::uuid)
        """)

    op.execute(TENANT_NAME_FUNCTION)
    op.execute(f"REVOKE EXECUTE ON FUNCTION {TENANT_NAME_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {TENANT_NAME_SIGNATURE} TO api")

    op.execute("""
        CREATE TABLE swept_objects (
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          bucket text NOT NULL CHECK (bucket IN ('uploads', 'artefacts')),
          blob_key text NOT NULL CHECK (char_length(blob_key) <= 200),
          swept_at timestamptz NOT NULL DEFAULT now(),
          PRIMARY KEY (tenant_id, bucket, blob_key)
        )
    """)
    op.execute("CREATE INDEX swept_objects_key ON swept_objects (bucket, blob_key)")
    op.execute("ALTER TABLE swept_objects ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE swept_objects FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        CREATE POLICY tenant_isolation ON swept_objects
          USING (tenant_id = {TENANT}) WITH CHECK (tenant_id = {TENANT})
    """)
    op.execute(f"""
        CREATE POLICY api_not_public_samples ON swept_objects AS RESTRICTIVE FOR ALL TO api
          USING (tenant_id <> '{PUBLIC_SAMPLES}'::uuid)
          WITH CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid)
    """)
    op.execute("GRANT SELECT, INSERT, DELETE ON swept_objects TO maintenance")
    op.execute("GRANT UPDATE (swept_at) ON swept_objects TO maintenance")
    op.execute(f"GRANT SELECT ON swept_objects TO {', '.join(SWEPT_READERS)}")
    op.execute(GUARD_FUNCTION)
    op.execute(f"REVOKE EXECUTE ON FUNCTION {GUARD_SIGNATURE} FROM PUBLIC")
    for table, bucket in GUARDED.items():
        op.execute(f"""
            CREATE TRIGGER {table}_swept_object_guard BEFORE INSERT ON {table}
              FOR EACH ROW EXECUTE FUNCTION intake_guard_swept_object('{bucket}')
        """)

    op.execute(r"""
        ALTER TABLE drive_connections ADD COLUMN folder_name text
          CONSTRAINT drive_connections_folder_name_check
          CHECK (char_length(folder_name) BETWEEN 1 AND 200 AND folder_name !~ '[[:cntrl:]]')
    """)
    op.execute("GRANT UPDATE (folder_name) ON drive_connections TO api")


def downgrade() -> None:
    op.execute("REVOKE UPDATE (folder_name) ON drive_connections FROM api")
    op.execute("ALTER TABLE drive_connections DROP COLUMN folder_name")

    for table in GUARDED:
        op.execute(f"DROP TRIGGER {table}_swept_object_guard ON {table}")
    op.execute(f"DROP FUNCTION {GUARD_SIGNATURE}")
    op.execute("DROP TABLE swept_objects")

    op.execute(f"DROP FUNCTION {TENANT_NAME_SIGNATURE}")

    for table in (*EXPORTER_COLUMNS, *EXPORTER_TABLES):
        op.execute(f"DROP POLICY {EXPORTER_POLICY} ON {table}")
    for table, columns in EXPORTER_COLUMNS.items():
        op.execute(f"REVOKE SELECT ({', '.join(columns)}) ON {table} FROM exporter")
    for table in EXPORTER_TABLES:
        op.execute(f"REVOKE SELECT ON {table} FROM exporter")
    op.execute(f"REVOKE SELECT ({PROVIDER_COLUMNS}) ON provider_pauses FROM exporter")
    op.execute("REVOKE USAGE ON SCHEMA public FROM exporter")
    # Roles are cluster-wide and may serve other databases, so it is left in place (as 0001
    # leaves the service roles), with no right left in this one.
