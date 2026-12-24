"""Extraction runs: one row per model call, with its provenance and cost (1.5; PROJECT.md data
model, ADR 0004, ADR 0014, CLAUDE.md §4), and a global spend total for the per-day cap.

Revision ID: 0003
Revises: 0002
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"

GRANTS = [
    "GRANT SELECT, INSERT ON extraction_runs TO extract",
    "GRANT SELECT ON extraction_runs TO api, validate",
    "GRANT EXECUTE ON FUNCTION intake_model_spend_today() TO extract",
]

# The per-day model-spend cap (CLAUDE.md §5) is across every tenant, but RLS shows `extract` only
# the current tenant's runs. This returns the one number the cap needs and nothing else. Same
# definer hygiene as intake_enqueue_stage (review 1.3, H1): qualified names, pg_temp last.
SPEND_FUNCTION = """
CREATE FUNCTION intake_model_spend_today() RETURNS numeric
  LANGUAGE sql
  STABLE
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
  SELECT coalesce(sum(cost_usd), 0)::numeric
  FROM public.extraction_runs
  WHERE created_at >= date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
$$
"""


def upgrade() -> None:
    op.execute("""
        CREATE TABLE extraction_runs (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL,
          document_id uuid NOT NULL,
          generation integer NOT NULL CHECK (generation >= 1),
          stage_run_id uuid REFERENCES stage_runs (id),
          provider text NOT NULL,
          model_requested text NOT NULL,
          model_served text,
          model_digest text,
          input_mode text NOT NULL CHECK (input_mode IN ('text', 'image', 'hybrid')),
          thinking boolean NOT NULL,
          prompt_hash text NOT NULL CHECK (prompt_hash ~ '^[0-9a-f]{64}$'),
          schema_version text NOT NULL,
          pipeline_version text NOT NULL,
          parse_artefact_id uuid REFERENCES artefacts (id),
          -- The output allowance asked for, the provider's stop reason (a cut at max tokens
          -- reads differently from a bad answer), and whether the inputs were cut to fit.
          max_output_tokens integer CHECK (max_output_tokens > 0),
          finish_reason text,
          input_truncated boolean NOT NULL DEFAULT false,
          -- The validated output (a receipt), or NULL when the call or validation failed.
          output jsonb,
          outcome text NOT NULL CHECK (outcome IN ('valid', 'invalid', 'error', 'refused')),
          repair_attempts integer NOT NULL DEFAULT 0 CHECK (repair_attempts BETWEEN 0 AND 1),
          error_class text,
          input_tokens integer CHECK (input_tokens >= 0),
          output_tokens integer CHECK (output_tokens >= 0),
          latency_ms integer CHECK (latency_ms >= 0),
          cost_usd numeric(12, 6) NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
          created_at timestamptz NOT NULL DEFAULT now(),
          FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id),
          CHECK ((outcome = 'valid') = (output IS NOT NULL))
        )
    """)
    op.execute(
        "CREATE INDEX extraction_runs_document ON extraction_runs"
        " (tenant_id, document_id, generation, created_at DESC)"
    )
    op.execute("CREATE INDEX extraction_runs_created ON extraction_runs (created_at)")
    op.execute("ALTER TABLE extraction_runs ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE extraction_runs FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        CREATE POLICY tenant_isolation ON extraction_runs
          USING (tenant_id = {TENANT}) WITH CHECK (tenant_id = {TENANT})
    """)
    # The spend total reads every tenant's rows: the definer (owner) needs a policy that lets it.
    # FORCE RLS applies to the owner too, so this permissive policy is scoped to `migrator`.
    op.execute("""
        CREATE POLICY owner_reads_spend ON extraction_runs FOR SELECT TO migrator USING (true)
    """)
    op.execute(SPEND_FUNCTION)
    op.execute("REVOKE EXECUTE ON FUNCTION intake_model_spend_today() FROM PUBLIC")
    for grant in GRANTS:
        op.execute(grant)


def downgrade() -> None:
    op.execute("DROP FUNCTION intake_model_spend_today()")
    op.execute("DROP TABLE extraction_runs")
