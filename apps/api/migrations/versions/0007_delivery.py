"""Delivery (6.1; ADR 0018): webhook endpoints, their signing secrets, and the per-endpoint
outbox and delivery log.

- `webhook_endpoints`: a tenant's receiver URLs. The API manages them.
- `webhook_secrets`: one signing secret per endpoint, in its own table so that only `deliver`
  can read it. The API inserts it once and can never read it back (CLAUDE.md §8).
- `deliveries`: one row per event and endpoint, with the exact body sent, its status and the
  last attempt's result. Written by `deliver`; read by the API as the delivery log.

Revision ID: 0007
Revises: 0006
"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
TABLES = ["webhook_endpoints", "webhook_secrets", "deliveries"]
DELIVERY_UPDATE = "status, attempts, last_status_code, last_error_class, last_attempt_at,"
DELIVERY_UPDATE += " delivered_at, updated_at"

GRANTS = [
    "GRANT SELECT, INSERT ON webhook_endpoints TO api",
    "GRANT UPDATE (enabled, disabled_at) ON webhook_endpoints TO api",
    # Write-only for the API: it stores the secret it just generated and never reads it.
    "GRANT INSERT ON webhook_secrets TO api",
    "GRANT SELECT ON webhook_endpoints, webhook_secrets TO deliver",
    "GRANT SELECT ON deliveries TO api",
    "GRANT SELECT, INSERT ON deliveries TO deliver",
    f"GRANT UPDATE ({DELIVERY_UPDATE}) ON deliveries TO deliver",
    # The accepted result the event carries (ADR 0018).
    "GRANT SELECT ON extraction_runs, validation_results TO deliver",
]


def upgrade() -> None:
    op.execute("""
        CREATE TABLE webhook_endpoints (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          url text NOT NULL CHECK (length(url) <= 2048 AND url ~ '^https?://'),
          enabled boolean NOT NULL DEFAULT true,
          created_at timestamptz NOT NULL DEFAULT now(),
          disabled_at timestamptz,
          UNIQUE (tenant_id, id),
          CHECK (enabled = (disabled_at IS NULL))
        )
    """)
    op.execute("CREATE INDEX webhook_endpoints_tenant ON webhook_endpoints (tenant_id, created_at)")
    op.execute("""
        CREATE TABLE webhook_secrets (
          endpoint_id uuid PRIMARY KEY,
          tenant_id uuid NOT NULL,
          -- `whsec_` and 32 random bytes in base64 (Standard Webhooks).
          secret text NOT NULL CHECK (secret ~ '^whsec_[A-Za-z0-9+/]{43}=$'),
          created_at timestamptz NOT NULL DEFAULT now(),
          FOREIGN KEY (tenant_id, endpoint_id) REFERENCES webhook_endpoints (tenant_id, id)
        )
    """)
    op.execute("""
        CREATE TABLE deliveries (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL,
          document_id uuid NOT NULL,
          generation integer NOT NULL CHECK (generation >= 1),
          endpoint_id uuid NOT NULL,
          -- `webhook-id`: the same for every endpoint and attempt of one event.
          event_id text NOT NULL CHECK (event_id ~ '^evt_[0-9a-f]{32}$'),
          event_type text NOT NULL CHECK (event_type IN ('document.accepted')),
          -- The exact bytes every attempt sends (UTF-8 JSON), fixed when the row is written.
          body text NOT NULL,
          status text NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'delivered', 'failed', 'dead')),
          attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
          last_status_code integer CHECK (last_status_code BETWEEN 100 AND 599),
          last_error_class text,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          last_attempt_at timestamptz,
          delivered_at timestamptz,
          FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id),
          FOREIGN KEY (tenant_id, endpoint_id) REFERENCES webhook_endpoints (tenant_id, id),
          -- The idempotency key: one row per event and endpoint.
          UNIQUE (document_id, generation, endpoint_id),
          CHECK ((status = 'delivered') = (delivered_at IS NOT NULL))
        )
    """)
    op.execute(
        "CREATE INDEX deliveries_document ON deliveries"
        " (tenant_id, document_id, generation, created_at)"
    )
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY tenant_isolation ON {table}
              USING (tenant_id = {TENANT}) WITH CHECK (tenant_id = {TENANT})
        """)
    for grant in GRANTS:
        op.execute(grant)


def downgrade() -> None:
    op.execute("REVOKE SELECT ON extraction_runs, validation_results FROM deliver")
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE {table}")
