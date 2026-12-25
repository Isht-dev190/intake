"""People sign-in: accounts and web sessions (S5.2; D19, D37; ADR 0021, proposed).

- `users`: one sign-in account per tenant (ADR 0021): the email and a scrypt hash of the
  password, never the password. A person in two tenants has two accounts. Tenant-owned, so the
  sign-in lookup runs under the tenant the person names, like API keys (ADR 0017, 0019): no
  global identity table and no cross-tenant lookup.
- `web_sessions`: one row per signed-in browser. The token carries its tenant and is stored only
  as its SHA-256; the row holds the absolute expiry, the last use (for the idle timeout) and the
  revocation time. A session dies with its account (ON DELETE CASCADE, within the tenant). It
  copies the account's `password_changed_at` from the row its sign-in verified, and is valid
  only while the account still has that value: a password change that races a sign-in can't
  leave a session made with the old password (review finding, ADR 0021).
- A trigger keeps `api`'s two column rights to what they are for: a revoked session stays
  revoked, and `last_seen_at` is never set past the transaction's `now()` (which would defeat
  the idle timeout). Moving either earlier only ends a session sooner.
- `api` reads accounts (it verifies passwords), creates sessions, stamps their last use and
  revokes them; nothing else. Accounts are created, disabled and given passwords only by the
  `intake-users` CLI, run by an operator as `migrator`.
- Neither table holds rows for `public-samples` (ADR 0017), and `api` gets the restrictive
  `api_not_public_samples` policy on both (migration 0009).

Revision ID: 0013
Revises: 0011
"""

from alembic import op

revision = "0013"
down_revision = "0011"
branch_labels = None
depends_on = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
PUBLIC_SAMPLES = "00000000-0000-4000-8000-000000000001"  # intake_api.tenancy
# The email shape intake_api.sessions.EMAIL checks too: HTML's email syntax, lowercase.
EMAIL = r"^[a-z0-9.!#$%&''*+/=?^_`{|}~-]+@[a-z0-9-]+(\.[a-z0-9-]+)*$"

TABLES = ["users", "web_sessions"]
GRANTS = [
    "GRANT SELECT ON users TO api",
    "GRANT SELECT, INSERT ON web_sessions TO api",
    "GRANT UPDATE (last_seen_at, revoked_at) ON web_sessions TO api",
]


# Not SECURITY DEFINER: it reads only the row being updated. It binds every role, the owner too.
GUARD_FUNCTION = """
CREATE FUNCTION web_sessions_guard() RETURNS trigger
  LANGUAGE plpgsql
  SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at THEN
    RAISE EXCEPTION 'a revoked session stays revoked' USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.last_seen_at > now() THEN
    RAISE EXCEPTION 'last_seen_at is never later than now()' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END
$$
"""


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE users (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          email text NOT NULL CHECK (length(email) <= 254 AND email ~ '{EMAIL}'),
          -- `scrypt$n=..,r=..,p=..$<salt>$<hash>` (intake_api.sessions.hash_password).
          password_hash text NOT NULL
            CHECK (password_hash LIKE 'scrypt$%' AND length(password_hash) <= 512),
          created_at timestamptz NOT NULL DEFAULT now(),
          password_changed_at timestamptz NOT NULL DEFAULT now(),
          disabled_at timestamptz,
          CONSTRAINT users_not_public_samples CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid),
          UNIQUE (tenant_id, email),
          UNIQUE (tenant_id, id)
        )
    """)
    op.execute(f"""
        CREATE TABLE web_sessions (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          user_id uuid NOT NULL,
          token_hash bytea NOT NULL CHECK (octet_length(token_hash) = 32),
          created_at timestamptz NOT NULL DEFAULT now(),
          expires_at timestamptz NOT NULL,
          last_seen_at timestamptz NOT NULL DEFAULT now(),
          revoked_at timestamptz,
          -- The account's password_changed_at when the session was made.
          password_changed_at timestamptz NOT NULL,
          CONSTRAINT web_sessions_not_public_samples
            CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid),
          CONSTRAINT web_sessions_tenant_id_user_id_fkey FOREIGN KEY (tenant_id, user_id)
            REFERENCES users (tenant_id, id) ON DELETE CASCADE,
          UNIQUE (tenant_id, token_hash)
        )
    """)
    op.execute("CREATE INDEX web_sessions_user ON web_sessions (tenant_id, user_id)")
    op.execute(GUARD_FUNCTION)
    op.execute("""
        CREATE TRIGGER web_sessions_guard BEFORE UPDATE ON web_sessions
          FOR EACH ROW EXECUTE FUNCTION web_sessions_guard()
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
    for grant in GRANTS:
        op.execute(grant)


def downgrade() -> None:
    op.execute("DROP TABLE web_sessions")
    op.execute("DROP FUNCTION web_sessions_guard()")
    op.execute("DROP TABLE users")
