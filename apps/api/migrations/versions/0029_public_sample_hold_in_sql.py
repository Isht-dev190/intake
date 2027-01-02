"""The public-sample hold enforced in SQL too, and held documents left `waiting` settled
(follow-ups 432, 431).

- Follow-up 432: `intake_enqueue_stage` (migrations 0005, 0009) refuses an extract job for a
  document held at `parsed` (`documents.hold_at_parsed`, migration 0028), with
  `object_not_in_prerequisite_state`. `intake_api.queue.enqueue` already returns None for one
  before it reaches the database, so the stage handoff, the sweeper and the deferral path never
  see the error; it stops a definer that enqueues extract from going round the hold. The
  `api` guard of 0009 still comes first. `CREATE OR REPLACE` keeps the function's owner and its
  EXECUTE grants.
- `intake_retry_public_sample` (migration 0016) no longer revives a held document dead at
  extract: it returns NULL and the document stays dead, where an operator sees it
  (`intake-import --reparse --extract` is the path that releases a held document). A held
  document dead at any other stage is retried as before; so is a document not held.
- Follow-up 431: migration 0028 cancelled every waiting extract job in public-samples, so a
  held document that was `waiting` at `parsed` (a deferred extract) kept `waiting` with no job,
  and the sweeper skips held documents at `parsed`. The upgrade first cancels any extract job
  still waiting (`todo`) for a held document (one `intake-import --retry` queued after 0028,
  through the gap 432 closes), then puts every held document `waiting` at `parsed` with no
  extract job of its generation waiting or running back to `ok`: the state a held document is
  in after its parse. A running (`doing`) job is left alone, and so is its document.

Downgrade restores both functions as 0009 and 0016 left them; the settled documents and the
cancelled jobs stay as they are (a held document's extract was never wanted).

Revision ID: 0029
Revises: 0028
"""

import importlib.util
from pathlib import Path
from types import ModuleType

from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None

PUBLIC_SAMPLES = "00000000-0000-4000-8000-000000000001"  # intake_api.tenancy


def _migration(name: str) -> ModuleType:
    path = Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"intake_migration_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"migration {name} not found")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _replace_once(text: str, old: str, new: str, what: str) -> str:
    if text.count(old) != 1:
        raise RuntimeError(f"{what} changed shape")
    return text.replace(old, new)


def _enqueue_0009() -> str:
    """`intake_enqueue_stage` as migration 0009 left it (0005's function with the api guard)."""
    m = _migration("0009_api_not_public_samples.py")
    return str(m._migration_0005_function()).replace(m._GUARD_ANCHOR, m._GUARD + m._GUARD_ANCHOR)


_DOCUMENT_CHECK = """  PERFORM 1 FROM public.documents
    WHERE id = p_document_id AND tenant_id = v_tenant AND generation = p_generation;
  IF NOT FOUND THEN
"""
_HELD_CHECK = """  SELECT hold_at_parsed INTO v_held FROM public.documents
    WHERE id = p_document_id AND tenant_id = v_tenant AND generation = p_generation;
  IF NOT FOUND THEN
"""
_HELD_REFUSAL = """  IF p_stage = 'extract' AND v_held THEN
    RAISE EXCEPTION 'document % is held at parsed: no extract job', p_document_id
      USING ERRCODE = 'object_not_in_prerequisite_state';
  END IF;
  BEGIN
"""


def _enqueue_0029() -> str:
    text = _enqueue_0009()
    text = _replace_once(
        text, "  v_ids bigint[];\n", "  v_ids bigint[];\n  v_held boolean;\n", "enqueue DECLARE"
    )
    text = _replace_once(text, _DOCUMENT_CHECK, _HELD_CHECK, "enqueue document check")
    # The refusal goes after the document check's END IF, before the defer block.
    return _replace_once(text, "  BEGIN\n    v_ids :=", _HELD_REFUSAL + "    v_ids :=", "defer")


def _retry_0016() -> str:
    text = str(_migration("0016_followup_sweep.py").RETRY_FUNCTION)
    return _replace_once(
        text, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", "retry function header"
    )


def _retry_0029() -> str:
    return _replace_once(
        _retry_0016(),
        "  RETURNING position INTO v_position;\n",
        "     AND NOT (position = 'parsed' AND hold_at_parsed)\n"
        "  RETURNING position INTO v_position;\n",
        "retry update",
    )


def upgrade() -> None:
    op.execute(_enqueue_0029())
    op.execute(_retry_0029())
    # RLS is forced on documents, for its owner too; lifted for these two statements (both read
    # documents), as in 0028. First the jobs a retry queued through the gap of 432, so their
    # documents are settled too if they were waiting; then follow-up 431.
    op.execute("ALTER TABLE documents NO FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        UPDATE procrastinate_jobs j SET status = 'cancelled'::procrastinate_job_status
         WHERE j.status = 'todo'::procrastinate_job_status AND j.task_name = 'intake.extract'
           AND j.args ->> 'tenant_id' = '{PUBLIC_SAMPLES}'
           AND EXISTS (
             SELECT 1 FROM documents d
              WHERE d.id::text = j.args ->> 'document_id' AND d.tenant_id = '{PUBLIC_SAMPLES}'
                AND d.hold_at_parsed)
    """)
    op.execute(f"""
        UPDATE documents d SET stage_status = 'ok', failed_stage = NULL, updated_at = now()
         WHERE d.tenant_id = '{PUBLIC_SAMPLES}'::uuid AND d.hold_at_parsed
           AND d.position = 'parsed' AND d.stage_status = 'waiting'
           AND NOT EXISTS (
             SELECT 1 FROM procrastinate_jobs j
              WHERE j.task_name = 'intake.extract'
                AND j.status IN ('todo'::procrastinate_job_status,
                                 'doing'::procrastinate_job_status)
                AND j.args ->> 'document_id' = d.id::text
                AND j.args ->> 'generation' = d.generation::text)
    """)
    op.execute("ALTER TABLE documents FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.execute(_retry_0016())
    op.execute(_enqueue_0009())
