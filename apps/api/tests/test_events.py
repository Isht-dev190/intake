"""The output contract (6.6; ADR 0026; `intake_schemas.events`): one event, version 1, carried
by every connector. Checked against the committed JSON Schema a third party would use."""

import copy
import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID

import jsonschema
import psycopg
import pytest
from pydantic import BaseModel
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from intake_api.connectors import CONNECTORS
from intake_api.deliver import WebhookSender, WebhookSettings, build_event, event_id, new_client
from intake_api.exports import ExportJob
from intake_api.queue import JobInfo, PermanentError, RetryPolicy
from intake_api.sheets import HEADER, row_cells
from intake_api.stages import Document
from intake_api.tenancy import tenant_session
from intake_schemas.compat import additive_problems, inlined, receipt_schema_file
from intake_schemas.events import (
    CONTRACT_VERSION,
    EVENT_SCHEMA_FILE,
    EVENT_SCHEMA_ID,
    RECEIPT_SCHEMA_REF,
    DocumentAcceptedEvent,
    event_json,
    render_event_schema,
)
from intake_schemas.receipt import SCHEMA_FILE, SCHEMA_VERSION, Receipt
from tests.conftest import ClientFor, SessionsFor
from tests.test_deliver import Receiver, receiver  # noqa: F401 (fixture)
from tests.test_drive_output import _output
from tests.test_exports import (
    ADD_ON_ITEM,
    ADD_ON_NAME,
    ADD_ON_RECEIPT,
    RECEIPT,
    Tenant,
    _document,
    _queued,
    seed_document,
    seed_endpoint,
)

pytestmark = pytest.mark.anyio

VERDICT = {
    "version": "rules-test",
    "decision": "accepted",
    "fields": {"total": "trusted", "tax": "absent"},
    "rules": [
        {"rule": "sum-matches", "status": "pass", "fields": ["total"], "detail": "free text"},
    ],
}


def _schema() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(EVENT_SCHEMA_FILE.read_text(encoding="utf-8"))
    return loaded


def _registry(receipt_file: Path = SCHEMA_FILE) -> Registry:
    """The receipt schema at the address the event schema refers to, as a receiver would
    resolve `receipt.schema.json` beside the event schema."""
    receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
    uri = EVENT_SCHEMA_ID.rsplit("/", 1)[0] + "/" + RECEIPT_SCHEMA_REF
    return Registry().with_resource(uri, Resource.from_contents(receipt, DRAFT202012))


def _validate(event: object, receipt_file: Path = SCHEMA_FILE) -> None:
    jsonschema.Draft202012Validator(
        _schema(),
        registry=_registry(receipt_file),
        format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER,
    ).validate(event)


@pytest.fixture
def tenant(new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection) -> Tenant:
    return Tenant(new_tenant(), admin_sql)


def _flagged(sql: psycopg.Connection, doc: UUID) -> None:
    sql.execute(
        "UPDATE validation_results SET verdict = %s WHERE document_id = %s",
        (json.dumps(VERDICT), doc),
    )


def test_the_committed_schema_is_current_and_open_to_added_keys() -> None:
    assert EVENT_SCHEMA_FILE.read_text(encoding="utf-8") == render_event_schema(), (
        "document-accepted.v1.schema.json is stale; regenerate it (python -m intake_schemas)"
    )
    jsonschema.Draft202012Validator.check_schema(_schema())
    text = EVENT_SCHEMA_FILE.read_text(encoding="utf-8")
    assert '"additionalProperties": false' not in text
    # The receipt is referred to, not copied: a new receipt version leaves this file alone.
    receipt_properties = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))["properties"]
    assert [name for name in receipt_properties if f'"{name}"' in text] == []
    assert _schema()["$defs"]["EventData"]["properties"]["receipt"]["$ref"] == RECEIPT_SCHEMA_REF


# Every published state of the version 1 event schema, oldest first, as a fixed copy in
# tests/data with its SHA-256 (follow-up 1020). Never edit or remove one: a receiver may hold it.
# When a field is added to the event, add a copy of the regenerated schema here.
PUBLISHED_EVENT_SCHEMAS = {
    "document-accepted.v1.published-1.schema.json": (
        "7b63b79731df50c46d6b90011c121dba2f2c0030a88c7569decc7ffa69d30971"
    ),
}


def _published_events() -> list[dict[str, Any]]:
    found = []
    for name, pin in PUBLISHED_EVENT_SCHEMAS.items():
        text = (Path(__file__).parent / "data" / name).read_text(encoding="utf-8")
        assert hashlib.sha256(text.encode("utf-8")).hexdigest() == pin, name
        found.append(inlined(json.loads(text)))
    return found


def test_the_event_schema_only_adds_fields_to_every_published_copy() -> None:
    """The contract's promise for the event itself (docs/outputs.md, ADR 0026). When the first
    check fails, the change needs a new `CONTRACT_VERSION`; when only the second does, a field
    was added: publish a copy above, so that removing it later is caught."""
    current = inlined(_schema())
    published = _published_events()
    for copy_ in published:
        assert additive_problems(copy_, current, "event") == []
    assert additive_problems(current, published[-1], "event") == [], "publish the new copy"


def _defs(s: dict[str, Any], name: str) -> dict[str, Any]:
    found: dict[str, Any] = s["$defs"][name]
    return found


def _drop(s: dict[str, Any], name: str, field: str) -> None:
    del _defs(s, name)["properties"][field]
    _defs(s, name)["required"].remove(field)


@pytest.mark.parametrize(
    ("change", "problems"),
    [
        (
            lambda s: _drop(s, "EventData", "sha256"),
            ["event.data.sha256: removed or renamed", "event.data.sha256: no longer always sent"],
        ),
        # Inside a definition used in an `anyOf` (`review` is an object or null).
        (
            lambda s: _drop(s, "Review", "corrected"),
            [
                "event.data.provenance.review.corrected: removed or renamed",
                "event.data.provenance.review.corrected: no longer always sent",
            ],
        ),
        # Inside a definition used as a list's items.
        (
            lambda s: _defs(s, "RuleOutcome")["properties"].update(status={"type": "boolean"}),
            [
                "event.data.validation.rules[].status: enum changed",
                "event.data.validation.rules[].status: type changed",
            ],
        ),
        (
            lambda s: _defs(s, "EventData")["properties"]["source"]["enum"].append("fax"),
            ["event.data.source: enum changed"],
        ),
        # A map's values, which `additionalProperties` holds.
        (
            lambda s: _defs(s, "Validation")["properties"]["fields"].update(
                additionalProperties={"type": "string"}
            ),
            ["event.data.validation.fields{}: enum changed"],
        ),
        # A key the map's type covered until now.
        (
            lambda s: _defs(s, "Validation")["properties"]["fields"].update(
                properties={"added": {"type": "integer"}}
            ),
            [
                "event.data.validation.fields.added: added to a typed map",
                "event.data.validation.fields: properties changed",
            ],
        ),
        (lambda s: s["properties"]["version"].update(const=2), ["event.version: const changed"]),
        # Equal in Python, not in JSON.
        (lambda s: s["properties"]["version"].update(const=True), ["event.version: const changed"]),
        (
            lambda s: _defs(s, "EventData")["properties"]["receipt"].update(
                {"$ref": "receipt.v3.schema.json"}
            ),
            ["event.data.receipt: $ref changed"],
        ),
        (
            lambda s: _defs(s, "Provenance")["properties"]["review"]["anyOf"].pop(),
            ["event.data.provenance.review: anyOf changed"],
        ),
    ],
)
def test_an_event_change_that_breaks_a_receiver_is_found(
    change: Callable[[dict[str, Any]], None], problems: list[str]
) -> None:
    """Negative: each case changes one thing a receiver of version 1 relies on."""
    broken = copy.deepcopy(_schema())
    change(broken)
    [published, *_] = _published_events()
    assert additive_problems(published, inlined(broken), "event") == problems


def test_added_event_fields_and_renamed_definitions_pass_the_rule() -> None:
    grown = copy.deepcopy(_schema())
    # Always sent, at the top, in a list's items and under an `anyOf`; and an optional one.
    for target in (grown, _defs(grown, "RuleOutcome"), _defs(grown, "Review")):
        target["properties"]["added"] = {"type": "string"}
        target["required"].append("added")
    _defs(grown, "EventData")["properties"]["optional"] = {"$ref": "#/$defs/Review"}
    # A renamed Python class: another definition name and title, the same shape.
    grown["$defs"]["Origin"] = {**grown["$defs"].pop("Provenance"), "title": "Origin"}
    _defs(grown, "EventData")["properties"]["provenance"]["$ref"] = "#/$defs/Origin"
    [published, *_] = _published_events()
    assert additive_problems(published, inlined(grown), "event") == []
    # And the other way round, each addition is seen: the check that asks for a new copy.
    assert len(additive_problems(inlined(grown), published, "event")) == 7


def test_a_definition_that_refers_to_itself_is_refused() -> None:
    looped = {"$defs": {"A": {"items": {"$ref": "#/$defs/A"}}}, "$ref": "#/$defs/A"}
    with pytest.raises(ValueError, match="refers to itself: A"):
        inlined(looped)


def test_a_constraint_beside_a_reference_is_refused() -> None:
    """Both would apply; merging them would hide a change of the definition's own."""
    schema = {"$defs": {"A": {"maxLength": 5}}, "$ref": "#/$defs/A", "maxLength": 9}
    with pytest.raises(ValueError, match="beside the reference to A"):
        inlined(schema)


def test_an_event_holds_against_the_receipt_schema_its_version_names() -> None:
    """The event schema points at `receipt.schema.json`, the current version (ADR 0026). A body
    stored under an earlier one (a webhook retried after an upgrade, a file in Drive) holds only
    against that version's own file, which is what docs/outputs.md tells a receiver to load."""
    event = _valid_event()
    _validate(event, receipt_schema_file(event["data"]["receipt_schema_version"]))
    item = {k: v for k, v in ADD_ON_ITEM.items() if k != "add_ons"}
    stored = copy.deepcopy(event)
    stored["data"]["receipt_schema_version"] = "receipt-v2"
    stored["data"]["receipt"]["line_items"] = [item]
    _validate(stored, receipt_schema_file(stored["data"]["receipt_schema_version"]))
    with pytest.raises(jsonschema.ValidationError, match="'add_ons' is a required property"):
        _validate(stored)


async def test_a_webhook_carries_the_contract_event(
    client_for: ClientFor,
    tenant: Tenant,
    receiver: Receiver,  # noqa: F811
    sessions_for: SessionsFor,
) -> None:
    doc = seed_document(tenant.sql, tenant.id, receipt=ADD_ON_RECEIPT)
    _flagged(tenant.sql, doc)
    hook, _ = seed_endpoint(tenant.sql, tenant.id, receiver.url("/contract"))
    export_id = await _queued(client_for, tenant, doc, hook)
    port = frozenset({receiver.port})
    sender = WebhookSender(
        new_client(WebhookSettings(allow_loopback=True, loopback_ports=port)),
        allow_loopback=True,
        loopback_ports=port,
    )
    job = ExportJob(sessions_for("deliver"), sender, RetryPolicy())
    assert await job.run(JobInfo(None, 1), tenant.id, export_id) == "delivered"
    [hit] = receiver.hits("/contract")
    body = json.loads(hit.body)
    _validate(body)
    event = DocumentAcceptedEvent.model_validate(body)
    assert event.id == hit.headers["webhook-id"] == event_id(doc, 1)
    assert (event.type, event.version) == ("document.accepted", CONTRACT_VERSION)
    assert (event.data.source, event.data.receipt_schema_version) == ("upload", SCHEMA_VERSION)
    assert event.data.validation.fields == {"total": "trusted", "tax": "absent"}
    assert [r.model_dump() for r in event.data.validation.rules] == [
        {"rule": "sum-matches", "status": "pass", "fields": ["total"]}
    ]
    # The item's add-on arrives under it as printed, and its text nowhere else in the body.
    assert body["data"]["receipt"]["line_items"] == [ADD_ON_ITEM]
    del body["data"]["receipt"]
    assert "INSTRUCTIONS" not in json.dumps(body)
    assert "free text" not in hit.body.decode()  # a rule's detail never leaves
    assert "r.png" not in hit.body.decode()  # nor the filename


async def test_every_connector_takes_the_same_event(
    tenant: Tenant, admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    """One event built once, handed to each registered plug: what each outbox stores is that
    event (the webhook body and the Drive file as is, the Sheets row from it)."""
    doc = seed_document(admin_sql, tenant.id, receipt=ADD_ON_RECEIPT)
    hook, _ = seed_endpoint(admin_sql, tenant.id, "https://hooks.example.com/in")
    output = _output(admin_sql, tenant.id)  # also the Sheets target it writes with
    target = admin_sql.execute(
        "SELECT target_id FROM drive_outputs WHERE id = %s", (output,)
    ).fetchone()
    assert target is not None
    document: Document = _document(admin_sql, tenant.id, doc)
    async with tenant_session(sessions_for("deliver"), tenant.id) as session, session.begin():
        event = await build_event(session, document)
        handed = {
            kind: await CONNECTORS[kind].send(session, destination, document, event)
            for kind, destination in (("webhook", hook), ("sheets", target[0]), ("drive", output))
        }
    assert {k: (h.column, h.send_now) for k, h in handed.items()} == {
        "webhook": ("delivery_id", True),
        "sheets": ("sheet_export_id", False),
        "drive": ("drive_file_id", False),
    }
    text = event_json(event)
    _validate(json.loads(text))
    stored = admin_sql.execute(
        "SELECT (SELECT body FROM deliveries WHERE id = %s),"
        " (SELECT cells FROM sheet_exports WHERE id = %s),"
        " (SELECT body FROM drive_files WHERE id = %s)",
        (handed["webhook"].row_id, handed["sheets"].row_id, handed["drive"].row_id),
    ).fetchone()
    assert stored is not None
    assert stored[0] == text
    assert stored[1] == row_cells(json.loads(text))
    assert stored[2] == text
    assert json.loads(text)["data"]["receipt"]["line_items"] == [ADD_ON_ITEM]
    assert json.dumps(ADD_ON_NAME) in stored[1][HEADER.index("Items (JSON)")]


async def test_a_receipt_extracted_before_add_ons_is_sent_with_empty_lists(
    tenant: Tenant, admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    """A receipt-v2 extraction delivered now: the event names the schema its receipt has now
    (`receipt_schema_version`) and, in the provenance, the one it was extracted under."""
    item = {k: v for k, v in ADD_ON_ITEM.items() if k != "add_ons"}
    doc = seed_document(
        admin_sql,
        tenant.id,
        receipt={**RECEIPT, "line_items": [item]},
        schema_version="receipt-v2",
    )
    async with tenant_session(sessions_for("deliver"), tenant.id) as session:
        event = json.loads(
            event_json(await build_event(session, _document(admin_sql, tenant.id, doc)))
        )
    _validate(event)
    data = event["data"]
    assert data["receipt"]["line_items"] == [{**item, "add_ons": []}]
    assert data["receipt_schema_version"] == SCHEMA_VERSION
    assert data["provenance"]["schema_version"] == "receipt-v2"
    # The sheet's column names the schema its own cells follow (follow-up 983).
    cells = row_cells(event)
    assert cells[HEADER.index("Schema version")] == SCHEMA_VERSION
    assert '"add_ons":[]' in cells[HEADER.index("Items (JSON)")]


def test_each_connector_names_its_kind_config_and_where_its_credential_lives() -> None:
    assert list(CONNECTORS) == ["webhook", "sheets", "drive"]
    for kind, connector in CONNECTORS.items():
        assert connector.kind == kind
        assert issubclass(connector.config, BaseModel)
        assert "deliver" in connector.credential


def _valid_event() -> dict[str, Any]:
    event = {
        "id": "evt_" + "0" * 32,
        "type": "document.accepted",
        "version": CONTRACT_VERSION,
        "timestamp": "2026-12-31T00:00:00Z",
        "data": {
            "document_id": str(UUID(int=1)),
            "generation": 1,
            "source": "upload",
            "sha256": "0" * 64,
            "content_type": "image/png",
            "receipt_schema_version": SCHEMA_VERSION,
            "receipt": Receipt.model_validate({}).model_dump(mode="json"),
            "validation": {k: v for k, v in VERDICT.items() if k not in ("version", "rules")}
            | {"rules_version": "rules-test", "rules": []},
            "provenance": {
                "source": "extraction",
                "review": None,
                "extraction_run_id": str(UUID(int=2)),
                "provider": "fake",
                "model_served": None,
                "input_mode": "text",
                "schema_version": SCHEMA_VERSION,
                "pipeline_version": "test",
                "validation_result_id": str(UUID(int=3)),
                "rules_version": "rules-test",
                "rules_decision": "accepted",
            },
        },
    }
    DocumentAcceptedEvent.model_validate(event)
    return event


def test_one_change_to_a_valid_event_fails_the_schema() -> None:
    """Negative, from an event both the model and the schema accept: each case changes one
    thing the contract promises (review of 6.6, M2)."""
    good = _valid_event()
    _validate(good)
    _validate({**good, "added_later": True})  # open to added keys within the version

    def data(**changed: Any) -> dict[str, Any]:
        return {**good, "data": {**good["data"], **changed}}

    broken = {
        "no id": {k: v for k, v in good.items() if k != "id"},
        "version 2": {**good, "version": 2},
        "another type": {**good, "type": "document.rejected"},
        "bad id": {**good, "id": "evt_x"},
        "no receipt": {**good, "data": {k: v for k, v in good["data"].items() if k != "receipt"}},
        "receipt refuses a key": data(receipt={**good["data"]["receipt"], "not_a_field": "1"}),
        "unknown source": data(source="fax"),
        "generation 0": data(generation=0),
    }
    for name, event in broken.items():
        with pytest.raises(jsonschema.ValidationError):
            _validate(event)
            pytest.fail(name)


async def test_a_stored_verdict_outside_the_contract_is_refused_without_its_values(
    tenant: Tenant, admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    doc = seed_document(admin_sql, tenant.id)
    odd = {**VERDICT, "rules": [{"rule": "x", "status": "maybe-SECRETVALUE", "fields": []}]}
    admin_sql.execute(
        "UPDATE validation_results SET verdict = %s WHERE document_id = %s",
        (json.dumps(odd), doc),
    )
    document = _document(admin_sql, tenant.id, doc)
    async with tenant_session(sessions_for("deliver"), tenant.id) as session:
        with pytest.raises(PermanentError) as caught:
            await build_event(session, document)
    assert "output contract" in str(caught.value)
    assert "SECRETVALUE" not in str(caught.value)
    assert caught.value.__context__ is None and caught.value.__cause__ is None
