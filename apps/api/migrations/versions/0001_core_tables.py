"""Core tables, service roles, forced RLS and grants (ADR 0012, ADR 0017).

Revision ID: 0001
Revises:
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

PUBLIC_SAMPLES = "00000000-0000-4000-8000-000000000001"  # intake_api.tenancy
TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
SERVICE_ROLES = ["api", "parse_driver", "extract", "validate", "deliver", "importer", "maintenance"]
TENANT_TABLES = ["documents", "artefacts", "stage_runs"]
# Columns a stage may change on a document: guarded transitions only (ADR 0012).
TRANSITION_COLUMNS = "position, stage_status, failed_stage, updated_at"
STAGE_RUN_UPDATE = "outcome, error_class, finished_at"

# The committed grants list (ADR 0017); tests/test_catalog.py checks the database against it.
GRANTS = [
    "GRANT SELECT ON tenants TO maintenance",
    "GRANT SELECT, INSERT ON documents TO api, importer",
    f"GRANT UPDATE ({TRANSITION_COLUMNS}, generation, rejected_reason) ON documents TO api",
    "GRANT SELECT ON documents TO parse_driver, extract, validate, deliver, maintenance",
    f"GRANT UPDATE ({TRANSITION_COLUMNS}) ON documents"
    " TO parse_driver, extract, validate, deliver, maintenance",
    "GRANT SELECT ON artefacts TO api, parse_driver, extract, validate",
    "GRANT INSERT ON artefacts TO parse_driver",
    "GRANT SELECT ON stage_runs TO api, maintenance",
    "GRANT SELECT, INSERT ON stage_runs TO parse_driver, extract, validate, deliver",
    f"GRANT UPDATE ({STAGE_RUN_UPDATE}) ON stage_runs TO parse_driver, extract, validate, deliver",
]


def upgrade() -> None:
    # Roles are cluster-wide, so another database (tests) may have created them already.
    roles = ", ".join(f"'{r}'" for r in SERVICE_ROLES)
    op.execute(f"""
        DO $$
        DECLARE r text;
        BEGIN
          FOREACH r IN ARRAY ARRAY[{roles}] LOOP
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
              EXECUTE format(
                'CREATE ROLE %I LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE', r);
            END IF;
            -- Per-role timeouts (ADR 0015).
            EXECUTE format('ALTER ROLE %I SET statement_timeout = %L', r, '15s');
            EXECUTE format('ALTER ROLE %I SET idle_in_transaction_session_timeout = %L', r, '30s');
          END LOOP;
        END $$;
    """)
    op.execute(f"GRANT USAGE ON SCHEMA public TO {', '.join(SERVICE_ROLES)}")
    op.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")

    op.execute("""
        CREATE TABLE tenants (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          slug text NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9][a-z0-9-]{1,62}$'),
          name text NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute(f"""
        INSERT INTO tenants (id, slug, name)
        VALUES ('{PUBLIC_SAMPLES}', 'public-samples', 'Public dataset samples')
    """)

    op.execute(f"""
        CREATE TABLE documents (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          source text NOT NULL CHECK (source IN ('upload', 'api', 'email', 'drive', 'dataset')),
          filename text NOT NULL,
          content_type text NOT NULL,
          size_bytes bigint NOT NULL CHECK (size_bytes > 0),
          sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{{64}}$'),
          object_key text NOT NULL,
          position text NOT NULL DEFAULT 'received' CHECK (position IN (
            'received', 'parsed', 'extracted', 'validated', 'needs_review', 'accepted',
            'delivered', 'rejected')),
          stage_status text NOT NULL DEFAULT 'ok'
            CHECK (stage_status IN ('ok', 'retrying', 'dead')),
          failed_stage text CHECK (failed_stage IN ('parse', 'extract', 'validate', 'deliver')),
          generation integer NOT NULL DEFAULT 1 CHECK (generation >= 1),
          rejected_reason text,
          is_public_sample boolean
            GENERATED ALWAYS AS (tenant_id = '{PUBLIC_SAMPLES}'::uuid) STORED,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE (tenant_id, id),
          CHECK ((stage_status = 'ok') = (failed_stage IS NULL)),
          CHECK ((position = 'rejected') = (rejected_reason IS NOT NULL))
        )
    """)
    op.execute("CREATE INDEX documents_inbox ON documents (tenant_id, created_at DESC)")

    op.execute("""
        CREATE TABLE artefacts (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL,
          document_id uuid NOT NULL,
          generation integer NOT NULL CHECK (generation >= 1),
          kind text NOT NULL CHECK (kind IN ('page_image', 'parsed_text', 'layout')),
          producer text NOT NULL,
          page integer CHECK (page >= 1),
          object_key text NOT NULL,
          sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
          size_bytes bigint NOT NULL CHECK (size_bytes >= 0),
          metadata jsonb NOT NULL DEFAULT '{}',
          created_at timestamptz NOT NULL DEFAULT now(),
          FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id),
          -- Artefacts are immutable: a stage that hits this constraint already did its work.
          UNIQUE NULLS NOT DISTINCT (document_id, generation, kind, producer, page)
        )
    """)

    op.execute("""
        CREATE TABLE stage_runs (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL,
          document_id uuid NOT NULL,
          generation integer NOT NULL CHECK (generation >= 1),
          stage text NOT NULL CHECK (stage IN ('parse', 'extract', 'validate', 'deliver')),
          attempt integer NOT NULL CHECK (attempt >= 1),
          outcome text NOT NULL DEFAULT 'running' CHECK (outcome IN (
            'running', 'succeeded', 'retrying', 'dead', 'superseded', 'duplicate')),
          error_class text,
          started_at timestamptz NOT NULL DEFAULT now(),
          finished_at timestamptz,
          FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id),
          UNIQUE (document_id, generation, stage, attempt)
        )
    """)
    op.execute("CREATE INDEX stage_runs_document ON stage_runs (tenant_id, document_id)")

    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY tenant_isolation ON {table}
              USING (tenant_id = {TENANT}) WITH CHECK (tenant_id = {TENANT})
        """)
    # Only `importer` creates public samples, whatever the intake path (ADR 0004, follow-up 1).
    op.execute(f"""
        CREATE POLICY public_samples_importer_only ON documents AS RESTRICTIVE FOR INSERT
          WITH CHECK (current_user = 'importer' OR tenant_id <> '{PUBLIC_SAMPLES}'::uuid)
    """)

    for grant in GRANTS:
        op.execute(grant)


def downgrade() -> None:
    # Roles are cluster-wide and may serve other databases, so they are left in place.
    for table in ["stage_runs", "artefacts", "documents", "tenants"]:
        op.execute(f"DROP TABLE {table}")
    op.execute(f"REVOKE USAGE ON SCHEMA public FROM {', '.join(SERVICE_ROLES)}")
