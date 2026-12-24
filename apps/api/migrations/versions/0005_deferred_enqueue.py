"""Deferred stage jobs (ADR 0015 amendment 2026-12-24): `intake_enqueue_stage` takes an optional
time to run at, so a stage stopped by a spend cap or a provider quota can wait for it.

The three-argument function is replaced by one with a fourth argument, `p_scheduled_at`, that
defaults to NULL (run now): existing three-argument calls keep working. Same definer hygiene as
migration 0002 (review 1.3, H1): qualified names, `pg_temp` last, EXECUTE revoked from PUBLIC
and granted to the same roles as before.

- A scheduled job takes the document lock in `mutex` mode, not `ordered`: a job waiting for a
  later time then doesn't hold the lock, so a reprocess's new job for the same document isn't
  stuck behind it. Once due it takes turns like any other job.
- At most two days ahead: a deferral waits for the next UTC midnight or a Retry-After of at most
  24 h; anything further is a bug.

Revision ID: 0005
Revises: 0004
"""

import importlib.util
from pathlib import Path

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

STAGES = ("parse", "extract", "validate", "deliver")
ENQUEUERS = "api, importer, maintenance, parse_driver, extract, validate, deliver"
OLD_SIGNATURE = "intake_enqueue_stage(text, uuid, integer)"
NEW_SIGNATURE = "intake_enqueue_stage(text, uuid, integer, timestamptz)"

ENQUEUE_FUNCTION = f"""
CREATE FUNCTION intake_enqueue_stage(
  p_stage text, p_document_id uuid, p_generation integer, p_scheduled_at timestamptz DEFAULT NULL)
  RETURNS bigint
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_tenant uuid := NULLIF(current_setting('app.tenant_id', true), '')::uuid;
  v_ids bigint[];
BEGIN
  IF p_stage IS NULL OR p_stage NOT IN ({", ".join(f"'{s}'" for s in STAGES)}) THEN
    RAISE EXCEPTION 'unknown stage %', p_stage USING ERRCODE = 'invalid_parameter_value';
  END IF;
  IF p_scheduled_at > pg_catalog.now() + interval '2 days' THEN
    RAISE EXCEPTION 'a stage job may be scheduled at most two days ahead'
      USING ERRCODE = 'invalid_parameter_value';
  END IF;
  IF v_tenant IS NULL THEN
    RAISE EXCEPTION 'no tenant set' USING ERRCODE = 'insufficient_privilege';
  END IF;
  PERFORM 1 FROM public.documents
    WHERE id = p_document_id AND tenant_id = v_tenant AND generation = p_generation;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'no document % at generation % for this tenant', p_document_id, p_generation
      USING ERRCODE = 'no_data_found';
  END IF;
  BEGIN
    v_ids := public.procrastinate_defer_jobs_v2(ARRAY[ROW(
      p_stage,
      'intake.' || p_stage,
      0,
      p_document_id::text,
      p_stage || ':' || p_document_id::text || ':' || p_generation::text,
      jsonb_build_object(
        'tenant_id', v_tenant, 'document_id', p_document_id, 'generation', p_generation),
      p_scheduled_at,
      CASE WHEN p_scheduled_at IS NULL THEN 'ordered' ELSE 'mutex' END
    )::public.procrastinate_job_to_defer_v2]);
  EXCEPTION WHEN unique_violation THEN
    RETURN NULL;
  END;
  RETURN v_ids[1];
END;
$$
"""


def upgrade() -> None:
    op.execute(f"DROP FUNCTION {OLD_SIGNATURE}")
    op.execute(ENQUEUE_FUNCTION)
    op.execute(f"REVOKE EXECUTE ON FUNCTION {NEW_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {NEW_SIGNATURE} TO {ENQUEUERS}")


def _migration_0002_function() -> str:
    path = Path(__file__).with_name("0002_job_queue.py")
    spec = importlib.util.spec_from_file_location("intake_migration_0002", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("migration 0002 not found")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return str(module.ENQUEUE_FUNCTION)


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {NEW_SIGNATURE}")
    op.execute(_migration_0002_function())
    op.execute(f"REVOKE EXECUTE ON FUNCTION {OLD_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {OLD_SIGNATURE} TO {ENQUEUERS}")
