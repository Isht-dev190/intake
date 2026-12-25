"""Follow-up sweep: run-history indexes, the importer's dataset label and its retry.

- Follow-up 96: `GET /runs/stages` pages on `(started_at, id)` and `GET /runs/summary` filters on
  `started_at`; `GET /runs/models` pages on `(created_at, id)`. Both tables had only a
  per-document index (and `extraction_runs` a bare `created_at` one), so each page scanned the
  tenant's runs. The new indexes lead with `tenant_id`, which every query carries through the
  RLS policy, and match the keyset order. Checked in tests/test_runs.py: the definitions in the
  catalog, and EXPLAIN as `api` under RLS (the tenant predicate is an index condition, and with
  sorts priced out each page is read in order from its new index with no Sort). That the
  planner prefers them at realistic volume is not measured.
- Follow-up 62: `documents.source_label`, the dataset and revision an import came from (for
  example `cord-v2@<revision>`), written by the importer. Null for every other document: the
  CHECK allows a label only on a `dataset` document in `public-samples`, which only `importer`
  can insert (migration 0001). No new grant: `importer` has INSERT on the whole table.
- Follow-up 63: `intake_retry_public_sample(document, generation)`, the operator retry for a
  public-samples document whose stage is dead. The API can't act for that tenant (migration
  0009) and `importer` has no UPDATE on documents, so a definer function does exactly what
  `POST /documents/{id}/retry` does there and nothing more: clear the dead stage at that
  generation and enqueue it (through `intake_enqueue_stage`, in the same transaction). Only
  `importer` may call it, and only with the public-samples tenant set; it returns the stage
  enqueued, or NULL when there is no dead stage at that generation. Same definer hygiene as
  migration 0002: qualified names, `pg_temp` last.

Revision ID: 0016
Revises: 0015
"""

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

PUBLIC_SAMPLES = "00000000-0000-4000-8000-000000000001"  # intake_api.tenancy
# A short, printable dataset name and revision: `cord-v2@<sha>`, `sroie@2019`.
LABEL_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:@/+-]{0,127}$"
RETRY_SIGNATURE = "intake_retry_public_sample(uuid, integer)"
# The position each stage starts from (intake_api.stages.TRANSITIONS), for every built stage.
STAGE_AT = {
    "received": "parse",
    "parsed": "extract",
    "extracted": "validate",
    "accepted": "deliver",
}
_POSITIONS = ", ".join(f"'{p}'" for p in STAGE_AT)
_CASES = " ".join(f"WHEN '{p}' THEN '{s}'" for p, s in STAGE_AT.items())
RETRY_FUNCTION = f"""
CREATE FUNCTION intake_retry_public_sample(p_document_id uuid, p_generation integer)
  RETURNS text
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_tenant uuid := NULLIF(pg_catalog.current_setting('app.tenant_id', true), '')::uuid;
  v_position text;
  v_stage text;
BEGIN
  IF v_tenant IS DISTINCT FROM '{PUBLIC_SAMPLES}'::uuid THEN
    RAISE EXCEPTION 'only public-samples documents are retried here'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  UPDATE public.documents
     SET stage_status = 'ok', failed_stage = NULL, updated_at = pg_catalog.now()
   WHERE id = p_document_id AND tenant_id = v_tenant AND generation = p_generation
     AND stage_status = 'dead' AND position IN ({_POSITIONS})
  RETURNING position INTO v_position;
  IF NOT FOUND THEN
    RETURN NULL;
  END IF;
  v_stage := CASE v_position {_CASES} END;
  PERFORM public.intake_enqueue_stage(v_stage, p_document_id, p_generation);
  RETURN v_stage;
END;
$$
"""


def upgrade() -> None:
    op.execute(
        "CREATE INDEX stage_runs_tenant_started ON stage_runs (tenant_id, started_at DESC, id DESC)"
    )
    op.execute(
        "CREATE INDEX extraction_runs_tenant_created ON extraction_runs"
        " (tenant_id, created_at DESC, id DESC)"
    )
    op.execute(f"""
        ALTER TABLE documents ADD COLUMN source_label text
          CONSTRAINT documents_source_label_valid CHECK (
            source_label IS NULL
            OR (source = 'dataset' AND tenant_id = '{PUBLIC_SAMPLES}'::uuid
                AND source_label ~ '{LABEL_PATTERN}'))
    """)
    op.execute(RETRY_FUNCTION)
    op.execute(f"REVOKE EXECUTE ON FUNCTION {RETRY_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {RETRY_SIGNATURE} TO importer")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {RETRY_SIGNATURE}")
    op.execute("ALTER TABLE documents DROP COLUMN source_label")
    op.execute("DROP INDEX extraction_runs_tenant_created")
    op.execute("DROP INDEX stage_runs_tenant_started")
