"""Review queue (S4.5; PROJECT.md §5 ReviewTask, ReviewEdit; D15 fetch-next).

- `review_tasks`: one per validate run that routed a document to `needs_review`. Validate
  writes it in the same transaction as its verdict row, which is before the runner's finish
  (review 1.6, M1), so a task counts only while its validate stage run is `succeeded`: a run
  that was fenced, superseded or failed afterwards leaves a task the document never reached.
  At most one validate run per generation succeeds (the guarded move from `extracted`), so at
  most one live task per document generation. `claimed_by`/`claimed_at` are the fetch-next
  claim; `corrected_output` is the receipt as the reviewer left it (null: no edits), kept apart
  from `extraction_runs.output` so model output and reviewer changes stay distinguishable (D36).
- `review_edits`: the audit log, one row per changed field, never updated or deleted.
- Approve and reject are guarded transitions in the API, not jobs (ADR 0012).
- Reviewer names are self-reported text until user accounts exist.

Revision ID: 0006
Revises: 0005
"""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"

TASK_UPDATE = (
    "status, claimed_by, claimed_at, corrected_output, decided_by, decided_at, reason, updated_at"
)
GRANTS = [
    # Validate creates the task with its verdict; it never reads or changes one.
    "GRANT INSERT ON review_tasks TO validate",
    "GRANT SELECT ON review_tasks TO api",
    f"GRANT UPDATE ({TASK_UPDATE}) ON review_tasks TO api",
    # Deliver sends the reviewer-corrected receipt of an approved document.
    "GRANT SELECT ON review_tasks TO deliver",
    "GRANT SELECT, INSERT ON review_edits TO api",
]

REVIEWER = "char_length({col}) BETWEEN 1 AND 64"


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE review_tasks (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL,
          document_id uuid NOT NULL,
          generation integer NOT NULL CHECK (generation >= 1),
          stage_run_id uuid NOT NULL REFERENCES stage_runs (id),
          validation_result_id uuid NOT NULL UNIQUE REFERENCES validation_results (id),
          status text NOT NULL DEFAULT 'open'
            CHECK (status IN ('open', 'approved', 'rejected')),
          claimed_by text CHECK ({REVIEWER.format(col="claimed_by")}),
          claimed_at timestamptz,
          -- The whole receipt after the reviewer's edits, validated as `Receipt`.
          corrected_output jsonb,
          decided_by text CHECK ({REVIEWER.format(col="decided_by")}),
          decided_at timestamptz,
          reason text CHECK (char_length(reason) BETWEEN 1 AND 500),
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE (tenant_id, id),
          FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id),
          CHECK ((claimed_by IS NULL) = (claimed_at IS NULL)),
          CHECK ((status = 'open') = (decided_at IS NULL)),
          CHECK ((status = 'open') = (decided_by IS NULL)),
          CHECK ((status = 'rejected') = (reason IS NOT NULL))
        )
    """)
    # Fetch-next: the oldest open task.
    op.execute(
        "CREATE INDEX review_tasks_open ON review_tasks (tenant_id, created_at, id)"
        " WHERE status = 'open'"
    )
    op.execute(
        "CREATE INDEX review_tasks_document ON review_tasks (tenant_id, document_id, generation)"
    )
    op.execute(f"""
        CREATE TABLE review_edits (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          -- Insertion order: one request's edits share their `created_at`.
          seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
          tenant_id uuid NOT NULL,
          task_id uuid NOT NULL,
          -- A path into the receipt: `total`, `line_items/0/price`, `line_items`.
          field_path text NOT NULL CHECK (char_length(field_path) BETWEEN 1 AND 200),
          old_value jsonb NOT NULL,
          new_value jsonb NOT NULL,
          editor text NOT NULL CHECK ({REVIEWER.format(col="editor")}),
          created_at timestamptz NOT NULL DEFAULT now(),
          FOREIGN KEY (tenant_id, task_id) REFERENCES review_tasks (tenant_id, id)
        )
    """)
    op.execute("CREATE INDEX review_edits_task ON review_edits (tenant_id, task_id, created_at)")
    for table in ("review_tasks", "review_edits"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY tenant_isolation ON {table}
              USING (tenant_id = {TENANT}) WITH CHECK (tenant_id = {TENANT})
        """)
    for grant in GRANTS:
        op.execute(grant)


def downgrade() -> None:
    op.execute("DROP TABLE review_edits")
    op.execute("DROP TABLE review_tasks")
