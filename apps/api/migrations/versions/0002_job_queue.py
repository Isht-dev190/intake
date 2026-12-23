"""Job queue: Procrastinate 3.12.0's schema, a tenant-checked enqueue function, and grants
(ADR 0011, ADR 0012, ADR 0017).

Revision ID: 0002
Revises: 0001
"""

from pathlib import Path

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

SCHEMA_SQL = Path(__file__).resolve().parents[1] / "sql" / "procrastinate_3.12.0_schema.sql"
STAGES = ("parse", "extract", "validate", "deliver")
WORKERS = "parse_driver, extract, validate, deliver"
ENQUEUERS = f"api, importer, maintenance, {WORKERS}"

# The one way to create a stage job (ADR 0011's `enqueue`). It runs as its owner (`migrator`),
# so callers need no rights on Procrastinate's tables at all: `api` and `importer` can enqueue
# but not read, change or delete any job (follow-up 6). It takes the tenant from the caller's
# transaction, never from an argument, and the document must be visible under it. That tenant is
# whatever the caller set: this checks consistency, it is not a boundary against a compromised
# role (ADR 0017).
# Definer-rights hygiene (PostgreSQL docs, "Writing SECURITY DEFINER Functions Safely"): every
# name is schema-qualified and `pg_temp` comes last in the search path, so a caller's temporary
# table can't stand in for `documents` or `procrastinate_jobs` (review 1.3, H1). Temporary
# objects are also revoked from PUBLIC below.
#  - queue: the stage, so each stage has its own worker pool (ADR 0012 bulkheads);
#  - lock: the document, so the queue hands out one job per document at a time. Delivery is
#    still at least once: a stalled worker's job can run again while the first run goes on, and
#    the stage-run fence in `intake_api.stages` keeps the stale run from writing;
#  - queueing lock: stage, document and generation, so a second enqueue of a job that is still
#    waiting is a no-op (returns NULL) rather than a duplicate.
ENQUEUE_FUNCTION = f"""
CREATE FUNCTION intake_enqueue_stage(p_stage text, p_document_id uuid, p_generation integer)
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

# The committed grants list (ADR 0017); tests/test_catalog.py checks the database against it.
GRANTS = [
    # Workers fetch, heartbeat, finish and retry jobs. They never create or delete jobs: the next
    # stage is enqueued through intake_enqueue_stage, and cleanup is `maintenance`'s.
    f"GRANT SELECT, UPDATE ON procrastinate_jobs TO {WORKERS}",
    "GRANT SELECT, INSERT, UPDATE, DELETE ON procrastinate_jobs TO maintenance",
    # Status triggers record an event row as the role that changed the job.
    f"GRANT INSERT ON procrastinate_events TO {WORKERS}",
    "GRANT SELECT, INSERT, DELETE ON procrastinate_events TO maintenance",
    f"GRANT SELECT, INSERT, UPDATE, DELETE ON procrastinate_workers TO {WORKERS}, maintenance",
    "GRANT SELECT, INSERT, UPDATE, DELETE ON procrastinate_periodic_defers TO maintenance",
    f"GRANT USAGE ON SEQUENCE procrastinate_events_id_seq TO {WORKERS}, maintenance",
    "GRANT USAGE ON SEQUENCE procrastinate_jobs_id_seq, procrastinate_periodic_defers_id_seq"
    " TO maintenance",
    f"GRANT EXECUTE ON FUNCTION intake_enqueue_stage(text, uuid, integer) TO {ENQUEUERS}",
    # Closing the stage run of a job whose worker died and that is out of attempts.
    "GRANT UPDATE (outcome, error_class, finished_at) ON stage_runs TO maintenance",
]


def upgrade() -> None:
    # Straight to psycopg, in the migration's transaction, with no parameters: nothing parses
    # the file's `::` casts or `%` signs, and psycopg runs a parameterless multi-statement script.
    raw = op.get_bind().connection.driver_connection
    if raw is None:
        raise RuntimeError("migration 0002 needs a live psycopg connection")
    raw.execute(SCHEMA_SQL.read_text(encoding="utf-8"))
    op.execute(ENQUEUE_FUNCTION)
    # Functions are executable by PUBLIC by default. Procrastinate's are invoker-rights, so the
    # table grants above are the real limit; revoking still keeps the catalog honest.
    op.execute("REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC")
    # And for functions later migrations create (review 1.3, L8). Global, for the migrating role:
    # a schema-level entry can't revoke a global default.
    op.execute("ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC")
    # No service needs temporary tables, and they are how a caller shadows tables a definer
    # function reads (review 1.3, H1). `migrator` owns the database, so it can revoke this.
    op.execute("""
        DO $$ BEGIN
          EXECUTE format('REVOKE TEMPORARY ON DATABASE %I FROM PUBLIC', current_database());
        END $$
    """)
    op.execute(f"""
        DO $$
        DECLARE f regprocedure;
        BEGIN
          FOR f IN SELECT p.oid::regprocedure FROM pg_proc p
                   JOIN pg_namespace n ON n.oid = p.pronamespace
                   WHERE n.nspname = 'public' AND p.proname LIKE 'procrastinate%'
          LOOP
            EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO {WORKERS}, maintenance', f);
          END LOOP;
        END $$;
    """)
    for grant in GRANTS:
        op.execute(grant)
    # Finding a document's jobs, live or ended (the sweeper, ADR 0011), without a scan of every
    # job. Cleanup keeps the table bounded.
    op.execute("CREATE INDEX intake_jobs_document ON procrastinate_jobs ((args->>'document_id'))")


def downgrade() -> None:
    op.execute("ALTER DEFAULT PRIVILEGES GRANT EXECUTE ON FUNCTIONS TO PUBLIC")
    op.execute("""
        DO $$ BEGIN
          EXECUTE format('GRANT TEMPORARY ON DATABASE %I TO PUBLIC', current_database());
        END $$
    """)
    op.execute("DROP FUNCTION intake_enqueue_stage(text, uuid, integer)")
    op.execute("""
        DROP TABLE procrastinate_events, procrastinate_periodic_defers, procrastinate_jobs,
          procrastinate_workers CASCADE
    """)
    op.execute("""
        DO $$
        DECLARE f regprocedure;
        BEGIN
          FOR f IN SELECT p.oid::regprocedure FROM pg_proc p
                   JOIN pg_namespace n ON n.oid = p.pronamespace
                   WHERE n.nspname = 'public' AND p.proname LIKE 'procrastinate%'
          LOOP
            EXECUTE format('DROP FUNCTION %s', f);
          END LOOP;
        END $$;
    """)
    op.execute("""
        DROP TYPE procrastinate_job_to_defer_v2, procrastinate_job_status,
          procrastinate_job_event_type, procrastinate_lock_mode
    """)
