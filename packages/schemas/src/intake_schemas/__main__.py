"""Regenerate the committed schema files: `uv run python -m intake_schemas` (from `apps/api`).

The current receipt version's own file (`compat.receipt_schema_file`) is written once; when it
exists and differs, the receipt changed without a new `SCHEMA_VERSION` and nothing is written."""

from intake_schemas.compat import receipt_schema_file
from intake_schemas.events import EVENT_SCHEMA_FILE, render_event_schema
from intake_schemas.receipt import SCHEMA_FILE, SCHEMA_VERSION, render_receipt_schema

receipt = render_receipt_schema()
published = receipt_schema_file(SCHEMA_VERSION)
if published.exists() and published.read_text(encoding="utf-8") != receipt:
    raise SystemExit(f"{published.name} is published and differs: bump SCHEMA_VERSION first")
for file, text in (
    (SCHEMA_FILE, receipt),
    (published, receipt),
    (EVENT_SCHEMA_FILE, render_event_schema()),
):
    file.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {file}")
