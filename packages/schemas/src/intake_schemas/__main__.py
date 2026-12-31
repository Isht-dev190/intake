"""Regenerate the committed schema files: `uv run python -m intake_schemas` (from `apps/api`)."""

from intake_schemas.events import EVENT_SCHEMA_FILE, render_event_schema
from intake_schemas.receipt import SCHEMA_FILE, render_receipt_schema

SCHEMA_FILE.write_text(render_receipt_schema(), encoding="utf-8", newline="\n")
print(f"wrote {SCHEMA_FILE}")
EVENT_SCHEMA_FILE.write_text(render_event_schema(), encoding="utf-8", newline="\n")
print(f"wrote {EVENT_SCHEMA_FILE}")
