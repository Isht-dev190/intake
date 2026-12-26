"""Google Drive intake (S6.2; ADR 0024, proposed): connections, their refresh tokens, pending
OAuth authorizations, and the files a poll refused.

- `drive_connections`: one live connection per tenant (a partial unique index; a disconnected
  one stays as history). It holds the watched folder, the poll schedule and its outcome:
  `next_poll_at`, `poll_lease` (the poller that claimed it; a crashed poll's claim lapses when
  `next_poll_at` passes), `consecutive_failures`, `last_error_class`, and `page_token`, where an
  interrupted folder scan resumes. `status` is `active`, `reconnect_needed` (Google refused the
  refresh token: `invalid_grant`, such as the 7-day expiry of a Testing app), `failed` (the
  dead letter: too many failed polls in a row, or one that can't succeed, such as a missing
  folder) or `disconnected`. No token is in this table, so reading a connection never reads one.
- `drive_tokens`: the refresh token of each connection, in its own table as ADR 0018 keeps
  webhook secrets: only `api` (the callback that receives it and the poller that uses it, both
  the API service, ADR 0024) has any right on it. Access tokens are never stored: each poll
  gets a fresh one and forgets it. Deleted with its connection's disconnect.
- `drive_oauth_states`: one row per started authorization: the SHA-256 of the `state` sent to
  Google and of the browser binding cookie, the PKCE verifier, who started it, an expiry and
  the time it was used. One use: the callback marks it used before anything else.
- `drive_skipped_files`: file versions (`drive:<file id>:<md5>`) a poll downloaded and refused
  (not an accepted type, over the cap once read, empty, an idempotency-key clash, bytes that
  don't match their checksum) or could not get or keep (Drive refused the download, the store
  refused the file), so the next scan doesn't stop on them again. Files refused from their
  metadata alone are not recorded. `api` may delete rows: `POST .../retry` forgets the
  download and store refusals, which a person can fix.
- `intake_drive_due(limit)`: the connections due for a poll, across tenants, for the poller
  (as `intake_model_spend_today` reads across tenants for the spend cap). It returns tenant and
  connection IDs only, never a token or a folder. Only `api` may call it. Same definer hygiene
  as migration 0002: qualified names, `pg_temp` last, EXECUTE revoked from PUBLIC. A policy lets
  its owner (`migrator`) read `drive_connections`, as `owner_reads_spend` does on
  extraction_runs (migration 0003); every service role still sees one tenant only.
- `intake_release_idempotency_key` (migration 0017) now leaves `drive:` keys alone as it does
  `email:` keys: a Drive file version keeps deduplicating for good, so a later scan of the same
  folder never creates a second document for it.

Every table is tenant-owned: RLS forced, the tenant policy, `api_not_public_samples`
(migration 0009) and a CHECK refusing the public-samples tenant; the token and its connection
are linked by a composite tenant key (migration 0011's rule).

Revision ID: 0019
Revises: 0018
"""

from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
PUBLIC_SAMPLES = "00000000-0000-4000-8000-000000000001"  # intake_api.tenancy
SCOPES = (
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/drive.file",
)
STATUSES = ("active", "reconnect_needed", "failed", "disconnected")
SKIP_REASONS = (
    "unsupported_type",
    "too_large",
    "empty",
    "key_clash",
    "download_refused",
    "store_refused",
    "checksum_mismatch",
)
FILE_KEY = "^drive:[A-Za-z0-9_-]{1,128}:[0-9a-f]{32}$"  # intake_api.drive.file_key
TABLES = ["drive_connections", "drive_tokens", "drive_oauth_states", "drive_skipped_files"]

CONNECTION_UPDATE = (
    "status, scope, folder_id, page_token, next_poll_at, poll_lease, consecutive_failures,"
    " last_error_class, connected_by, documents_created, updated_at, last_polled_at,"
    " last_success_at, disconnected_at"
)
GRANTS = [
    "GRANT SELECT, INSERT ON drive_connections TO api",
    f"GRANT UPDATE ({CONNECTION_UPDATE}) ON drive_connections TO api",
    "GRANT SELECT, INSERT, DELETE ON drive_tokens TO api",
    "GRANT UPDATE (refresh_token, updated_at) ON drive_tokens TO api",
    "GRANT SELECT, INSERT, DELETE ON drive_oauth_states TO api",
    "GRANT UPDATE (used_at) ON drive_oauth_states TO api",
    "GRANT SELECT, INSERT, DELETE ON drive_skipped_files TO api",
]


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


DUE_SIGNATURE = "intake_drive_due(integer)"
DUE_FUNCTION = f"""
CREATE FUNCTION intake_drive_due(p_limit integer)
  RETURNS TABLE (tenant_id uuid, connection_id uuid)
  LANGUAGE sql
  STABLE
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
  SELECT c.tenant_id, c.id
  FROM public.drive_connections c
  WHERE c.status = 'active'
    AND c.folder_id IS NOT NULL
    AND c.next_poll_at <= pg_catalog.now()
    AND c.tenant_id <> '{PUBLIC_SAMPLES}'::uuid
  ORDER BY c.next_poll_at
  LIMIT LEAST(GREATEST(p_limit, 0), 1000)
$$
"""


def _release_function(prefixes: tuple[str, ...]) -> str:
    """Migration 0017's `intake_release_idempotency_key`, leaving keys with these prefixes."""
    kept = " OR ".join(f"pg_catalog.starts_with(p_key, '{p}')" for p in prefixes)
    return f"""
CREATE OR REPLACE FUNCTION intake_release_idempotency_key(p_key text)
  RETURNS boolean
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_tenant uuid := NULLIF(pg_catalog.current_setting('app.tenant_id', true), '')::uuid;
BEGIN
  IF v_tenant IS NULL THEN
    RAISE EXCEPTION 'no tenant set' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF v_tenant = '{PUBLIC_SAMPLES}'::uuid THEN
    RAISE EXCEPTION 'api does not act for public-samples' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF p_key IS NULL OR {kept} THEN
    RETURN false;
  END IF;
  UPDATE public.documents
    SET idempotency_key = NULL
    WHERE tenant_id = v_tenant
      AND idempotency_key = p_key
      AND created_at < pg_catalog.now() - interval '24 hours';
  RETURN FOUND;
END;
$$
"""


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE drive_connections (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          status text NOT NULL DEFAULT 'active' CHECK (status IN ({_in(STATUSES)})),
          scope text NOT NULL CHECK (scope IN ({_in(SCOPES)})),
          -- A Drive file ID: letters, digits, `-` and `_` (it goes into a files.list query).
          folder_id text CHECK (folder_id ~ '^[A-Za-z0-9_-]{{1,128}}$'),
          page_token text CHECK (length(page_token) <= 4096),
          next_poll_at timestamptz NOT NULL DEFAULT now(),
          poll_lease uuid,
          consecutive_failures integer NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
          last_error_class text CHECK (last_error_class ~ '^[A-Za-z]{{1,64}}$'),
          -- Who connected it: `dev`, `key:<prefix>` or `user:<id>` (intake_api.ratelimit).
          connected_by text NOT NULL CHECK (length(connected_by) BETWEEN 1 AND 128),
          documents_created integer NOT NULL DEFAULT 0 CHECK (documents_created >= 0),
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          last_polled_at timestamptz,
          last_success_at timestamptz,
          disconnected_at timestamptz,
          CONSTRAINT drive_connections_not_public_samples
            CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid),
          CONSTRAINT drive_connections_disconnected_check
            CHECK ((status = 'disconnected') = (disconnected_at IS NOT NULL)),
          UNIQUE (tenant_id, id)
        )
    """)
    op.execute(
        "CREATE UNIQUE INDEX drive_connections_live ON drive_connections (tenant_id)"
        " WHERE status <> 'disconnected'"
    )
    op.execute(
        "CREATE INDEX drive_connections_due ON drive_connections (next_poll_at)"
        " WHERE status = 'active' AND folder_id IS NOT NULL"
    )
    op.execute(f"""
        CREATE TABLE drive_tokens (
          connection_id uuid PRIMARY KEY,
          tenant_id uuid NOT NULL,
          refresh_token text NOT NULL CHECK (length(refresh_token) BETWEEN 1 AND 2048),
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT drive_tokens_not_public_samples
            CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid),
          CONSTRAINT drive_tokens_tenant_id_connection_id_fkey
            FOREIGN KEY (tenant_id, connection_id) REFERENCES drive_connections (tenant_id, id)
            ON DELETE CASCADE
        )
    """)
    op.execute(f"""
        CREATE TABLE drive_oauth_states (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          state_hash bytea NOT NULL CHECK (octet_length(state_hash) = 32),
          binding_hash bytea NOT NULL CHECK (octet_length(binding_hash) = 32),
          -- RFC 7636 section 4.1: 43 to 128 unreserved characters.
          code_verifier text NOT NULL CHECK (code_verifier ~ '^[A-Za-z0-9._~-]{{43,128}}$'),
          caller text NOT NULL CHECK (length(caller) BETWEEN 1 AND 128),
          created_at timestamptz NOT NULL DEFAULT now(),
          expires_at timestamptz NOT NULL,
          used_at timestamptz,
          CONSTRAINT drive_oauth_states_not_public_samples
            CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid),
          UNIQUE (tenant_id, state_hash)
        )
    """)
    op.execute(f"""
        CREATE TABLE drive_skipped_files (
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          file_key text NOT NULL CHECK (file_key ~ '{FILE_KEY}'),
          reason text NOT NULL CHECK (reason IN ({_in(SKIP_REASONS)})),
          created_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT drive_skipped_files_not_public_samples
            CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid),
          PRIMARY KEY (tenant_id, file_key)
        )
    """)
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
    # For intake_drive_due only (it runs as its owner): the owner reads every tenant's
    # connections. No service role is the owner.
    op.execute(
        "CREATE POLICY owner_lists_due ON drive_connections FOR SELECT TO migrator USING (true)"
    )
    for grant in GRANTS:
        op.execute(grant)
    op.execute(DUE_FUNCTION)
    op.execute(f"REVOKE EXECUTE ON FUNCTION {DUE_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {DUE_SIGNATURE} TO api")
    # CREATE OR REPLACE keeps the function's grants (only `api`, migration 0017).
    op.execute(_release_function(("email:", "drive:")))


def downgrade() -> None:
    op.execute(_release_function(("email:",)))
    op.execute(f"DROP FUNCTION {DUE_SIGNATURE}")
    op.execute("DROP TABLE drive_skipped_files")
    op.execute("DROP TABLE drive_oauth_states")
    op.execute("DROP TABLE drive_tokens")
    op.execute("DROP TABLE drive_connections")
