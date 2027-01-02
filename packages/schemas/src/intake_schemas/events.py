"""The output contract: the event Intake sends for a delivered document (ADR 0026).

Every output connector carries this one event: a signed webhook sends it as its body, the Sheets
connector turns it into a row, the Drive connector writes it as a JSON file, and the MCP server
reads the same data back on request. `document-accepted.v1.schema.json` next to this file is
the JSON Schema of version 1 for third parties (`docs/outputs.md`); regenerate it with
`uv run python -m intake_schemas` (from `apps/api`), and tests/test_events.py checks it is
current.

Versioning: `version` is the contract version. Within a version, fields may be added (so a
consumer must ignore keys it doesn't know) but never removed, renamed or retyped; any such
change is a new version and a new schema file. The receipt inside follows its own version,
`data.receipt_schema_version` (`intake_schemas.receipt.SCHEMA_VERSION`).

`id` is the delivery id: the same for every attempt, endpoint and connector that carries the
event of one document generation, so a consumer deduplicates on it. Every string under
`data.receipt` was read from a document and is untrusted text, reviewed or not.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from intake_schemas.receipt import Receipt

EVENT_TYPE: Final = "document.accepted"
CONTRACT_VERSION: Final = 1
EVENT_SCHEMA_FILE: Final = Path(__file__).with_name("document-accepted.v1.schema.json")
EVENT_SCHEMA_ID: Final = "https://intake.invalid/schemas/document-accepted.v1.schema.json"

DocumentSource = Literal["upload", "api", "email", "drive", "dataset"]
FieldState = Literal["trusted", "untrusted", "absent"]
RuleStatus = Literal["pass", "fail", "not_applicable"]
Decision = Literal["accepted", "needs_review"]
_Name = Annotated[str, Field(min_length=1, max_length=128)]


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RuleOutcome(_Closed):
    """One validation rule's result (`intake_api.rules`); the fields it checked."""

    rule: _Name
    status: RuleStatus
    fields: list[_Name] = Field(default_factory=list)


class Validation(_Closed):
    """The validation flags: what the deterministic rules made of the extracted values."""

    rules_version: _Name
    decision: Decision = Field(
        description="The rules' decision. `needs_review` here means a reviewer then approved it."
    )
    fields: dict[_Name, FieldState] = Field(
        default_factory=dict,
        description="Per receipt field: `trusted` (found in the document and consistent),"
        " `untrusted` (a rule flagged it) or `absent`.",
    )
    rules: list[RuleOutcome] = Field(default_factory=list)


class Review(_Closed):
    task_id: UUID
    corrected: bool = Field(description="Whether the reviewer changed any value.")


class Provenance(_Closed):
    source: Literal["extraction", "review"] = Field(
        description="`review`: the values as a reviewer approved them; `extraction`: as the"
        " model extracted them and the rules accepted them."
    )
    review: Review | None
    extraction_run_id: UUID
    provider: _Name
    model_served: str | None
    input_mode: _Name
    schema_version: _Name
    pipeline_version: _Name
    validation_result_id: UUID
    rules_version: _Name
    rules_decision: Decision


class EventData(_Closed):
    document_id: UUID
    generation: int = Field(ge=1, description="A reprocess makes a new generation.")
    source: DocumentSource = Field(description="How the document came in.")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$", description="Of the document's bytes.")
    content_type: _Name
    receipt_schema_version: _Name = Field(
        description="`intake_schemas.receipt.SCHEMA_VERSION` when the event was built: which"
        " receipt schema `receipt` follows."
    )
    receipt: Receipt
    validation: Validation
    provenance: Provenance


class DocumentAcceptedEvent(_Closed):
    """A delivered document's accepted receipt, its validation flags and its provenance. Never
    the document's bytes, its filename or its parsed text."""

    id: str = Field(
        pattern=r"^evt_[0-9a-f]{32}$",
        description="The delivery id: stable per document generation; deduplicate on it.",
    )
    type: Literal["document.accepted"]
    version: Literal[1]
    timestamp: datetime = Field(description="When this copy of the event was built (UTC).")
    data: EventData


def event_json(event: DocumentAcceptedEvent) -> str:
    """The event as every connector carries it: compact, keys sorted, UTF-8 text as is."""
    return json.dumps(
        event.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )


def _open(node: Any) -> Any:
    """The schema without `additionalProperties: false`: Intake never emits a key the model
    doesn't define, but a consumer validating against this file must accept keys added later
    within the version."""
    if isinstance(node, dict):
        return {
            k: _open(v) for k, v in node.items() if not (k == "additionalProperties" and v is False)
        }
    if isinstance(node, list):
        return [_open(v) for v in node]
    return node


RECEIPT_SCHEMA_REF: Final = "receipt.schema.json"  # beside this file, `$id`-relative


def _receipt_by_reference(schema: dict[str, Any]) -> dict[str, Any]:
    """The receipt is not copied into the event's schema: `data.receipt` refers to the receipt
    schema `intake_schemas.receipt` publishes (its version in `data.receipt_schema_version`), so
    a new receipt version changes that file, not this one."""
    receipt_defs = {"Receipt", *Receipt.model_json_schema(mode="serialization").get("$defs", {})}
    defs = {k: v for k, v in schema.get("$defs", {}).items() if k not in receipt_defs}
    data = defs["EventData"]
    data["properties"]["receipt"] = {
        "$ref": RECEIPT_SCHEMA_REF,
        "description": "The receipt, under the receipt schema of `receipt_schema_version`"
        " (receipt.schema.json beside this file).",
    }
    text = json.dumps(defs)
    left = [name for name in receipt_defs if f'"#/$defs/{name}"' in text]
    if left:  # an event model used a receipt type directly: it would need its own copy
        raise ValueError(f"the event schema still refers to receipt types: {left}")
    return {**schema, "$defs": defs}


def event_json_schema() -> dict[str, Any]:
    schema = _open(
        _receipt_by_reference(DocumentAcceptedEvent.model_json_schema(mode="serialization"))
    )
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": EVENT_SCHEMA_ID,
        **schema,
    }


def render_event_schema() -> str:
    return json.dumps(event_json_schema(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
