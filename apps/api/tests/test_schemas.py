"""Receipt schema (1.5, ADR 0014): committed file in sync, portable subset, CORD mapping."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from intake_schemas import SCHEMA_VERSION, LineItem, Receipt, receipt_json_schema
from intake_schemas.receipt import (
    CORD_V2_FIELDS,
    SCHEMA_FILE,
    SUPPORTED_KEYWORDS,
    _portable,
    render_receipt_schema,
)

# A CORD-style receipt: Indonesian separators, kept as printed.
EXAMPLE: dict[str, Any] = {
    "line_items": [
        {"name": "JASMINE MT ( L )", "quantity": "1", "unit_price": None, "price": "24,000"},
        {"name": "COCONUT JELLY", "quantity": None, "unit_price": None, "price": "4,000"},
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
    assert SCHEMA_VERSION == "receipt-v1"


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
