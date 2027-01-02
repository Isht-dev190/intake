"""API keys (5.4; D19, ADR 0017, ADR 0019): the tenant ID is inside the key, so the API sets
the tenant first and looks the key up under normal RLS.

- `api_keys`: one row per key, holding the SHA-256 of the whole key, never the key.
- `api` can read keys and stamp `last_used_at`, nothing else. Keys are created and revoked by
  the `intake-keys` CLI, run by an operator as `migrator` (the table owner; RLS is forced on it).
- No key for the `public-samples` tenant (ADR 0017).

Revision ID: 0008
Revises: 0007
"""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
PUBLIC_SAMPLES = "00000000-0000-4000-8000-000000000001"

GRANTS = [
    "GRANT SELECT ON api_keys TO api",
    "GRANT UPDATE (last_used_at) ON api_keys TO api",
]


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE api_keys (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          -- The first 8 base32 characters of the secret, shown to tell keys apart.
          prefix text NOT NULL CHECK (prefix ~ '^[a-z2-7]{{8}}$'),
          key_hash bytea NOT NULL CHECK (octet_length(key_hash) = 32),
          scopes text[] NOT NULL
            CHECK (cardinality(scopes) >= 1 AND scopes <@ ARRAY['documents']::text[]),
          name text NOT NULL DEFAULT '' CHECK (length(name) <= 100),
          created_at timestamptz NOT NULL DEFAULT now(),
          last_used_at timestamptz,
          revoked_at timestamptz,
          CONSTRAINT api_keys_not_public_samples
            CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid),
          UNIQUE (tenant_id, prefix)
        )
    """)
    op.execute("ALTER TABLE api_keys ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE api_keys FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        CREATE POLICY tenant_isolation ON api_keys
          USING (tenant_id = {TENANT}) WITH CHECK (tenant_id = {TENANT})
    """)
    for grant in GRANTS:
        op.execute(grant)


def downgrade() -> None:
    op.execute("DROP TABLE api_keys")
