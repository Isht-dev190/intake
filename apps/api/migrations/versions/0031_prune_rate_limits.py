"""The maintenance worker deletes rate-limit counters whose window ended (follow-up 540).

`rate_limits` (migration 0015) keeps one row per counter, rolled over in place, and no role
could delete one, so a row stayed for every caller, read counter and callback client key
(`cb:<integration>:<digest>`, migration 0030) ever counted. `maintenance` may now read the
three columns that name a row and its window and delete rows (`maintenance.prune_rate_limits`):
tenant by tenant under the tenant policy (RLS forced, as before), only rows whose window
started longer ago than the longest window setting and a margin, in bounded batches. It never
reads or changes a count (`hits`), and no other role's rights change.

Revision ID: 0031
Revises: 0030
"""

from alembic import op

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None

GRANTS = [
    "GRANT SELECT (tenant_id, scope, window_start) ON rate_limits TO maintenance",
    "GRANT DELETE ON rate_limits TO maintenance",
]


def upgrade() -> None:
    for grant in GRANTS:
        op.execute(grant)


def downgrade() -> None:
    op.execute("REVOKE DELETE ON rate_limits FROM maintenance")
    op.execute("REVOKE SELECT (tenant_id, scope, window_start) ON rate_limits FROM maintenance")
