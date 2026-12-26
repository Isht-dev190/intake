"""Regenerate the committed schema files: `uv run python -m intake_schemas` (from `apps/api`)."""

from intake_schemas.receipt import SCHEMA_FILE, render_receipt_schema

SCHEMA_FILE.write_text(render_receipt_schema(), encoding="utf-8", newline="\n")
print(f"wrote {SCHEMA_FILE}")
