"""Validation results (1.6; D36) and deferred stage runs (maintainer decision 2026-12-24: a
document stopped by a spend cap or a provider quota waits, it doesn't go dead).

- `validation_results`: one row per validate run, with the rule results and the decision.
- `stage_runs.outcome` gains `deferred`: the attempt didn't run its work to an end and doesn't
  count against the stage's attempts.
- `documents.stage_status` gains `waiting`: the document's next stage is deferred until a set
  time (the UI shows why, from the stage run's error class).

Revision ID: 0004
Revises: 0003
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"

GRANTS = [
    "GRANT SELECT, INSERT ON validation_results TO validate",
    "GRANT SELECT ON validation_results TO api",
]


def upgrade() -> None:
    op.execute("ALTER TABLE stage_runs DROP CONSTRAINT stage_runs_outcome_check")
    op.execute("""
        ALTER TABLE stage_runs ADD CONSTRAINT stage_runs_outcome_check CHECK (outcome IN (
          'running', 'succeeded', 'retrying', 'dead', 'superseded', 'duplicate', 'deferred'))
    """)
    op.execute("ALTER TABLE documents DROP CONSTRAINT documents_stage_status_check")
    op.execute("""
        ALTER TABLE documents ADD CONSTRAINT documents_stage_status_check
          CHECK (stage_status IN ('ok', 'retrying', 'waiting', 'dead'))
    """)
    op.execute("""
        CREATE TABLE validation_results (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL,
          document_id uuid NOT NULL,
          generation integer NOT NULL CHECK (generation >= 1),
          stage_run_id uuid REFERENCES stage_runs (id),
          extraction_run_id uuid NOT NULL REFERENCES extraction_runs (id),
          parse_artefact_id uuid REFERENCES artefacts (id),
          rules_version text NOT NULL,
          decision text NOT NULL CHECK (decision IN ('accepted', 'needs_review')),
          -- `intake_api.rules.Verdict.as_json()`: per-field states and every rule result.
          verdict jsonb NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(),
          FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id)
        )
    """)
    op.execute(
        "CREATE INDEX validation_results_document ON validation_results"
        " (tenant_id, document_id, generation, created_at DESC)"
    )
    op.execute("ALTER TABLE validation_results ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE validation_results FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        CREATE POLICY tenant_isolation ON validation_results
          USING (tenant_id = {TENANT}) WITH CHECK (tenant_id = {TENANT})
    """)
    for grant in GRANTS:
        op.execute(grant)


def downgrade() -> None:
    op.execute("DROP TABLE validation_results")
    op.execute("ALTER TABLE documents DROP CONSTRAINT documents_stage_status_check")
    op.execute("""
        ALTER TABLE documents ADD CONSTRAINT documents_stage_status_check
          CHECK (stage_status IN ('ok', 'retrying', 'dead'))
    """)
    op.execute("ALTER TABLE stage_runs DROP CONSTRAINT stage_runs_outcome_check")
    op.execute("""
        ALTER TABLE stage_runs ADD CONSTRAINT stage_runs_outcome_check CHECK (outcome IN (
          'running', 'succeeded', 'retrying', 'dead', 'superseded', 'duplicate'))
    """)
