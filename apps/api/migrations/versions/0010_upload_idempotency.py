"""Idempotency-Key for uploads (follow-up 83); superseded review tasks (follow-up 67).

- `documents.idempotency_key`: the client's `Idempotency-Key` header, 1-255 printable ASCII,
  null without one. A partial unique index on (tenant_id, idempotency_key) makes a retried
  upload race-safe: concurrent inserts with one key wait on the index and all but one find the
  first document (`INSERT ... ON CONFLICT DO NOTHING`), never a check-then-insert. A column, not
  a table: the key belongs to exactly one document and the row already carries RLS and grants
  (`api` inserts and reads documents; no role may update the column). Keys don't expire yet
  (follow-up in docs/review-followups.md).
- `review_tasks.status` gains `superseded`: a reprocess closes the old generation's open task
  in the reprocess transaction, with `decided_at` and a reason but no `decided_by` (no reviewer
  decided it). The two CHECKs that tied `decided_by` to "not open" and `reason` to `rejected`
  are replaced; 0006 is untouched.

Downgrade reopens `superseded` tasks (before 0010 a reprocess left them open; they stay
unofferable, the document has moved on) and restores 0006's constraints under their original
names. `migrator` owns the table but never has BYPASSRLS, so the reopen runs with FORCE off inside
the migration's transaction, as 0011 does.

Revision ID: 0010
Revises: 0009
"""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

STATUSES_0006 = "'open', 'approved', 'rejected'"


def upgrade() -> None:
    op.execute(r"""
        ALTER TABLE documents ADD COLUMN idempotency_key text
          CONSTRAINT documents_idempotency_key_check
          CHECK (idempotency_key ~ '^[\x20-\x7e]{1,255}$')
    """)
    op.execute(
        "CREATE UNIQUE INDEX documents_idempotency_key ON documents (tenant_id, idempotency_key)"
        " WHERE idempotency_key IS NOT NULL"
    )

    op.execute("ALTER TABLE review_tasks DROP CONSTRAINT review_tasks_status_check")
    op.execute("ALTER TABLE review_tasks DROP CONSTRAINT review_tasks_check2")
    op.execute("ALTER TABLE review_tasks DROP CONSTRAINT review_tasks_check3")
    op.execute(f"""
        ALTER TABLE review_tasks
          ADD CONSTRAINT review_tasks_status_check
            CHECK (status IN ({STATUSES_0006}, 'superseded')),
          ADD CONSTRAINT review_tasks_decided_by_set
            CHECK ((status IN ('open', 'superseded')) = (decided_by IS NULL)),
          ADD CONSTRAINT review_tasks_reason_set
            CHECK ((status IN ('rejected', 'superseded')) = (reason IS NOT NULL))
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE review_tasks NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "UPDATE review_tasks SET status = 'open', decided_at = NULL, reason = NULL"
        " WHERE status = 'superseded'"
    )
    op.execute("ALTER TABLE review_tasks FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE review_tasks DROP CONSTRAINT review_tasks_reason_set")
    op.execute("ALTER TABLE review_tasks DROP CONSTRAINT review_tasks_decided_by_set")
    op.execute("ALTER TABLE review_tasks DROP CONSTRAINT review_tasks_status_check")
    op.execute(f"""
        ALTER TABLE review_tasks
          ADD CONSTRAINT review_tasks_status_check CHECK (status IN ({STATUSES_0006})),
          ADD CONSTRAINT review_tasks_check2 CHECK ((status = 'open') = (decided_by IS NULL)),
          ADD CONSTRAINT review_tasks_check3 CHECK ((status = 'rejected') = (reason IS NOT NULL))
    """)

    op.execute("DROP INDEX documents_idempotency_key")
    op.execute("ALTER TABLE documents DROP COLUMN idempotency_key")
