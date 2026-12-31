"""Pushing a delivered document's output to one destination on request (6.6; ADR 0026,
proposed), and a source filter for the inbox list.

- `exports`: one push request. The API writes it (`POST /documents/{id}/exports`, the Intake
  MCP server's `push_document`): the document and generation, the destination (a webhook
  endpoint or the tenant's Sheets target, by ID) and the caller's `Idempotency-Key`, unique per
  tenant. The deliver service does the rest: it hands the request off to the existing outbox
  (one `deliveries` row, or one `sheet_exports` row, written with the body or cells it builds
  itself from the accepted result) and records which row (`delivery_id`, `sheet_export_id`), or
  why it refused (`refused` with an error class: the destination is gone or disabled), that a
  reprocess made the generation stale (`superseded`), or that the hand-off couldn't be done
  (`failed`, with the error's class). The API may insert the request's own columns only; it
  never writes an outbox row, a body or a cell, and gains no credential: webhook secrets and
  Sheets tokens stay readable by `deliver` only (migrations 0007, 0021).
- `intake_enqueue_export(uuid)`: the job for one queued export, in the caller's transaction, as
  `intake_enqueue_stage` does for a stage (migration 0002): task `intake.export` on queue
  `export`, which the deliver worker also runs. Only `api` may call it; it refuses with no
  tenant set, for public-samples, and for an export of another tenant or not `queued`. The
  queueing lock (`export:<id>`) makes a second enqueue of one export a no-op (NULL). Its lock
  is the document's ID, the stage jobs' lock (migration 0005), so two pushes of one document,
  or a push and that document's stage job, never run at the same time.
- `documents_inbox_source`: `GET /documents?source=` in keyset order, as the position and
  stage-status filters of migration 0017.

Tenant-owned as every table: RLS forced, the tenant policy, `api_not_public_samples` (migration
0009) and a CHECK refusing the public-samples tenant; the link to `documents` is a composite
tenant key (migration 0011's rule). `delivery_id` and `sheet_export_id` carry no foreign key:
a Sheets disconnect deletes its export log (migration 0021's cascade), and the export keeps its
own record of the hand-off.

Same definer hygiene as migration 0002: qualified names, `pg_temp` last, EXECUTE revoked from
PUBLIC. The downgrade drops all three.

Revision ID: 0035
Revises: 0034
"""

from alembic import op

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None

TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
PUBLIC_SAMPLES = "00000000-0000-4000-8000-000000000001"  # intake_api.tenancy
# intake_api.exports: the export's own state; the outbox row it was handed to has its own.
STATUSES = ("queued", "handed_off", "refused", "superseded", "failed")
KINDS = ("webhook", "sheets")
ENQUEUE_SIGNATURE = "intake_enqueue_export(uuid)"

GRANTS = [
    # The request's own columns only: the API can't write a status, an outbox link or an error.
    "GRANT SELECT ON exports TO api",
    "GRANT INSERT (tenant_id, document_id, generation, destination_kind, destination_id,"
    " idempotency_key, requested_by) ON exports TO api",
    "GRANT SELECT ON exports TO deliver",
    "GRANT UPDATE (status, delivery_id, sheet_export_id, error_class, updated_at)"
    " ON exports TO deliver",
]


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


ENQUEUE_FUNCTION = f"""
CREATE FUNCTION intake_enqueue_export(p_export_id uuid)
  RETURNS bigint
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  v_tenant uuid := NULLIF(current_setting('app.tenant_id', true), '')::uuid;
  v_document uuid;
  v_ids bigint[];
BEGIN
  IF v_tenant IS NULL THEN
    RAISE EXCEPTION 'no tenant set' USING ERRCODE = 'insufficient_privilege';
  END IF;
  IF v_tenant = '{PUBLIC_SAMPLES}'::uuid THEN
    RAISE EXCEPTION 'no exports for public-samples' USING ERRCODE = 'insufficient_privilege';
  END IF;
  SELECT document_id INTO v_document FROM public.exports
    WHERE id = p_export_id AND tenant_id = v_tenant AND status = 'queued';
  IF NOT FOUND THEN
    RAISE EXCEPTION 'no queued export % for this tenant', p_export_id
      USING ERRCODE = 'no_data_found';
  END IF;
  BEGIN
    v_ids := public.procrastinate_defer_jobs_v2(ARRAY[ROW(
      'export',
      'intake.export',
      0,
      v_document::text,
      'export:' || p_export_id::text,
      jsonb_build_object('tenant_id', v_tenant, 'export_id', p_export_id),
      NULL,
      'ordered'
    )::public.procrastinate_job_to_defer_v2]);
  EXCEPTION WHEN unique_violation THEN
    RETURN NULL;
  END;
  RETURN v_ids[1];
END;
$$
"""


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE exports (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          document_id uuid NOT NULL,
          generation integer NOT NULL CHECK (generation >= 1),
          destination_kind text NOT NULL CHECK (destination_kind IN ({_in(KINDS)})),
          destination_id uuid NOT NULL,
          -- The caller's Idempotency-Key: 1-255 printable ASCII, unique per tenant.
          idempotency_key text NOT NULL CHECK (idempotency_key ~ '^[ -~]{{1,255}}$'),
          -- `ratelimit.caller_scope`: `key:<prefix>`, `user:<id>` or the dev scope.
          requested_by text NOT NULL CHECK (length(requested_by) BETWEEN 1 AND 128),
          status text NOT NULL DEFAULT 'queued' CHECK (status IN ({_in(STATUSES)})),
          delivery_id uuid,
          sheet_export_id uuid,
          error_class text CHECK (error_class ~ '^[A-Za-z]{{1,64}}$'),
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT exports_not_public_samples CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid),
          CONSTRAINT exports_tenant_id_document_id_fkey
            FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id),
          CONSTRAINT exports_delivery_is_webhook
            CHECK (delivery_id IS NULL OR destination_kind = 'webhook'),
          CONSTRAINT exports_sheet_export_is_sheets
            CHECK (sheet_export_id IS NULL OR destination_kind = 'sheets'),
          UNIQUE (tenant_id, idempotency_key),
          UNIQUE (tenant_id, id)
        )
    """)
    op.execute(
        "CREATE INDEX exports_document"
        " ON exports (tenant_id, document_id, created_at DESC, id DESC)"
    )
    op.execute("ALTER TABLE exports ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE exports FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        CREATE POLICY tenant_isolation ON exports
          USING (tenant_id = {TENANT}) WITH CHECK (tenant_id = {TENANT})
    """)
    op.execute(f"""
        CREATE POLICY api_not_public_samples ON exports AS RESTRICTIVE FOR ALL TO api
          USING (tenant_id <> '{PUBLIC_SAMPLES}'::uuid)
          WITH CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid)
    """)
    for grant in GRANTS:
        op.execute(grant)
    op.execute(ENQUEUE_FUNCTION)
    op.execute(f"REVOKE EXECUTE ON FUNCTION {ENQUEUE_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {ENQUEUE_SIGNATURE} TO api")
    op.execute(
        "CREATE INDEX documents_inbox_source"
        " ON documents (tenant_id, source, created_at DESC, id DESC)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX documents_inbox_source")
    op.execute(f"DROP FUNCTION {ENQUEUE_SIGNATURE}")
    op.execute("DROP TABLE exports")
