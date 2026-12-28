"""Read limits for stored page data and OAuth callback limits shared across API processes
(follow-ups 461, 163).

`rate_limits.scope` also admits:
- `read:<caller scope>` and `read:tenant` (follow-up 461): the layout and page image routes count
  each answer that would read the store per caller and per tenant (`ratelimit.enforce_read_limit`),
  apart from the write counters;
- `cb:<integration>:<digest>` (follow-up 163): an OAuth callback counted per client under the
  tenant its state names (`ratelimit.check_callback`), the digest being the first 32 hex
  characters of the unkeyed SHA-256 of the client key (an IPv4 address, or an IPv6 /64): the
  address is not written out, but an IPv4 one can be recovered by trying every address
  (follow-up 540).

Only the CHECK changes: the table, its RLS, its policies and `api`'s grants are migration 0015's.
One row per counter, rolled over in place, as before; a callback counter is one row per client
key per tenant that ever reached a callback with that tenant's state (no cleanup job, follow-up
540). A downgrade deletes the new counter rows (counters only, rolled over every window) before
the narrower CHECK comes back.

Revision ID: 0030
Revises: 0029
"""

from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None

UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
MAILBOX = "[a-z0-9][a-z0-9-]{0,62}"  # migration 0023, intake_api.imap.MAILBOX_NAME
CALLER = rf"tenant|dev|key:[a-z2-7]{{8}}|user:{UUID}"
SCOPE_0025 = rf"^({CALLER}|imap:{MAILBOX})$"
# intake_api.ratelimit: READ_SCOPE_PREFIX, CALLBACK_SCOPE_PREFIX, CALLBACK_DIGEST_CHARS.
SCOPE = rf"^({CALLER}|imap:{MAILBOX}|read:({CALLER})|cb:[a-z]{{1,16}}:[0-9a-f]{{32}})$"


def _check(scope: str) -> None:
    op.execute("ALTER TABLE rate_limits DROP CONSTRAINT rate_limits_scope_check")
    op.execute(
        f"ALTER TABLE rate_limits ADD CONSTRAINT rate_limits_scope_check CHECK (scope ~ '{scope}')"
    )


def upgrade() -> None:
    _check(SCOPE)


def downgrade() -> None:
    op.execute("ALTER TABLE rate_limits NO FORCE ROW LEVEL SECURITY")
    op.execute("DELETE FROM rate_limits WHERE scope LIKE 'read:%' OR scope LIKE 'cb:%'")
    op.execute("ALTER TABLE rate_limits FORCE ROW LEVEL SECURITY")
    _check(SCOPE_0025)
