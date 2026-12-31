"""Receipt extraction schema, the one MVP document type (D35, ADR 0014).

Every scalar is the text exactly as printed on the receipt, or null when the receipt does
not show it. Normalisation (parsing "24,000" into a number) happens later: the grounding
check (D36) looks for the raw value in the parsed text, so the model must not reformat or
compute anything.

`receipt_json_schema()` is what we send to models. It keeps to the JSON Schema subset that
both Ollama's `format` and Gemini's `responseJsonSchema` accept
(`docs/research/2026-12-24-structured-output-schema-subset.md`): no `$ref`/`$defs`, no
`title` or `default`, nullability as `anyOf` with `{"type": "null"}`, every property
required. The committed `receipt.schema.json` next to this file is checked against it in
CI; regenerate it with `uv run python -m intake_schemas` (from `apps/api`).
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, Final

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field

# receipt-v3 (2026-12-31): each line item gains `add_ons`, the add-on or option lines printed under
# it (CORD's `menu.sub`: "Ice 1.000", "PEARL (R) 4,000", "Less Ice"), each a name, quantity and
# price as printed, at most MAX_ADD_ONS per item (the maintainer's decision of 2026-12-31). The
# JSON schema changes, so its sha256 does too; a receipt-v2 receipt (no `add_ons`) still
# validates, with every item's list empty.
# receipt-v2 (2026-12-26): the same JSON schema as receipt-v1, but validation strips invisible
# characters and bounds every value (`plain_text`, MAX_NAME_CHARS, MAX_VALUE_CHARS; follow-up
# 89), so one model reply can validate differently. Any change to what validation accepts or
# returns is a new version: tests/test_schemas.py pins a fingerprint of it per version.
SCHEMA_VERSION: Final = "receipt-v3"

SCHEMA_FILE: Final = Path(__file__).with_name("receipt.schema.json")

# The only keywords the emitted schema may contain: the subset both providers document.
SUPPORTED_KEYWORDS: Final = frozenset(
    {"type", "properties", "required", "items", "anyOf", "description", "additionalProperties"}
)
# Keywords Pydantic emits that carry nothing a model needs; dropped during emission.
_DROPPED_KEYWORDS: Final = frozenset({"title", "default"})

# CORD v2 `gt_parse` label -> path in this schema, for the eval scorer (3.1, ADR 0016).
# `[]` means "each item". Label names checked against the CORD v2 test split on the
# Hugging Face hub (naver-clova-ix/cord-v2, 2026-12-24).
# `menu.sub` (nested add-on lines, one object or a list) maps to `line_items[].add_ons[]`
# (`CORD_V2_ADD_ON_FIELDS`, receipt-v3); `menu` is a single object, not a list, when a receipt
# has one item (the loader handles both). Not mapped:
# - no field here for `menu.num`, `menu.discountprice`, `menu.itemsubtotal`, `menu.etc`,
#   `sub_total.etc`, `total.creditcardprice`, `total.emoneyprice`, `total.menuqty_cnt`,
#   `total.menutype_cnt`, `total.total_etc`, `menu.sub.unitprice`, `menu.sub.etc`.
CORD_V2_FIELDS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "menu.nm": "line_items[].name",
        "menu.cnt": "line_items[].quantity",
        "menu.unitprice": "line_items[].unit_price",
        "menu.price": "line_items[].price",
        "sub_total.subtotal_price": "subtotal",
        "sub_total.tax_price": "tax",
        "sub_total.service_price": "service_charge",
        "sub_total.discount_price": "discount",
        "total.total_price": "total",
        "total.cashprice": "cash",
        "total.changeprice": "change",
    }
)
# CORD v2 `menu.sub` label -> field of one add-on (`line_items[].add_ons[]`), receipt-v3. The
# names nm, cnt and price are the ones CORD v2's dev split uses under `menu.sub` (counted
# 2026-12-31: 49 nm, 32 cnt, 14 price on 18 receipts).
CORD_V2_ADD_ON_FIELDS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "menu.sub.nm": "line_items[].add_ons[].name",
        "menu.sub.cnt": "line_items[].add_ons[].quantity",
        "menu.sub.price": "line_items[].add_ons[].price",
    }
)


# Never printed text, and refused by Postgres in `jsonb` and `text`: U+0000 and the surrogate
# code points (a lone one can come from a JSON `\ud800` escape). Refused here, at the schema
# boundary, so a model reply carrying one is recorded `invalid` and a review edit gets a 422,
# instead of a database error after the (possibly billed) call that produced it.
_UNSTORABLE: Final = re.compile(r"[\x00\ud800-\udfff]")

# Length bounds per field (follow-up 89): a value longer than this is not a receipt value, and a
# receiver, a spreadsheet cell or the review UI never gets an unbounded string. Refused, like an
# unstorable character, so a model reply over the bound gets the repair call and a review edit
# a 422. Applied by validation only: the JSON schema sent to models is unchanged (`maxLength` is
# outside the portable subset), so the prompt hash is too. First values, not measured.
MAX_NAME_CHARS: Final = 256
MAX_VALUE_CHARS: Final = 64
# Add-on lines under one item (receipt-v3). CORD v2 dev's most is 10 (a set meal's parts); a
# longer list is not one item's options. Refused like an over-long value, by validation only
# (`maxItems` is outside the portable subset). A first value, not measured.
MAX_ADD_ONS: Final = 32

# Characters a person never sees printed (follow-up 89): C0 and C1 controls (ESC sequences for
# terminals, CR/LF for CSV and log lines), Unicode format characters (bidi embeddings, overrides,
# isolates and marks, zero-width spaces, the BOM, invisible "tag" characters that can smuggle
# text to an LLM) and the line and paragraph separators. Zero-width non-joiner and joiner
# (U+200C, U+200D) are kept: scripts such as Persian and emoji sequences need them.
_KEPT_FORMAT: Final = frozenset("\u200c\u200d")
# Whitespace controls become a space, so "NASI\nGORENG" doesn't become one word.
_SPACE_CONTROLS: Final = frozenset("\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f\x85\u2028\u2029")


def _invisible(char: str) -> bool:
    category = unicodedata.category(char)
    if category == "Cf":
        return char not in _KEPT_FORMAT
    return category in ("Cc", "Zl", "Zp")


def plain_text(value: str) -> str:
    """`value` with every character a person can't see printed taken out: whitespace controls
    become a space, the other controls and format characters are dropped. Nothing else changes
    (no case, spacing or Unicode normalisation): the value stays as printed. The grounding check
    (D36) applies the same function to the parsed text, so a value and its text still match."""
    if not any(_invisible(c) for c in value):
        return value
    return "".join(
        " " if c in _SPACE_CONTROLS else c
        for c in value
        if c in _SPACE_CONTROLS or not _invisible(c)
    )


def _as_printed(max_chars: int) -> BeforeValidator:
    def check(value: object) -> object:
        """An empty or whitespace-only string is not printed text: treat it as absent. A string
        with a character Postgres can't store, or longer than `max_chars` once invisible
        characters are out, is refused."""
        if isinstance(value, str):
            if _UNSTORABLE.search(value):
                raise ValueError("value contains a NUL or surrogate character")
            value = plain_text(value)
            if not value.strip():
                return None
            if len(value) > max_chars:
                raise ValueError(f"value is longer than {max_chars} characters")
        return value

    return BeforeValidator(check)


# Every value is a plain-text string as printed (follow-up 89): never longer than its bound,
# never holding a control or invisible format character. It may still start with `=`, `+`, `-`
# or `@` (a spreadsheet formula to a receiver) or hold markup: receivers treat it as data.
AsPrinted = Annotated[str | None, _as_printed(MAX_VALUE_CHARS)]
AsPrintedName = Annotated[str | None, _as_printed(MAX_NAME_CHARS)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AddOn(_Strict):
    """One add-on or option line printed under an item (a topping, "Less Ice", a set's part)."""

    name: AsPrintedName = Field(None, description="Add-on name exactly as printed, or null.")
    quantity: AsPrinted = Field(
        None, description="Quantity of the add-on exactly as printed, or null if not printed."
    )
    price: AsPrinted = Field(
        None, description="Price of the add-on exactly as printed, or null if not printed."
    )


def _bounded_add_ons(value: list[AddOn]) -> list[AddOn]:
    if len(value) > MAX_ADD_ONS:
        raise ValueError(f"more than {MAX_ADD_ONS} add-ons under one item")
    return value


class LineItem(_Strict):
    """One purchased item line."""

    name: AsPrintedName = Field(None, description="Item name exactly as printed, or null.")
    quantity: AsPrinted = Field(
        None, description="Quantity exactly as printed, or null if not printed."
    )
    unit_price: AsPrinted = Field(
        None, description="Price of one unit exactly as printed, or null if not printed."
    )
    price: AsPrinted = Field(
        None, description="Amount for this line exactly as printed, or null if not printed."
    )
    add_ons: Annotated[list[AddOn], AfterValidator(_bounded_add_ons)] = Field(
        default_factory=list,
        description=(
            "Add-on or option lines printed under this item (toppings, sizes, sugar or ice"
            " level, a set's parts), in printed order; never a separate purchased item."
            " Empty if none."
        ),
    )


class Receipt(_Strict):
    """One receipt. Copy each value exactly as printed; null if not shown; never compute one."""

    line_items: list[LineItem] = Field(
        default_factory=list,
        description="Purchased items in printed order, one entry per item line. Empty if none.",
    )
    subtotal: AsPrinted = Field(None, description="Subtotal exactly as printed, or null.")
    tax: AsPrinted = Field(None, description="Tax amount exactly as printed, or null.")
    service_charge: AsPrinted = Field(
        None, description="Service charge exactly as printed, or null."
    )
    discount: AsPrinted = Field(
        None, description="Receipt-level discount exactly as printed, including any sign, or null."
    )
    total: AsPrinted = Field(None, description="Total amount due exactly as printed, or null.")
    cash: AsPrinted = Field(None, description="Cash paid exactly as printed, or null.")
    change: AsPrinted = Field(None, description="Change given exactly as printed, or null.")


def _portable(
    node: Mapping[str, Any], defs: Mapping[str, Any], expanding: tuple[str, ...]
) -> dict[str, Any]:
    """Inline `$ref`s, drop Pydantic-only keywords, require every property; refuse the rest."""
    if "$ref" in node:
        name = str(node["$ref"]).removeprefix("#/$defs/")
        if name in expanding:
            raise ValueError(f"recursive schema reference to {name!r} cannot be inlined")
        siblings = {k: v for k, v in node.items() if k != "$ref"}
        return _portable({**defs[name], **siblings}, defs, (*expanding, name))
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key in _DROPPED_KEYWORDS:
            continue
        if key not in SUPPORTED_KEYWORDS:
            raise ValueError(f"schema keyword {key!r} is outside the portable subset")
        if key == "properties":
            out[key] = {name: _portable(sub, defs, expanding) for name, sub in value.items()}
        elif key == "items":
            out[key] = _portable(value, defs, expanding)
        elif key == "anyOf":
            out[key] = [_portable(sub, defs, expanding) for sub in value]
        elif key == "required":
            continue  # recomputed below
        else:
            out[key] = value
    if "properties" in out:
        # Constrained decoding then always emits every key; absence is an explicit null.
        out["required"] = list(out["properties"])
    return out


def receipt_json_schema() -> dict[str, Any]:
    """The receipt schema as sent to models (Ollama `format`, Gemini `responseJsonSchema`).

    Property order follows the model definition; Gemini 2.5+ emits keys in schema order.
    """
    raw = Receipt.model_json_schema(mode="validation")
    defs = raw.pop("$defs", {})
    return _portable(raw, defs, ())


def render_receipt_schema() -> str:
    """The committed file's exact text: sorted keys, 2-space indent, trailing newline."""
    return json.dumps(receipt_json_schema(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
