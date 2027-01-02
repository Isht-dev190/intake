"""API key scopes (ADR 0019, amended 2026-12-31 by the maintainer; 6.6, ADR 0026): a key may
carry the scope `mcp` instead of `documents`.

An `mcp` key reaches only the read routes the Intake MCP server calls and the push route
(`intake_api.apikeys.MCP_ROUTES`); every other route answers it 403. Keys made before keep
`documents`, full access to their tenant's routes, as before. The scope is checked in the API
(`apikeys.verify_key`); this migration only widens the column's CHECK, which still refuses an
empty or unknown scope.

Revision ID: 0037
Revises: 0036
"""

from alembic import op

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE api_keys DROP CONSTRAINT api_keys_scopes_check")
    op.execute(
        "ALTER TABLE api_keys ADD CONSTRAINT api_keys_scopes_check"
        " CHECK (cardinality(scopes) >= 1 AND scopes <@ ARRAY['documents', 'mcp']::text[])"
    )


def downgrade() -> None:
    # An `mcp` key is never widened to `documents`: the downgrade refuses while one exists.
    op.execute("ALTER TABLE api_keys NO FORCE ROW LEVEL SECURITY")
    op.execute("""
        DO $$
        DECLARE v_count integer;
        BEGIN
          SELECT count(*) INTO v_count FROM api_keys WHERE 'mcp' = ANY (scopes);
          IF v_count > 0 THEN
            RAISE EXCEPTION '% api key(s) carry the mcp scope: delete them before downgrading'
              ' (intake-keys list shows them; a revoked key still counts)', v_count;
          END IF;
        END $$
    """)
    op.execute("ALTER TABLE api_keys FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE api_keys DROP CONSTRAINT api_keys_scopes_check")
    op.execute(
        "ALTER TABLE api_keys ADD CONSTRAINT api_keys_scopes_check"
        " CHECK (cardinality(scopes) >= 1 AND scopes <@ ARRAY['documents']::text[])"
    )
