"""Rate limits and upload cleanup (follow-ups 17, 66, 18).

- `rate_limits`: one fixed-window counter per tenant and scope (`intake_api.ratelimit`). A scope
  is the caller (`key:<prefix>`, `user:<id>`, `dev`) or the whole tenant (`tenant`). One row per
  scope, rolled over in place by an UPSERT: the request's window start replaces an older one and
  resets the count, so the table holds one row per caller that ever wrote, and no cleanup job is
  needed. Postgres-backed, so a limit holds across API processes (ADR 0019 ruled out a
  per-process limiter). Tenant-owned: RLS forced, the tenant policy, and `api`'s restrictive
  `api_not_public_samples` policy (migration 0009); `api` reads, inserts and updates the two
  counter columns, nothing else, and no role deletes.
- `maintenance` may read `tenant_id` and `object_key` of artefacts (and nothing else of them)
  for the orphan sweep (`intake_api.maintenance.sweep_orphans`); it already reads documents.
  Granted ahead of its decision: the sweep cannot run until ADR 0013 is amended to give
  `maintenance` list and delete on the buckets, and this grant is part of that request
  (follow-up 18). It reads two columns and gives no object-store access; if the amendment is
  refused, a later migration revokes it.
- Indexes on `(tenant_id, object_key)` for documents and artefacts: the sweep asks, per batch of
  listed objects, which keys a row still holds.

Revision ID: 0015
Revises: 0014
"""

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
PUBLIC_SAMPLES = "00000000-0000-4000-8000-000000000001"  # intake_api.tenancy
# intake_api.ratelimit builds these: the tenant, the loopback dev tenant, an API key's 8-char
# prefix (intake_api.apikeys.PREFIX_CHARS, base32) or a sign-in account's id.
UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
SCOPE = rf"^(tenant|dev|key:[a-z2-7]{{8}}|user:{UUID})$"

GRANTS = [
    "GRANT SELECT, INSERT ON rate_limits TO api",
    "GRANT UPDATE (window_start, hits) ON rate_limits TO api",
    "GRANT SELECT (tenant_id, object_key) ON artefacts TO maintenance",
]


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE rate_limits (
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          scope text NOT NULL CHECK (scope ~ '{SCOPE}'),
          window_start timestamptz NOT NULL,
          -- Requests counted in the window, refused ones included.
          hits integer NOT NULL CHECK (hits >= 1),
          CONSTRAINT rate_limits_not_public_samples CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid),
          PRIMARY KEY (tenant_id, scope)
        )
    """)
    op.execute("ALTER TABLE rate_limits ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE rate_limits FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        CREATE POLICY tenant_isolation ON rate_limits
          USING (tenant_id = {TENANT}) WITH CHECK (tenant_id = {TENANT})
    """)
    op.execute(f"""
        CREATE POLICY api_not_public_samples ON rate_limits AS RESTRICTIVE FOR ALL TO api
          USING (tenant_id <> '{PUBLIC_SAMPLES}'::uuid)
          WITH CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid)
    """)
    op.execute("CREATE INDEX documents_object_key ON documents (tenant_id, object_key)")
    op.execute("CREATE INDEX artefacts_object_key ON artefacts (tenant_id, object_key)")
    for grant in GRANTS:
        op.execute(grant)


def downgrade() -> None:
    op.execute("REVOKE SELECT (tenant_id, object_key) ON artefacts FROM maintenance")
    op.execute("DROP INDEX artefacts_object_key")
    op.execute("DROP INDEX documents_object_key")
    op.execute("DROP TABLE rate_limits")
