"""Follow-up sweep, API intake: inbox indexes, cancelling a reprocessed document's waiting jobs,
and expiring upload idempotency keys.

- Follow-up 15: `documents_inbox` was `(tenant_id, created_at DESC)`, without the `id` that the
  keyset order `(created_at, id)` ends with, so a page had to sort the rows sharing a timestamp.
  It now ends with `id DESC`, the order `GET /documents` reads in.
- Follow-up 91: `GET /documents` filters on `position` and `stage_status` before the page is
  cut. One index each, leading with `tenant_id` (every query carries it through the RLS
  policy) and ending with the keyset order. The `stage_status` one is partial, without the
  `ok` documents that are most of the table: the inbox filters on the other states only.
  Checked in tests/test_document_list.py with EXPLAIN as `api` under RLS (with sequential scans
  and sorts priced out, each filter reads its index in order with no Sort node); that the
  planner prefers them at realistic volume is not measured. The indexes are dropped and built
  inside the migration's transaction, without CONCURRENTLY: the build blocks writes to
  `documents` while it runs. Harmless on today's local databases; before this runs on a
  deployment with data, build them with CREATE INDEX CONCURRENTLY in a non-transactional
  migration instead (review of 2026-12-25).
- Follow-up 22: `intake_cancel_superseded_jobs(document, generation)` cancels the document's
  jobs still waiting in the queue (`todo`) from generations before the given one, which must be
  the document's current generation in the caller's tenant. `POST /documents/{id}/reprocess`
  calls it in its transaction after raising the generation: a queue retry scheduled minutes
  ahead holds the document's `ordered` lock, and the new generation's job would wait behind it
  only for it to end superseded. Running jobs (`doing`) are untouched: the stage-run fence
  stops them from writing. Only `api` may call it. Same definer hygiene as migration 0002:
  qualified names, `pg_temp` last, EXECUTE revoked from PUBLIC. Both functions here refuse the
  public-samples tenant, as `intake_enqueue_stage` does for `api` (migration 0009): they run as
  their owner, so `api`'s restrictive policy doesn't reach inside them.
- Follow-up 90: upload `Idempotency-Key`s expire after `IDEMPOTENCY_TTL` (24 hours, the
  follow-up's example; a first value, not measured). `intake_release_idempotency_key(key)`
  clears the key from the caller's tenant's document that holds it, only if that document is
  older than the TTL and the key is a client's (not an `email:` key the API derives, which
  keeps deduplicating re-delivered messages for good). `store_document` calls it in the insert
  transaction, so an expired key then creates a new document; the unique index stays as it is
  and is now unique over live keys, because an expired one is released before it is reused.
  The old document keeps everything but the key. Only `api` may call it; `api` gets no UPDATE
  on the column itself.

Revision ID: 0017
Revises: 0016
"""

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

PUBLIC_SAMPLES = "00000000-0000-4000-8000-000000000001"  # intake_api.tenancy
CANCEL_SIGNATURE = "intake_cancel_superseded_jobs(uuid, integer)"
CANCEL_FUNCTION = f"""
CREATE FUNCTION intake_cancel_superseded_jobs(p_document_id uuid, p_generation integer)
  RETURNS integer
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_tenant uuid := NULLIF(pg_catalog.current_setting('app.tenant_id', true), '')::uuid;
  v_cancelled integer;
BEGIN
  IF v_tenant IS NULL THEN
    RAISE EXCEPTION 'no tenant set' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF v_tenant = '{PUBLIC_SAMPLES}'::uuid THEN
    RAISE EXCEPTION 'api does not act for public-samples' USING ERRCODE = 'insufficient_privilege';
  END IF;
  PERFORM 1 FROM public.documents
    WHERE id = p_document_id AND tenant_id = v_tenant AND generation = p_generation;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'no document % at generation % for this tenant', p_document_id, p_generation
      USING ERRCODE = 'no_data_found';
  END IF;
  UPDATE public.procrastinate_jobs
    SET status = 'cancelled'::public.procrastinate_job_status
    WHERE status = 'todo'::public.procrastinate_job_status
      AND lock = p_document_id::text
      AND args ->> 'tenant_id' = v_tenant::text
      AND args ->> 'document_id' = p_document_id::text
      AND (args ->> 'generation')::integer < p_generation;
  GET DIAGNOSTICS v_cancelled = ROW_COUNT;
  RETURN v_cancelled;
END;
$$
"""


IDEMPOTENCY_TTL = "24 hours"  # intake_api.documents.IDEMPOTENCY_TTL_S
RELEASE_SIGNATURE = "intake_release_idempotency_key(text)"
RELEASE_FUNCTION = f"""
CREATE FUNCTION intake_release_idempotency_key(p_key text)
  RETURNS boolean
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_tenant uuid := NULLIF(pg_catalog.current_setting('app.tenant_id', true), '')::uuid;
BEGIN
  IF v_tenant IS NULL THEN
    RAISE EXCEPTION 'no tenant set' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF v_tenant = '{PUBLIC_SAMPLES}'::uuid THEN
    RAISE EXCEPTION 'api does not act for public-samples' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF p_key IS NULL OR pg_catalog.starts_with(p_key, 'email:') THEN
    RETURN false;
  END IF;
  UPDATE public.documents
    SET idempotency_key = NULL
    WHERE tenant_id = v_tenant
      AND idempotency_key = p_key
      AND created_at < pg_catalog.now() - interval '{IDEMPOTENCY_TTL}';
  RETURN FOUND;
END;
$$
"""


def upgrade() -> None:
    op.execute("DROP INDEX documents_inbox")
    op.execute("CREATE INDEX documents_inbox ON documents (tenant_id, created_at DESC, id DESC)")
    op.execute(
        "CREATE INDEX documents_inbox_position"
        " ON documents (tenant_id, position, created_at DESC, id DESC)"
    )
    op.execute(
        "CREATE INDEX documents_inbox_stage_status"
        " ON documents (tenant_id, stage_status, created_at DESC, id DESC)"
        " WHERE stage_status <> 'ok'"
    )
    op.execute(CANCEL_FUNCTION)
    op.execute(f"REVOKE EXECUTE ON FUNCTION {CANCEL_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {CANCEL_SIGNATURE} TO api")
    op.execute(RELEASE_FUNCTION)
    op.execute(f"REVOKE EXECUTE ON FUNCTION {RELEASE_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {RELEASE_SIGNATURE} TO api")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {RELEASE_SIGNATURE}")
    op.execute(f"DROP FUNCTION {CANCEL_SIGNATURE}")
    op.execute("DROP INDEX documents_inbox_stage_status")
    op.execute("DROP INDEX documents_inbox_position")
    op.execute("DROP INDEX documents_inbox")
    op.execute("CREATE INDEX documents_inbox ON documents (tenant_id, created_at DESC)")
