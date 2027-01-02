"""Public samples: held at `parsed` unless asked, and re-parsed in place (follow-ups 64, 327).

- Follow-up 64: `documents.hold_at_parsed`. Every import used to queue extract after parse, so
  an extract worker started in a model mode called the model on every queued CORD document
  (public samples pass the provider data guard). A held document gets no extract job:
  `intake_api.queue.enqueue` returns None for it, and the sweeper does not count it as waiting
  for one. The importer holds every document unless asked (`intake-import --extract`), and
  records the choice on the row. A CHECK allows the hold only on a `dataset` document in
  `public-samples`, which only `importer` can insert (migration 0001), so no other tenant's
  pipeline can be stopped by it. Existing dataset documents are held too (they were imported
  before the opt-in existed), and their extract jobs still waiting (`todo`) are cancelled: the
  rows that the old behaviour queued, which a model-mode worker would otherwise run.
- Follow-up 327: `intake_reparse_public_sample(document, generation, hold_at_parsed)`. A
  re-parse (`intake-import --reparse`, the eval's `ParseCache`) used to add a new document of
  the same bytes each time, because `importer` has no UPDATE on documents and the API can't act
  for `public-samples` (migration 0009). This definer function does there what
  `POST /documents/{id}/reprocess` from `received` does for other tenants: raise the
  generation, put the document back at `received` with its stage cleared, close an older
  generation's open review task as `superseded`, cancel older generations' waiting jobs (as
  `intake_cancel_superseded_jobs`, which refuses public-samples, does), and enqueue parse
  (through `intake_enqueue_stage`), in the caller's transaction. It also sets the hold, so a
  re-parse asks again whether extract may follow. It returns the new generation, or NULL when
  the document is not a public-samples dataset document at that generation. Only `importer`
  may call it, and only with the public-samples tenant set (ADR 0017 note: like
  `intake_retry_public_sample`, migration 0016, it is the importer's one narrow write on rows it
  can't update). Same definer hygiene as migration 0002: qualified names, `pg_temp` last,
  EXECUTE revoked from PUBLIC. Older generations' artefacts are kept.

Revision ID: 0028
Revises: 0027
"""

from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None

PUBLIC_SAMPLES = "00000000-0000-4000-8000-000000000001"  # intake_api.tenancy
SUPERSEDED_REASON = "superseded by reprocess"  # intake_api.documents.SUPERSEDED_REASON
REPARSE_SIGNATURE = "intake_reparse_public_sample(uuid, integer, boolean)"
REPARSE_FUNCTION = f"""
CREATE FUNCTION intake_reparse_public_sample(
  p_document_id uuid, p_generation integer, p_hold_at_parsed boolean)
  RETURNS integer
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_tenant uuid := NULLIF(pg_catalog.current_setting('app.tenant_id', true), '')::uuid;
  v_generation integer;
BEGIN
  IF v_tenant IS DISTINCT FROM '{PUBLIC_SAMPLES}'::uuid THEN
    RAISE EXCEPTION 'only public-samples documents are re-parsed here'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF p_hold_at_parsed IS NULL THEN
    RAISE EXCEPTION 'hold_at_parsed must be true or false'
      USING ERRCODE = 'invalid_parameter_value';
  END IF;
  -- The document row first, then its task rows: the lock order of the API's reprocess.
  UPDATE public.documents
     SET generation = generation + 1, position = 'received', stage_status = 'ok',
         failed_stage = NULL, rejected_reason = NULL, hold_at_parsed = p_hold_at_parsed,
         updated_at = pg_catalog.now()
   WHERE id = p_document_id AND tenant_id = v_tenant AND generation = p_generation
     AND source = 'dataset'
  RETURNING generation INTO v_generation;
  IF NOT FOUND THEN
    RETURN NULL;
  END IF;
  UPDATE public.review_tasks
     SET status = 'superseded', decided_at = pg_catalog.now(), reason = '{SUPERSEDED_REASON}',
         updated_at = pg_catalog.now()
   WHERE tenant_id = v_tenant AND document_id = p_document_id AND generation < v_generation
     AND status = 'open';
  UPDATE public.procrastinate_jobs
     SET status = 'cancelled'::public.procrastinate_job_status
   WHERE status = 'todo'::public.procrastinate_job_status
     AND lock = p_document_id::text
     AND args ->> 'tenant_id' = v_tenant::text
     AND args ->> 'document_id' = p_document_id::text
     AND (args ->> 'generation')::integer < v_generation;
  PERFORM public.intake_enqueue_stage('parse', p_document_id, v_generation);
  RETURN v_generation;
END;
$$
"""


def upgrade() -> None:
    op.execute(f"""
        ALTER TABLE documents ADD COLUMN hold_at_parsed boolean NOT NULL DEFAULT false
          CONSTRAINT documents_hold_only_public_samples CHECK (
            NOT hold_at_parsed
            OR (source = 'dataset' AND tenant_id = '{PUBLIC_SAMPLES}'::uuid))
    """)
    # RLS is forced on documents, for its owner too; lifted for this one update, as in 0018.
    op.execute("ALTER TABLE documents NO FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        UPDATE documents SET hold_at_parsed = true
         WHERE source = 'dataset' AND tenant_id = '{PUBLIC_SAMPLES}'::uuid
    """)
    op.execute("ALTER TABLE documents FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        UPDATE procrastinate_jobs SET status = 'cancelled'::procrastinate_job_status
         WHERE status = 'todo'::procrastinate_job_status AND task_name = 'intake.extract'
           AND args ->> 'tenant_id' = '{PUBLIC_SAMPLES}'
    """)
    op.execute(REPARSE_FUNCTION)
    op.execute(f"REVOKE EXECUTE ON FUNCTION {REPARSE_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {REPARSE_SIGNATURE} TO importer")


def downgrade() -> None:
    # Cancelled jobs stay cancelled: a held document's extract was never wanted.
    op.execute(f"DROP FUNCTION {REPARSE_SIGNATURE}")
    op.execute("ALTER TABLE documents DROP COLUMN hold_at_parsed")
