"""Google Sheets export (S6.5; ADR 0025, proposed): a tenant's sheet target, its refresh tokens,
pending OAuth authorizations, and the export log, which is also the outbox.

- `sheets_targets`: at most one per tenant. The spreadsheet the export appends to
  (`spreadsheet_id`, created by the app itself under `drive.file`; `create_key` is the private
  Drive app property that finds a sheet a timed-out create made, so a retry never makes a
  second one), whether its `Receipts` tab has the header (`header_written`), and the run
  schedule and outcome: `next_run_at`, `run_lease`, `consecutive_failures`, `last_error_class`.
  `status` is `creating` (no sheet or no header yet), `active`, `reconnect_needed` (Google
  refused the refresh token: `invalid_grant`) or `failed` (the dead letter: too many failed
  runs in a row, or one that can't succeed, such as a deleted sheet). No token is here.
  Disconnect deletes the row, and with it its tokens and its export log.
- `sheets_tokens`: refresh tokens, as ADR 0018 keeps webhook secrets: the API, which receives a
  token in the OAuth callback, may only INSERT one (it can never read one back); only `deliver`,
  the service that calls Sheets (CLAUDE.md §8), reads them. A reconnect inserts a new row; the
  exporter uses the newest and deletes the older ones. Access tokens are never stored.
- `sheets_oauth_states`: one row per started authorization, as `drive_oauth_states` (migration
  0019), kept apart so a state started for one integration can't be spent on the other's
  callback.
- `sheet_exports`: one row per (target, document, generation), written by the deliver stage in
  the same run that sends the document's webhooks (the outbox; ADR 0018's deliver job is the
  outbox entry). `cells` is the exact row every attempt sends, already guarded against formula
  injection; `row_key` (`intake:<document hex>:<generation>`) is its first cell, which a retry
  looks for in the sheet before appending again, so a re-delivery never duplicates a row.
  `status` is `pending`, `exported` or `dead` (in the batch that dead-lettered its target;
  `POST /integrations/google-sheets/retry` makes it pending again).
- `intake_sheets_due(limit)`: the targets due for a run, across tenants, for the exporter (as
  `intake_drive_due`): tenant and target IDs only. Only `deliver` may call it. Policies let its
  owner (`migrator`) read the two tables it reads; every service role still sees one tenant.

Every table is tenant-owned: RLS forced, the tenant policy, `api_not_public_samples` (migration
0009) and a CHECK refusing the public-samples tenant; every link between them, and to
`documents`, is a composite tenant key (migration 0011's rule).

Revision ID: 0021
Revises: 0020
"""

from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
PUBLIC_SAMPLES = "00000000-0000-4000-8000-000000000001"  # intake_api.tenancy
TARGET_STATUSES = ("creating", "active", "reconnect_needed", "failed")
EXPORT_STATUSES = ("pending", "exported", "dead")
ROW_KEY = "^intake:[0-9a-f]{32}:[0-9]{1,9}$"  # intake_api.sheets.row_key
TABLES = ["sheets_targets", "sheets_tokens", "sheets_oauth_states", "sheet_exports"]

GRANTS = [
    # The API: connect, choose a new sheet, retry, disconnect, status.
    "GRANT SELECT, INSERT, DELETE ON sheets_targets TO api",
    "GRANT UPDATE (status, spreadsheet_id, sheet_title, header_written, create_key, next_run_at,"
    " run_lease, consecutive_failures, last_error_class, connected_by, updated_at)"
    " ON sheets_targets TO api",
    "GRANT INSERT ON sheets_tokens TO api",
    "GRANT SELECT, INSERT, DELETE ON sheets_oauth_states TO api",
    "GRANT UPDATE (used_at) ON sheets_oauth_states TO api",
    "GRANT SELECT ON sheet_exports TO api",
    "GRANT UPDATE (status, updated_at) ON sheet_exports TO api",
    # The deliver service: the outbox write in the deliver stage and the exporter.
    "GRANT SELECT ON sheets_targets TO deliver",
    "GRANT UPDATE (status, spreadsheet_id, header_written, next_run_at, run_lease,"
    " consecutive_failures, last_error_class, rows_exported, updated_at, last_run_at,"
    " last_success_at) ON sheets_targets TO deliver",
    "GRANT SELECT, DELETE ON sheets_tokens TO deliver",
    "GRANT UPDATE (refresh_token, updated_at) ON sheets_tokens TO deliver",
    "GRANT SELECT, INSERT ON sheet_exports TO deliver",
    "GRANT UPDATE (status, attempts, last_status_code, last_error_class, last_attempt_at,"
    " exported_at, exported_range, updated_at) ON sheet_exports TO deliver",
]


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


DUE_SIGNATURE = "intake_sheets_due(integer)"
DUE_FUNCTION = f"""
CREATE FUNCTION intake_sheets_due(p_limit integer)
  RETURNS TABLE (tenant_id uuid, target_id uuid)
  LANGUAGE sql
  STABLE
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
  SELECT t.tenant_id, t.id
  FROM public.sheets_targets t
  WHERE t.next_run_at <= pg_catalog.now()
    AND t.tenant_id <> '{PUBLIC_SAMPLES}'::uuid
    AND (
      t.status = 'creating'
      OR (t.status = 'active' AND EXISTS (
        SELECT 1 FROM public.sheet_exports e
        WHERE e.tenant_id = t.tenant_id AND e.target_id = t.id AND e.status = 'pending'))
    )
  ORDER BY t.next_run_at
  LIMIT LEAST(GREATEST(p_limit, 0), 1000)
$$
"""


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE sheets_targets (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          status text NOT NULL DEFAULT 'creating' CHECK (status IN ({_in(TARGET_STATUSES)})),
          -- A Drive file ID: letters, digits, `-` and `_` (it goes into a URL path).
          spreadsheet_id text CHECK (spreadsheet_id ~ '^[A-Za-z0-9_-]{{1,128}}$'),
          sheet_title text NOT NULL CHECK (length(sheet_title) BETWEEN 1 AND 100),
          header_written boolean NOT NULL DEFAULT false,
          create_key uuid NOT NULL DEFAULT gen_random_uuid(),
          next_run_at timestamptz NOT NULL DEFAULT now(),
          run_lease uuid,
          consecutive_failures integer NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
          last_error_class text CHECK (last_error_class ~ '^[A-Za-z]{{1,64}}$'),
          -- Who connected it: `dev`, `key:<prefix>` or `user:<id>` (intake_api.ratelimit).
          connected_by text NOT NULL CHECK (length(connected_by) BETWEEN 1 AND 128),
          rows_exported integer NOT NULL DEFAULT 0 CHECK (rows_exported >= 0),
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          last_run_at timestamptz,
          last_success_at timestamptz,
          CONSTRAINT sheets_targets_not_public_samples
            CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid),
          UNIQUE (tenant_id),
          UNIQUE (tenant_id, id)
        )
    """)
    op.execute(f"""
        CREATE TABLE sheets_tokens (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL,
          target_id uuid NOT NULL,
          refresh_token text NOT NULL CHECK (length(refresh_token) BETWEEN 1 AND 2048),
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT sheets_tokens_not_public_samples
            CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid),
          CONSTRAINT sheets_tokens_tenant_id_target_id_fkey
            FOREIGN KEY (tenant_id, target_id) REFERENCES sheets_targets (tenant_id, id)
            ON DELETE CASCADE
        )
    """)
    op.execute("CREATE INDEX sheets_tokens_target ON sheets_tokens (target_id, created_at)")
    op.execute(f"""
        CREATE TABLE sheets_oauth_states (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          state_hash bytea NOT NULL CHECK (octet_length(state_hash) = 32),
          binding_hash bytea NOT NULL CHECK (octet_length(binding_hash) = 32),
          -- RFC 7636 section 4.1: 43 to 128 unreserved characters.
          code_verifier text NOT NULL CHECK (code_verifier ~ '^[A-Za-z0-9._~-]{{43,128}}$'),
          caller text NOT NULL CHECK (length(caller) BETWEEN 1 AND 128),
          sheet_title text NOT NULL CHECK (length(sheet_title) BETWEEN 1 AND 100),
          created_at timestamptz NOT NULL DEFAULT now(),
          expires_at timestamptz NOT NULL,
          used_at timestamptz,
          CONSTRAINT sheets_oauth_states_not_public_samples
            CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid),
          UNIQUE (tenant_id, state_hash)
        )
    """)
    op.execute(f"""
        CREATE TABLE sheet_exports (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL,
          target_id uuid NOT NULL,
          document_id uuid NOT NULL,
          generation integer NOT NULL CHECK (generation >= 1),
          row_key text NOT NULL CHECK (row_key ~ '{ROW_KEY}'),
          -- The row as sent: a JSON array of strings and integers (intake_api.sheets.row_cells).
          cells jsonb NOT NULL CHECK (pg_column_size(cells) <= 262144),
          status text NOT NULL DEFAULT 'pending' CHECK (status IN ({_in(EXPORT_STATUSES)})),
          attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
          last_status_code integer,
          last_error_class text CHECK (last_error_class ~ '^[A-Za-z]{{1,64}}$'),
          exported_range text CHECK (length(exported_range) <= 256),
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          last_attempt_at timestamptz,
          exported_at timestamptz,
          CONSTRAINT sheet_exports_not_public_samples
            CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid),
          CONSTRAINT sheet_exports_tenant_id_target_id_fkey
            FOREIGN KEY (tenant_id, target_id) REFERENCES sheets_targets (tenant_id, id)
            ON DELETE CASCADE,
          CONSTRAINT sheet_exports_tenant_id_document_id_fkey
            FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id),
          UNIQUE (target_id, document_id, generation)
        )
    """)
    op.execute(
        "CREATE INDEX sheet_exports_pending ON sheet_exports (target_id, created_at, id)"
        " WHERE status = 'pending'"
    )
    op.execute("CREATE INDEX sheet_exports_document ON sheet_exports (tenant_id, document_id)")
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
    # For intake_sheets_due only (it runs as its owner). No service role is the owner.
    for table in ("sheets_targets", "sheet_exports"):
        op.execute(f"CREATE POLICY owner_lists_due ON {table} FOR SELECT TO migrator USING (true)")
    for grant in GRANTS:
        op.execute(grant)
    op.execute(DUE_FUNCTION)
    op.execute(f"REVOKE EXECUTE ON FUNCTION {DUE_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {DUE_SIGNATURE} TO deliver")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {DUE_SIGNATURE}")
    op.execute("DROP TABLE sheet_exports")
    op.execute("DROP TABLE sheets_oauth_states")
    op.execute("DROP TABLE sheets_tokens")
    op.execute("DROP TABLE sheets_targets")
