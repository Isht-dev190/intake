"""The input mode an extraction was asked for, beside the one it used (follow-ups 976, 1000).

- `extraction_runs.input_mode_requested`: the mode the extract stage was to use for this call
  (`INTAKE_EXTRACT_MODE`, else the provider's default). It differs from `input_mode` in one case
  only, which the CHECK holds: `hybrid` was asked for and the parse had stored no page image, so
  the model was sent the text alone (`intake_api.extract.ExtractStage._inputs`). Validate sends
  such a document to review whatever the rules say (`intake_api.validate.NO_PAGE_IMAGE_RULE`).
- NULL: not recorded. Rows from before this migration, and rows an extract worker not yet
  restarted writes after it. They are not filled in: nothing stored tells a text run that was
  configured from one that fell back. Validate reads a NULL as "may have fallen back" when the
  run is a model's text run and its parse stored no page image.

No grant changes: the table's grants cover the new column. A downgrade drops the column and with
it the fact; validated documents keep their stored verdicts, and after a new upgrade those rows
are NULL.

Revision ID: 0041
Revises: 0040
"""

from alembic import op

revision = "0041"
down_revision = "0040"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE extraction_runs
          ADD COLUMN input_mode_requested text,
          ADD CONSTRAINT extraction_runs_input_mode_requested_check CHECK (
            input_mode_requested = input_mode
            OR (input_mode_requested = 'hybrid' AND input_mode = 'text')
          )
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE extraction_runs
          DROP CONSTRAINT extraction_runs_input_mode_requested_check,
          DROP COLUMN input_mode_requested
    """)
