"""Receipt schema (1.5, ADR 0014): committed file in sync, portable subset, CORD mapping."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable
from itertools import pairwise
from typing import Any

import pytest
from pydantic import ValidationError

from intake_schemas import SCHEMA_VERSION, AddOn, LineItem, Receipt, receipt_json_schema
from intake_schemas.compat import RECEIPT_VERSIONS, additive_problems, receipt_schema_file
from intake_schemas.events import CONTRACT_VERSION
from intake_schemas.receipt import (
    CORD_V2_ADD_ON_FIELDS,
    CORD_V2_FIELDS,
    MAX_ADD_ONS,
    SCHEMA_FILE,
    SUPPORTED_KEYWORDS,
    _portable,
    render_receipt_schema,
)

# A CORD-style receipt: Indonesian separators, kept as printed.
EXAMPLE: dict[str, Any] = {
    "line_items": [
        {
            "name": "JASMINE MT ( L )",
            "quantity": "1",
            "unit_price": None,
            "price": "24,000",
            "add_ons": [{"name": "LESS ICE", "quantity": None, "price": None}],
        },
        {
            "name": "COCONUT JELLY",
            "quantity": None,
            "unit_price": None,
            "price": "4,000",
            "add_ons": [],
        },
    ],
    "subtotal": "28,000",
    "tax": None,
    "service_charge": None,
    "discount": None,
    "total": "28,000",
    "cash": "100,000",
    "change": "72,000",
}


def test_committed_schema_matches_models() -> None:
    """CI drift check. To fix, run `uv run python -m intake_schemas` in apps/api and commit."""
    committed = SCHEMA_FILE.read_text(encoding="utf-8")
    assert committed == render_receipt_schema(), "receipt.schema.json is stale; regenerate it"
    assert json.loads(committed) == receipt_json_schema()


def test_schema_version_is_pinned() -> None:
    assert SCHEMA_VERSION == "receipt-v3"


# What validation does to a fixed set of probe values, hashed, per schema version (review of
# 2026-12-26, Medium): receipt-v2 kept receipt-v1's JSON schema and changed the validator, which
# nothing caught. Changing what validation accepts or returns (a bound, the invisible-character
# rule, the blank rule) changes this fingerprint: bump SCHEMA_VERSION, retire the old one in
# `intake_evals.harness.RETIRED_SCHEMA_VERSIONS`, and add the new pin here. Never edit a pin.
VALIDATOR_FINGERPRINTS = {
    "receipt-v2": "04272c154a57760763fa1ff6ffba6c01c2e6d024e4ecb76360993a4a2d9e28cc",
    "receipt-v3": "ef0db13749f304a2c6b5847ae562b16cd11aed39a4c731545392dcedbd11fc61",
}
PROBES: list[object] = [
    None,
    "",
    "   ",
    "28,000",
    " Rp 91.000,- ",
    "x" * 64,
    "x" * 65,
    "n" * 256,
    "n" * 257,
    "NASI\nGORENG",
    "A\tB\rC",
    "\x1b[31mRED",
    "12\u202e00",
    "zero\u200bwidth",
    "\ufeffBOM",
    "tag\U000e0041",
    "keep\u200czw\u200dnj",
    "line\u2028sep",
    "\u200b\u200b",
    "x" * 64 + "\u200b",
    "nul\x00",
    "lone\ud800",
    "=HYPERLINK(1)",
    5,
]


# Each published receipt schema, frozen (follow-up 965). Never edit a pin or its file: a receiver
# may hold a copy. A new version gets a new file (`python -m intake_schemas`) and a new pin.
PUBLISHED_RECEIPT_SCHEMAS = {
    "receipt-v2": "7fa5c741a0027af4b1d25463aaa4c5b444af4bc1fbae701186298f4e81d63a96",
    "receipt-v3": "a4b67688cb46784cba43ed931efb823a1740897499b6910893a720ed23a1d593",
}


def _published(version: str) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(receipt_schema_file(version).read_text(encoding="utf-8"))
    return loaded


def test_every_published_receipt_schema_is_frozen_and_the_last_is_the_current_one() -> None:
    listed = [version for versions in RECEIPT_VERSIONS.values() for version in versions]
    assert set(listed) == set(PUBLISHED_RECEIPT_SCHEMAS)
    for version, pin in PUBLISHED_RECEIPT_SCHEMAS.items():
        text = receipt_schema_file(version).read_text(encoding="utf-8")
        assert hashlib.sha256(text.encode("utf-8")).hexdigest() == pin, version
    current = RECEIPT_VERSIONS[CONTRACT_VERSION][-1]
    assert current == SCHEMA_VERSION, "publish the new version (intake_schemas.compat)"
    assert _published(current) == receipt_json_schema()


def test_a_receipt_version_under_one_event_version_only_adds_fields() -> None:
    """The contract's promise to receivers (docs/outputs.md, ADR 0026). When this fails, the
    receipt change needs a new `CONTRACT_VERSION`, not an edit here."""
    for versions in RECEIPT_VERSIONS.values():
        for older, newer in pairwise(versions):
            assert additive_problems(_published(older), _published(newer)) == [], (older, newer)


def _item(schema: dict[str, Any]) -> dict[str, Any]:
    found: dict[str, Any] = schema["properties"]["line_items"]["items"]
    return found


def _removed(s: dict[str, Any]) -> None:
    del s["properties"]["tax"]
    s["required"].remove("tax")


def _renamed(s: dict[str, Any]) -> None:
    _item(s)["properties"]["label"] = _item(s)["properties"].pop("name")


def _retyped(s: dict[str, Any]) -> None:
    s["properties"]["total"]["anyOf"][0] = {"type": "number"}


def _widened(s: dict[str, Any]) -> None:
    _item(s)["properties"]["price"]["anyOf"].append({"type": "number"})


def _optional(s: dict[str, Any]) -> None:
    s["required"].remove("total")


def _nested(s: dict[str, Any]) -> None:
    del _item(s)["properties"]["add_ons"]["items"]["properties"]["quantity"]


def _narrowed(s: dict[str, Any]) -> None:
    s["properties"]["total"]["maxLength"] = 5


@pytest.mark.parametrize(
    ("change", "problems"),
    [
        (_removed, ["receipt.tax: removed or renamed", "receipt.tax: no longer always sent"]),
        (_renamed, ["receipt.line_items[].name: removed or renamed"]),
        (_retyped, ["receipt.total: anyOf changed"]),
        (_widened, ["receipt.line_items[].price: anyOf changed"]),
        (_optional, ["receipt.total: no longer always sent"]),
        (_nested, ["receipt.line_items[].add_ons[].quantity: removed or renamed"]),
        (_narrowed, ["receipt.total: maxLength changed"]),
    ],
)
def test_a_receipt_change_that_breaks_a_receiver_is_found(
    change: Callable[[dict[str, Any]], None], problems: list[str]
) -> None:
    old, new = receipt_json_schema(), copy.deepcopy(receipt_json_schema())
    assert additive_problems(old, new) == []
    change(new)
    assert additive_problems(old, new) == problems


def _validator_fingerprint() -> str:
    outcomes = []
    # From receipt-v3 on, an add-on's name and price are probed too, and the add-on count bound.
    fields = ("total", "name", "add_on_name", "add_on_price")
    for probe in PROBES:
        for field in fields:
            if field == "name":
                data: dict[str, Any] = {"line_items": [{field: probe}]}
            elif field.startswith("add_on_"):
                add_on = {field.removeprefix("add_on_"): probe}
                data = {"line_items": [{"add_ons": [add_on]}]}
            else:
                data = {field: probe}
            try:
                receipt = Receipt.model_validate(data)
            except ValidationError as exc:
                outcomes.append([field, "refused", sorted(e["type"] for e in exc.errors())])
            else:
                outcomes.append([field, receipt.model_dump(mode="json")])
    for count in (MAX_ADD_ONS, MAX_ADD_ONS + 1):
        data = {"line_items": [{"add_ons": [{"name": "x"}] * count}]}
        try:
            Receipt.model_validate(data)
        except ValidationError as exc:
            outcomes.append(["add_ons", count, "refused", sorted(e["type"] for e in exc.errors())])
        else:
            outcomes.append(["add_ons", count, "kept"])
    material = json.dumps([render_receipt_schema(), outcomes], ensure_ascii=True)
    return hashlib.sha256(material.encode("ascii")).hexdigest()


def test_a_validator_change_needs_a_new_schema_version() -> None:
    """Negative: a change to validation, or to the JSON schema, under an unchanged
    SCHEMA_VERSION fails here."""
    assert SCHEMA_VERSION in VALIDATOR_FINGERPRINTS, "pin the new version's fingerprint"
    assert _validator_fingerprint() == VALIDATOR_FINGERPRINTS[SCHEMA_VERSION], (
        "validation changed: bump SCHEMA_VERSION (see the comment above)"
    )


def test_valid_example_round_trips() -> None:
    receipt = Receipt.model_validate(EXAMPLE)
    assert receipt.model_dump(mode="json") == EXAMPLE
    assert Receipt.model_validate_json(receipt.model_dump_json()) == receipt


def test_values_are_kept_as_printed() -> None:
    receipt = Receipt.model_validate({"total": " Rp 91.000,- "})
    assert receipt.total == " Rp 91.000,- "


def test_blank_string_means_absent() -> None:
    assert Receipt.model_validate({"tax": "  "}).tax is None


def test_missing_fields_default_to_null() -> None:
    receipt = Receipt.model_validate({})
    assert receipt.line_items == []
    assert receipt.total is None


@pytest.mark.parametrize(
    "payload",
    [
        {**EXAMPLE, "vendor": "ACME"},
        {**EXAMPLE, "line_items": [{"name": "X", "price": "1", "sku": "9"}]},
    ],
    ids=["receipt", "line_item"],
)
def test_extra_fields_are_rejected(payload: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        Receipt.model_validate(payload)


@pytest.mark.parametrize(
    "payload",
    [{"total": 28000}, {"total": 28.0}, {"line_items": [{"quantity": 2}]}, {"line_items": {}}],
    ids=["int", "float", "int_quantity", "object_items"],
)
def test_non_string_values_are_rejected(payload: dict[str, Any]) -> None:
    """A number means the model normalised the value; the grounding check needs the printed text."""
    with pytest.raises(ValidationError):
        Receipt.model_validate(payload)


def test_models_are_immutable() -> None:
    item = LineItem(name="TEA")
    with pytest.raises(ValidationError):
        item.name = "COFFEE"  # type: ignore[misc]


def _walk(node: Any, path: str = "$") -> list[str]:
    """Every keyword outside the portable subset, with its location."""
    if not isinstance(node, dict):
        return [f"{path}: not an object"]
    problems = [f"{path}.{key}" for key in node if key not in SUPPORTED_KEYWORDS]
    for name, sub in node.get("properties", {}).items():
        problems += _walk(sub, f"{path}.properties.{name}")
    if "items" in node:
        problems += _walk(node["items"], f"{path}.items")
    for i, sub in enumerate(node.get("anyOf", [])):
        problems += _walk(sub, f"{path}.anyOf[{i}]")
    return problems


def test_schema_uses_only_the_portable_subset() -> None:
    schema = receipt_json_schema()
    assert _walk(schema) == []
    text = json.dumps(schema)
    for banned in ("$ref", "$defs", '"title"', '"default"'):
        assert banned not in text


def test_every_property_is_required_and_closed() -> None:
    def check(node: dict[str, Any]) -> None:
        if node.get("type") == "object":
            assert node["required"] == list(node["properties"])
            assert node["additionalProperties"] is False
        for sub in node.get("properties", {}).values():
            check(sub)
        if "items" in node:
            check(node["items"])

    check(receipt_json_schema())


def test_walker_flags_unsupported_keywords() -> None:
    """Negative test for the allowlist walker itself."""
    bad = {"type": "object", "title": "R", "properties": {"x": {"$ref": "#/$defs/X"}}}
    assert _walk(bad) == ["$.title", "$.properties.x.$ref"]


def test_emitter_refuses_unknown_keywords() -> None:
    with pytest.raises(ValueError, match="'pattern' is outside the portable subset"):
        _portable({"type": "string", "pattern": "^[0-9]+$"}, {}, ())


def test_emitter_refuses_recursive_refs() -> None:
    defs = {"Node": {"type": "object", "properties": {"next": {"$ref": "#/$defs/Node"}}}}
    with pytest.raises(ValueError, match="recursive"):
        _portable({"$ref": "#/$defs/Node"}, defs, ())


def _resolve(schema: dict[str, Any], path: str) -> dict[str, Any]:
    node = schema
    for part in path.split("."):
        is_list = part.endswith("[]")
        node = node["properties"][part.removesuffix("[]")]
        if is_list:
            assert node["type"] == "array"
            node = node["items"]
    return node


@pytest.mark.parametrize(("label", "path"), sorted(CORD_V2_FIELDS.items()))
def test_cord_label_maps_to_a_string_field(label: str, path: str) -> None:
    node = _resolve(receipt_json_schema(), path)
    assert node["anyOf"] == [{"type": "string"}, {"type": "null"}], label


def test_cord_mapping_covers_the_labels_adr_0016_scores() -> None:
    assert set(CORD_V2_FIELDS) == {
        "menu.nm",
        "menu.cnt",
        "menu.unitprice",
        "menu.price",
        "sub_total.subtotal_price",
        "sub_total.tax_price",
        "sub_total.service_price",
        "sub_total.discount_price",
        "total.total_price",
        "total.cashprice",
        "total.changeprice",
    }
    # Each schema field is the target of exactly one label.
    assert len(set(CORD_V2_FIELDS.values())) == len(CORD_V2_FIELDS)


def test_unknown_schema_path_does_not_resolve() -> None:
    with pytest.raises(KeyError):
        _resolve(receipt_json_schema(), "line_items[].sku")


# --- receipt-v3: add-ons -------------------------------------------------------------------


def test_add_ons_follow_the_value_rules() -> None:
    item = LineItem.model_validate(
        {"name": "TEA", "add_ons": [{"name": " Less\u200bIce ", "price": "  ", "quantity": "1"}]}
    )
    assert item.add_ons == [AddOn(name=" LessIce ", quantity="1")]  # invisible out, blank null


def test_add_on_bounds_are_the_item_bounds() -> None:
    """Negative: an add-on value over its bound, or more add-ons than MAX_ADD_ONS, is refused."""
    LineItem.model_validate({"add_ons": [{"name": "n" * 256, "price": "x" * 64}]})
    with pytest.raises(ValidationError, match="longer than 256"):
        LineItem.model_validate({"add_ons": [{"name": "n" * 257}]})
    with pytest.raises(ValidationError, match="longer than 64"):
        LineItem.model_validate({"add_ons": [{"price": "x" * 65}]})
    with pytest.raises(ValidationError, match="NUL"):
        LineItem.model_validate({"add_ons": [{"quantity": "1\x00"}]})
    LineItem.model_validate({"add_ons": [{"name": "x"}] * MAX_ADD_ONS})
    with pytest.raises(ValidationError, match=f"more than {MAX_ADD_ONS} add-ons"):
        LineItem.model_validate({"add_ons": [{"name": "x"}] * (MAX_ADD_ONS + 1)})
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        LineItem.model_validate({"add_ons": [{"name": "x", "unit_price": "1"}]})


def test_a_receipt_v2_item_without_add_ons_still_validates() -> None:
    receipt = Receipt.model_validate({"line_items": [{"name": "X", "price": "1"}]})
    assert receipt.line_items[0].add_ons == []


def test_add_ons_are_in_the_model_schema_and_every_key_is_required() -> None:
    item = receipt_json_schema()["properties"]["line_items"]["items"]
    assert item["required"] == ["name", "quantity", "unit_price", "price", "add_ons"]
    add_on = item["properties"]["add_ons"]["items"]
    assert add_on["required"] == ["name", "quantity", "price"]
    assert add_on["additionalProperties"] is False
    assert "maxItems" not in json.dumps(item)  # the bound is validation only (portable subset)


def test_cord_add_on_mapping_targets_add_on_fields() -> None:
    assert set(CORD_V2_ADD_ON_FIELDS) == {"menu.sub.nm", "menu.sub.cnt", "menu.sub.price"}
    for path in CORD_V2_ADD_ON_FIELDS.values():
        assert path.removeprefix("line_items[].add_ons[].") in AddOn.model_fields
