"""The `api` role never reaches `public-samples` (review 5.3 finding, follow-up 65).

ADR 0017 sets the tenant per transaction with a setting any role can change. For `api` that
meant it could set the public-samples tenant and read, change or enqueue work on dataset
documents (enqueueing extract is a model call per document). The API never does; now the
database refuses it too: a restrictive policy for `api` on every tenant table, and the
`intake_enqueue_stage` definer (which runs as its owner, so a policy for `api` doesn't reach
inside it) refuses when the login role is, or is a member of, `api` and the tenant is public-samples
(SESSION_USER: inside the definer CURRENT_USER is its owner). Restrictive
policies are ANDed with the tenant policy, so nothing else changes. A table added later gets the
same policy in its own migration; `tests/test_rls_matrix.py` fails if one is missing.

Revision ID: 0009
Revises: 0008
"""

import importlib.util
from pathlib import Path

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

PUBLIC_SAMPLES = "00000000-0000-4000-8000-000000000001"  # intake_api.tenancy
POLICY = "api_not_public_samples"

TABLES = [
    "documents",
    "artefacts",
    "stage_runs",
    "extraction_runs",
    "validation_results",
    "review_tasks",
    "review_edits",
    "webhook_endpoints",
    "webhook_secrets",
    "deliveries",
    "api_keys",
]


_GUARD_ANCHOR = "  PERFORM 1 FROM public.documents\n"
_GUARD = f"""  IF pg_catalog.pg_has_role(SESSION_USER, 'api', 'MEMBER')
     AND v_tenant = '{PUBLIC_SAMPLES}'::uuid THEN
    RAISE EXCEPTION 'api does not act for public-samples' USING ERRCODE = 'insufficient_privilege';
  END IF;
"""


def _migration_0005_function() -> str:
    path = Path(__file__).with_name("0005_deferred_enqueue.py")
    spec = importlib.util.spec_from_file_location("intake_migration_0005", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("migration 0005 not found")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    text = str(module.ENQUEUE_FUNCTION)
    if text.count("CREATE FUNCTION") != 1 or text.count(_GUARD_ANCHOR) != 1:
        raise RuntimeError("migration 0005's function changed shape")
    # CREATE OR REPLACE keeps the function's owner and its EXECUTE grants.
    return text.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")


def upgrade() -> None:
    op.execute(_migration_0005_function().replace(_GUARD_ANCHOR, _GUARD + _GUARD_ANCHOR))
    for table in TABLES:
        op.execute(f"""
            CREATE POLICY {POLICY} ON {table} AS RESTRICTIVE FOR ALL TO api
              USING (tenant_id <> '{PUBLIC_SAMPLES}'::uuid)
              WITH CHECK (tenant_id <> '{PUBLIC_SAMPLES}'::uuid)
        """)


def downgrade() -> None:
    op.execute(_migration_0005_function())
    for table in TABLES:
        op.execute(f"DROP POLICY {POLICY} ON {table}")
