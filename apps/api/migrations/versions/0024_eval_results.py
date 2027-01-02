"""Published eval results for the /runs accuracy panel (S4.6, follow-up 97).

- `eval_results`: one row per published eval run record (`docs/runs/eval-*.json`), keyed by its
  run ID, with the sha256 of the record file's bytes. Every value is copied from the record by
  `python -m intake_evals publish` (`intake_evals.publish`), after the harness re-scores the
  record and finds its stored results unchanged; nothing is computed here or by the API. The
  rates are the record's own JSON (`{mean: {num, den, value}, spread: {...}, best, worst}`) and
  each repeat's exact fraction, as `results.per_repeat` holds them.
- Not tenant-owned, on purpose, as `provider_pauses` (migration 0014): an eval result is one fact
  about the project's pipeline, the same for every tenant, measured on a public dataset (CORD v2)
  whose record is already public in the repository. A row holds no document, receipt or truth
  value, only identifiers (run ID, model, hashes, versions), counts and rates. So no `tenant_id`
  and no RLS; it is named in ADR 0017's amendment of 2026-12-27 (global tables) and listed with
  the other non-tenant tables in tests/test_rls_matrix.py. It is
  not in the public-samples tenant because the API may never read that tenant (migration 0009),
  and a read path into it is the ADR 0017 amendment still open (follow-up 123).
- Append-only: `importer` (the role that loads public datasets) may INSERT and SELECT; `api`
  may only SELECT. No role may UPDATE or DELETE, so a published row never changes: a corrected
  run is a new run with a new ID. `historical` marks a record of a retired metric, normalisation
  or schema version, published without a re-score (the publish CLI's `--historical`).

Revision ID: 0024
Revises: 0023
"""

from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None

RUN_ID = "^eval-[0-9]{8}-[0-9]{6}-[0-9]{3}-[0-9a-f]{4}$"  # intake_evals.harness.new_run_id
SHA256 = "^[0-9a-f]{64}$"
# intake_evals.harness.PURPOSE_FOR_SPLIT: the only purposes a non-fixture record carries.
PURPOSES = {"dev": "selection only (dev)", "test": "published (test)"}
# A short printable identifier: model names, versions, hashes, parser versions.
IDENT = "^[A-Za-z0-9][A-Za-z0-9._:@/+-]{0,199}$"

GRANTS = [
    "GRANT SELECT ON eval_results TO api",
    "GRANT SELECT, INSERT ON eval_results TO importer",
]


def _ident(column: str, *, nullable: bool) -> str:
    check = f"{column} ~ '{IDENT}'"
    return f"{column} text {'' if nullable else 'NOT NULL '}CHECK ({check})"


def _rate(column: str) -> str:
    # The record's `mean_and_spread` object, or null when a repeat scored nothing.
    return (
        f"{column} jsonb CHECK ({column} IS NULL OR (jsonb_typeof({column}) = 'object'"
        f" AND {column} ?& ARRAY['mean', 'spread', 'best', 'worst']))"
    )


def upgrade() -> None:
    split_purpose = " OR ".join(
        f"(split = '{split}' AND purpose = '{purpose}')" for split, purpose in PURPOSES.items()
    )
    op.execute(f"""
        CREATE TABLE eval_results (
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          run_id text NOT NULL UNIQUE CHECK (run_id ~ '{RUN_ID}'),
          record_sha256 text NOT NULL CHECK (record_sha256 ~ '{SHA256}'),
          run_date timestamptz NOT NULL,
          purpose text NOT NULL,
          split text NOT NULL,
          config_name text NOT NULL CHECK (length(config_name) BETWEEN 1 AND 200),
          {_ident("provider", nullable=False)},
          {_ident("model_requested", nullable=True)},
          {_ident("model_digest_requested", nullable=True)},
          models_served text[] NOT NULL CHECK (cardinality(models_served) <= 20),
          {_ident("input_mode", nullable=False)},
          thinking boolean NOT NULL,
          prompt_sha256 text CHECK (prompt_sha256 ~ '{SHA256}'),
          {_ident("parser_version", nullable=True)},
          {_ident("pipeline_sha", nullable=False)},
          working_tree_dirty boolean NOT NULL,
          {_ident("metric_version", nullable=False)},
          {_ident("normalisation_version", nullable=False)},
          {_ident("schema_version", nullable=False)},
          schema_sha256 text NOT NULL CHECK (schema_sha256 ~ '{SHA256}'),
          {_ident("dataset", nullable=False)},
          {_ident("dataset_revision", nullable=True)},
          {_ident("overlay_version", nullable=True)},
          labels_audited boolean NOT NULL,
          sample_count integer NOT NULL CHECK (sample_count > 0),
          repeats integer NOT NULL CHECK (repeats >= 3),
          {_rate("field_accuracy")},
          {_rate("fully_correct")},
          -- Each repeat's field accuracy as the record has it: [{{repeat, num, den, value}}].
          field_accuracy_per_repeat jsonb NOT NULL
            CHECK (jsonb_typeof(field_accuracy_per_repeat) = 'array'),
          failed_calls integer NOT NULL CHECK (failed_calls >= 0),
          historical boolean NOT NULL,
          published_at timestamptz NOT NULL DEFAULT now(),
          CONSTRAINT eval_results_purpose_check CHECK ({split_purpose})
        )
    """)
    # The /runs/evals keyset order: newest run first.
    op.execute("CREATE INDEX eval_results_by_date ON eval_results (run_date DESC, id DESC)")
    for grant in GRANTS:
        op.execute(grant)


def downgrade() -> None:
    op.execute("DROP TABLE eval_results")
