"""Failure containment (S2.3, ADR 0015): the provider pause.

- `provider_pauses`: one row per model provider that has failed since its last success. It holds
  the consecutive transient failures, the pause (`paused_until`) and the probe lease (one caller
  at a time tries a provider whose pause has ended). Rows appear on a provider's first failure;
  a success resets them.
- Not tenant-owned, on purpose: a provider's health is one fact for every tenant (one Gemini key
  and quota, one GPU for Ollama), and the row carries no document or tenant data, only the
  provider name, counters, times and an error class name. So no `tenant_id` and no RLS; it is
  listed with the other non-tenant tables in tests/test_rls_matrix.py.
- Only `extract` reads and writes it (the only service that calls a model); no DELETE: a row is
  reset, never removed, and the key column is never updated.

Revision ID: 0014
Revises: 0013
"""

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

UPDATABLE = (
    "consecutive_failures, pauses, paused_until, reason, last_status, probe_token, probe_until,"
    " pause_epoch, updated_at"
)
GRANTS = [
    "GRANT SELECT, INSERT ON provider_pauses TO extract",
    # Every column but the key: a row is never renamed to another provider.
    f"GRANT UPDATE ({UPDATABLE}) ON provider_pauses TO extract",
]


def upgrade() -> None:
    op.execute("""
        CREATE TABLE provider_pauses (
          provider text PRIMARY KEY CHECK (provider ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$'),
          consecutive_failures integer NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
          -- Pauses in a row without a success between them: the backoff exponent.
          pauses integer NOT NULL DEFAULT 0 CHECK (pauses >= 0),
          paused_until timestamptz,
          -- The error class (and HTTP status) that started or extended the pause; never a
          -- provider message.
          reason text CHECK (length(reason) <= 100),
          last_status integer CHECK (last_status BETWEEN 100 AND 599),
          probe_token uuid,
          probe_until timestamptz,
          -- Goes up by one each time a pause starts, never reset: a failure from a call admitted
          -- under an earlier epoch is not counted (intake_api.containment).
          pause_epoch bigint NOT NULL DEFAULT 0 CHECK (pause_epoch >= 0),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CHECK ((probe_token IS NULL) = (probe_until IS NULL))
        )
    """)
    for grant in GRANTS:
        op.execute(grant)


def downgrade() -> None:
    op.execute("DROP TABLE provider_pauses")
