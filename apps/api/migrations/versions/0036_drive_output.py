"""The Drive output connector (6.6; ADR 0026): each delivered receipt as one JSON file in a
Drive folder the app creates, with the Sheets connection's `drive.file` grant (ADR 0025).

- `drive_outputs`: one per tenant, tied to its Sheets target (the grant it uses; a Sheets
  disconnect deletes it, and its log, by cascade). The folder is the app's own: `drive.file`
  sees only files the app created, so it can't write into a folder a person made. `create_key`
  is the folder's private app property, so a create that timed out is looked for before it is
  repeated.
  State, lease and backoff as `sheets_targets`: `creating` (no folder yet), `active`, `failed`
  (the dead letter; the retry route re-arms it).
- `drive_files`: the outbox, one row per document generation, written by the deliver stage when
  the tenant has a Drive output, or by a push (`intake.export`). `body` is the event exactly as
  every connector carries it (`intake_schemas.events.event_json`); `file_key` is the file's
  private app property, looked for before a retried row is uploaded again.
- `exports`: a push may name the Drive output (`destination_kind` `drive`, `drive_file_id`).
- `intake_drive_outputs_due(limit)`: the outputs due for a run, across tenants, for the exporter
  (as `intake_sheets_due`, migration 0021): tenant and output IDs only, callable by `deliver`
  alone. Policies let its owner (`migrator`) read the two tables it reads.

Grants: the API creates, re-arms and deletes an output and reads both tables, and may re-arm a
dead file; it never sees a token (those stay in `sheets_tokens`, readable by `deliver` only).
The deliver service writes the outbox and runs the exporter.

Tenant-owned as every table: RLS forced, the tenant policy, `api_not_public_samples` (migration
0009) and a CHECK refusing the public-samples tenant; links are composite tenant keys (migration
0011's rule).

Revision ID: 0036
Revises: 0035
"""

from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
PUBLIC_SAMPLES = "00000000-0000-4000-8000-000000000001"  # intake_api.tenancy
OUTPUT_STATUSES = ("creating", "active", "failed")
FILE_STATUSES = ("pending", "exported", "dead")
FILE_KEY = "^[0-9a-f]{32}-[0-9]{1,9}$"  # intake_api.drive_output.file_key
DRIVE_ID = "^[A-Za-z0-9_-]{1,128}$"
TABLES = ["drive_outputs", "drive_files"]
EXPORT_KINDS = ("webhook", "sheets", "drive")

GRANTS = [
    "GRANT SELECT, DELETE ON drive_outputs TO api",
    "GRANT INSERT (tenant_id, target_id, folder_name, connected_by) ON drive_outputs TO api",
    "GRANT UPDATE (status, next_run_at, consecutive_failures, last_error_class, updated_at)"
    " ON drive_outputs TO api",
    "GRANT SELECT ON drive_files TO api",
    "GRANT UPDATE (status, updated_at) ON drive_files TO api",
    "GRANT SELECT ON drive_outputs TO deliver",
    "GRANT UPDATE (status, folder_id, next_run_at, run_lease, consecutive_failures,"
    " last_error_class, files_written, updated_at, last_run_at, last_success_at)"
    " ON drive_outputs TO deliver",
    "GRANT SELECT, INSERT ON drive_files TO deliver",
    "GRANT UPDATE (status, attempts, last_status_code, last_error_class, file_id,"
    " last_attempt_at, exported_at, updated_at) ON drive_files TO deliver",
    "GRANT UPDATE (drive_file_id) ON exports TO deliver",
]


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


DUE_SIGNATURE = "intake_drive_outputs_due(integer)"
DUE_FUNCTION = f"""
CREATE FUNCTION intake_drive_outputs_due(p_limit integer)
  RETURNS TABLE (tenant_id uuid, output_id uuid)
  LANGUAGE sql
  STABLE
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
  SELECT o.tenant_id, o.id
  FROM public.drive_outputs o
  WHERE o.next_run_at <= pg_catalog.now()
    AND o.tenant_id <> '{PUBLIC_SAMPLES}'::uuid
    AND (
      o.status = 'creating'
      OR (o.status = 'active' AND EXISTS (
        SELECT 1 FROM public.drive_files f
        WHERE f.tenant_id = o.tenant_id AND f.output_id = o.id AND f.status = 'pending'))
    )
  ORDER BY o.next_run_at
  LIMIT LEAST(GREATEST(p_limit, 0), 1000)
$$
"""


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE drive_outputs (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          target_id uuid NOT NULL,
          status text NOT NULL DEFAULT 'creating' CHECK (status IN ({_in(OUTPUT_STATUSES)})),
          folder_name text NOT NULL CHECK (length(folder_name) BETWEEN 1 AND 100),
          folder_id text CHECK (folder_id ~ '{DRIVE_ID}'),
          create_key uuid NOT NULL DEFAULT gen_random_uuid(),
          next_run_at timestamptz NOT NULL DEFAULT now(),
          run_lease uuid,
          consecutive_failures integer NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
          last_error_class text CHECK (last_error_class ~ '^[A-Za-z]{{1,64}}$'),
          -- `ratelimit.caller_scope`: `dev`, `key:<prefix>` or `user:<id>`.
          connected_by text NOT NULL CHECK (length(connected_by) BETWEEN 1 AND 128),
          files_written integer NOT NULL DEFAULT 0 CHECK (files_written >= 0),
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          last_run_at timestamptz,
          last_success_at timestamptz,
          CONSTRAINT drive_outputs_not_public_samples
            CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid),
          CONSTRAINT drive_outputs_tenant_id_target_id_fkey
            FOREIGN KEY (tenant_id, target_id) REFERENCES sheets_targets (tenant_id, id)
            ON DELETE CASCADE,
          UNIQUE (tenant_id),
          UNIQUE (tenant_id, id)
        )
    """)
    op.execute(f"""
        CREATE TABLE drive_files (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL,
          output_id uuid NOT NULL,
          document_id uuid NOT NULL,
          generation integer NOT NULL CHECK (generation >= 1),
          file_key text NOT NULL CHECK (file_key ~ '{FILE_KEY}'),
          -- The event as every connector carries it (intake_schemas.events.event_json).
          body text NOT NULL CHECK (length(body) BETWEEN 2 AND 1048576),
          status text NOT NULL DEFAULT 'pending' CHECK (status IN ({_in(FILE_STATUSES)})),
          attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
          last_status_code integer,
          last_error_class text CHECK (last_error_class ~ '^[A-Za-z]{{1,64}}$'),
          file_id text CHECK (file_id ~ '{DRIVE_ID}'),
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          last_attempt_at timestamptz,
          exported_at timestamptz,
          CONSTRAINT drive_files_not_public_samples
            CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid),
          CONSTRAINT drive_files_tenant_id_output_id_fkey
            FOREIGN KEY (tenant_id, output_id) REFERENCES drive_outputs (tenant_id, id)
            ON DELETE CASCADE,
          CONSTRAINT drive_files_tenant_id_document_id_fkey
            FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id),
          UNIQUE (output_id, document_id, generation),
          UNIQUE (tenant_id, id)
        )
    """)
    op.execute(
        "CREATE INDEX drive_files_pending ON drive_files (output_id, created_at, id)"
        " WHERE status = 'pending'"
    )
    op.execute("CREATE INDEX drive_files_document ON drive_files (tenant_id, document_id)")
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY tenant_isolation ON {table}
              USING (tenant_id = {TENANT}) WITH CHECK (tenant_id = {TENANT})
        """)
        op.execute(f"""
            CREATE POLICY api_not_public_samples ON {table} AS RESTRICTIVE FOR ALL TO api
              USING (tenant_id <> '{PUBLIC_SAMPLES}'::uuid)
              WITH CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid)
        """)
        # For intake_drive_outputs_due only (it runs as its owner). No service role owns it.
        op.execute(f"CREATE POLICY owner_lists_due ON {table} FOR SELECT TO migrator USING (true)")
    op.execute("ALTER TABLE exports ADD COLUMN drive_file_id uuid")
    op.execute(
        "ALTER TABLE exports ADD CONSTRAINT exports_drive_file_is_drive"
        " CHECK (drive_file_id IS NULL OR destination_kind = 'drive')"
    )
    op.execute("ALTER TABLE exports DROP CONSTRAINT exports_destination_kind_check")
    op.execute(
        "ALTER TABLE exports ADD CONSTRAINT exports_destination_kind_check"
        f" CHECK (destination_kind IN ({_in(EXPORT_KINDS)}))"
    )
    for grant in GRANTS:
        op.execute(grant)
    op.execute(DUE_FUNCTION)
    op.execute(f"REVOKE EXECUTE ON FUNCTION {DUE_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {DUE_SIGNATURE} TO deliver")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {DUE_SIGNATURE}")
    # Every tenant's Drive pushes: as the owner under forced RLS with no tenant set the delete
    # would match nothing, and the CHECK below would then fail (as migrations 0010 and 0028).
    op.execute("ALTER TABLE exports NO FORCE ROW LEVEL SECURITY")
    op.execute("DELETE FROM exports WHERE destination_kind = 'drive'")
    op.execute("ALTER TABLE exports FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE exports DROP CONSTRAINT exports_destination_kind_check")
    op.execute(
        "ALTER TABLE exports ADD CONSTRAINT exports_destination_kind_check"
        " CHECK (destination_kind IN ('webhook', 'sheets'))"
    )
    op.execute("ALTER TABLE exports DROP CONSTRAINT exports_drive_file_is_drive")
    op.execute("ALTER TABLE exports DROP COLUMN drive_file_id")
    op.execute("DROP TABLE drive_files")
    op.execute("DROP TABLE drive_outputs")
