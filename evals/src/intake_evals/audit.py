"""Label audit of the CORD v2 ground truth (section 3.1, ADR 0016; docs/evals/label-audit.md).

`python -m intake_evals audit-labels` reads each dev and test label as released (before the label
overlay), maps it with `cord.map_gt_parse`, and checks that the labelled values agree with each
other. No model, no LLM judge, no image: every finding is a pure function of the label text and
this module, so a re-run on the same snapshot and code gives the same findings
(`audit-labels --verify RECORD`).

What it is not: the blind audit ADR 0016 asks for (a person comparing labels with the image). It
finds labels whose numbers disagree, not labels that disagree with the receipt, so it never sets
an overlay's `audited`.

`audit-labels --overlay` (follow-up 191) audits the labels after the label overlay instead: the
overlay's corrections applied to the mapped labels (a corrected value wins over the label's own
boxes in the arithmetic) and its excluded documents left out (listed in the record). The record
says which (`overlay.applied`), and `--verify` re-runs it the same way, refusing if the overlay
changed since.

Checks (`CHECK_VERSION`):

- `mapping`: the label maps to the receipt schema (else no other check runs).
- `amount_format`: every amount field (`subtotal` ... `change`, each item's quantity, unit price
  and price) parses as an amount under norm-v1. One that doesn't is scored as text, so a correct
  numeric prediction can never match it. An amount labelled in several boxes is flagged even when
  it parses: mapping rule 3 joins the boxes with a space and norm-v1 drops spaces, so "6,818" and
  "0" score as 6.818. The arithmetic checks read such an amount only when every box holds it.
- `missing_fields`: a total and at least one line item; every item with an amount has a name.
- `duplicate_items`: two items with the same normal forms.
- `line_arithmetic`: quantity x unit price = price, where all three parse.
- `items_vs_subtotal`: the sum of item prices = subtotal.
- `total_arithmetic`: subtotal (or the items' sum) + tax + service - |discount| = total.
- `payment_arithmetic`: cash - change = total.

Each finding has a class:

- `inconsistent`: labelled values contradict each other and no explanation this check version
  knows applies. Still not proof of a label error: the printed receipt may itself be wrong, or
  carry an amount nobody labelled. Only these make a document an exclusion candidate.
- `ambiguous`: a mismatch or oddity that a known receipt convention could explain, named in
  `explanations`: rounding (`rounding:1`, `rounding:100`, `rounding:500`), tax-inclusive prices,
  amounts our item sums leave out (sub-item prices, which receipt-v3 keeps as add-ons but the
  audit reads from the released label; item discounts, `sub_total.etc`, other payments)
  that reconcile it (`with_...`) or are merely present (`unmapped_present:<path>`), a repeated
  item, a missing field.
- `parse_ours`: our mapping or normaliser can't read a value the label holds as printed (a unit
  after a quantity, a printed symbol before an amount, the same amount boxed twice and joined by
  mapping rule 3).
- `parse_label`: the labelled value is not a clean value of its field (key text inside an amount,
  one key labelled twice with different values).

Values in findings come from the labels only (and amounts computed from them); the record carries
the CC BY 4.0 attribution (docs/runs/README.md).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import sys
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Any, Final

from pydantic import ValidationError

from intake_evals import cord
from intake_evals.cord import (
    DATASET,
    LABELS_FILE,
    MANIFEST_FILE,
    RAW_DIR,
    REVISION,
    CordFormatError,
    Correction,
    Overlay,
    apply_correction,
    load_overlay,
    map_gt_parse,
)
from intake_evals.harness import REPO_ROOT, RUNS_DIR, GitState, git_snapshot, unpack_git
from intake_evals.normalise import (
    NORMALISATION_VERSION,
    amount_form,
    display,
    parse_amount,
    text_form,
)
from intake_schemas.receipt import CORD_V2_FIELDS, SCHEMA_VERSION, LineItem, Receipt

CHECK_VERSION: Final = "label-audit-v1"
RECORD_FORMAT: Final = "label-audit-record-v1"
RUN_PREFIX: Final = "label-audit-"
RECORD_GLOB: Final = f"{RUN_PREFIX}*.json"
SPLITS: Final = ("dev", "test")
# The same variable and folder rule as `adapters.snapshot_dir` (not imported: adapters needs the
# API package, the audit needs nothing beyond the labels).
ENV_CORD_DIR: Final = "INTAKE_EVALS_CORD_DIR"

# Parameters of `label-audit-v1` (first values, chosen before the first run; recorded in every
# record). Off by at most 1 is a rounded tax or a rounded net price; a labelled amount that is a
# multiple of 100 or 500 and equals the expected amount rounded down or up to it is cash rounding.
EXACT_TOLERANCE: Final = Decimal(1)
ROUNDING_UNITS: Final = (100, 500)

INCONSISTENT: Final = "inconsistent"
AMBIGUOUS: Final = "ambiguous"
PARSE_OURS: Final = "parse_ours"
PARSE_LABEL: Final = "parse_label"
CLASSES: Final = (INCONSISTENT, AMBIGUOUS, PARSE_OURS, PARSE_LABEL)

CHECKS: Final = (
    "mapping",
    "amount_format",
    "missing_fields",
    "duplicate_items",
    "line_arithmetic",
    "items_vs_subtotal",
    "total_arithmetic",
    "payment_arithmetic",
)

SCALAR_AMOUNTS: Final = ("subtotal", "tax", "service_charge", "discount", "total", "cash", "change")
ITEM_AMOUNTS: Final = ("quantity", "unit_price", "price")
# Our field -> (CORD section, CORD key), from the schema's mapping table.
_LABEL_KEY: Final[Mapping[str, tuple[str, str]]] = {
    target: (source.partition(".")[0], source.partition(".")[2])
    for source, target in CORD_V2_FIELDS.items()
    if not target.startswith("line_items")
}
_ITEM_LABEL_KEY: Final[Mapping[str, str]] = {
    target.removeprefix("line_items[]."): source.removeprefix("menu.")
    for source, target in CORD_V2_FIELDS.items()
    if target.startswith("line_items")
}
# Labelled amounts the mapping drops (docs/evals/dataset.md rule 7) that can move a sum.
SUB_TOTAL_UNMAPPED: Final = ("othersvc_price", "tax_and_service", "etc")
TOTAL_UNMAPPED: Final = ("total_etc", "creditcardprice", "emoneyprice")
OTHER_PAYMENTS: Final = ("creditcardprice", "emoneyprice")

# Changes line as dataset.md asks: what this record holds.
ATTRIBUTION: Final = (
    "Receipt labels from CORD v2 (`naver-clova-ix/cord-v2`, revision `{revision}`) by NAVER Clova "
    'AI: S. Park, S. Shin, B. Lee, J. Lee, J. Surh, M. Seo, H. Lee, "CORD: A Consolidated Receipt '
    'Dataset for Post-OCR Parsing", Document Intelligence Workshop at NeurIPS 2019. Licensed under '
    "CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/). Changes: labels mapped to Intake's "
    "receipt schema as released (no overlay applied); the findings and the amounts computed from "
    "the labels are Intake's own checks."
)
# The same for an audit after the overlay (`--overlay`).
OVERLAY_ATTRIBUTION: Final = ATTRIBUTION.replace(
    "as released (no overlay applied)",
    "with Intake's label overlay {overlay} applied (its corrections, and its excluded documents"
    " left out)",
)

_UNIT_QUANTITY: Final = re.compile(r"[0-9]+(?:[.,][0-9]+)?\s*[^\W\d_]+")
_EDGE_SYMBOLS: Final = re.compile(r"^[^0-9A-Za-z]+|[^0-9A-Za-z]+$")


class AuditRefused(ValueError):
    """The audit cannot give a record: a snapshot that is not the pinned one, a parquet file that
    does not match the manifest, no git SHA, a record of another format or check version."""


# --- reading the labels -----------------------------------------------------------------------


@dataclass(frozen=True)
class LabelRow:
    """One label as unpacked: `ground_truth` is the dataset's string, verbatim."""

    id: str
    split: str
    ground_truth: str

    @property
    def label_sha256(self) -> str:
        return label_sha256(self.ground_truth)


def label_sha256(ground_truth: str) -> str:
    """The label's identity: sha256 of the released `ground_truth` string (UTF-8). It keys the
    exclusion list (`label_exclusions`) and `Sample.label_sha256`."""
    return hashlib.sha256(ground_truth.encode("utf-8")).hexdigest()


def snapshot_dir() -> Path:
    configured = os.environ.get(ENV_CORD_DIR)
    path = Path(configured) if configured else RAW_DIR / REVISION
    if path.name != REVISION:
        raise AuditRefused(f"{ENV_CORD_DIR} must name a folder called {REVISION}, got {path}")
    return path


def read_rows(split: str, snapshot: Path) -> list[LabelRow]:
    labels = snapshot / split / LABELS_FILE
    if not labels.is_file():
        raise FileNotFoundError(f"{labels} is missing: run scripts/fetch_cord.py (dataset.md)")
    rows = []
    with labels.open(encoding="utf-8") as lines:
        for line in lines:
            record = json.loads(line)
            rows.append(LabelRow(record["id"], split, record["ground_truth"]))
    return rows


# --- amounts ----------------------------------------------------------------------------------


def _strings(value: Any) -> list[str]:
    """Every string leaf of a labelled value (a list of boxes gives one string per box)."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, int | float) and not isinstance(value, bool):
        return [str(value)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def _sum(values: Iterable[str], *, absolute: bool = False) -> Decimal | None:
    """The sum of labelled amounts; None if any does not parse."""
    total = Decimal(0)
    for value in values:
        amount = parse_amount(value)
        if amount is None:
            return None
        total += abs(amount) if absolute else amount
    return total


def _rounding(expected: Decimal, labelled: Decimal) -> str | None:
    """ "exact", the rounding that turns `expected` into `labelled`, or None."""
    if expected == labelled:
        return "exact"
    if abs(expected - labelled) <= EXACT_TOLERANCE:
        return "rounding:1"
    for unit in ROUNDING_UNITS:
        if labelled % unit == 0:
            steps = expected / unit
            down = steps.to_integral_value(rounding=ROUND_FLOOR) * unit
            up = steps.to_integral_value(rounding=ROUND_CEILING) * unit
            if labelled in (down, up):
                return f"rounding:{unit}"
    return None


def _show(amount: Decimal | None) -> str | None:
    return None if amount is None else display(amount)


# --- the raw label next to the mapped receipt ----------------------------------------------------


@dataclass(frozen=True)
class _Entry:
    """A menu entry that maps to a line item, with the money labels the mapping drops."""

    raw: Mapping[str, Any]
    discounts: tuple[str, ...]
    sub_prices: tuple[str, ...]
    item_subtotals: tuple[str, ...]


@dataclass(frozen=True)
class _Label:
    """`receipt` is the mapped label (shown in findings); `calc` is what the arithmetic reads: the
    same, except that an amount labelled in several boxes (joined by mapping rule 3, which norm-v1
    may then misread: "6,818 0" parses as 6.818) is the one amount when every box holds it, and
    unreadable otherwise."""

    receipt: Receipt
    calc: Receipt
    entries: tuple[_Entry, ...]
    gt: Mapping[str, Any]
    unmapped: Mapping[str, tuple[str, ...]]  # label path -> strings, document level

    def unmapped_paths(self, *paths: str) -> list[str]:
        return [p for p in paths if self.unmapped.get(p)]


def _entries(gt: Mapping[str, Any]) -> tuple[_Entry, ...]:
    """Walk `menu` as `map_gt_parse` does, keeping the entries that become line items."""
    if "menu" not in gt:
        return ()
    entries = []
    for entry in cord._objects(gt["menu"], "menu"):
        fields = {
            cord._ITEM_FIELDS[k]: cord._scalar(v, f"menu.{k}")
            for k, v in entry.items()
            if k in cord._ITEM_FIELDS
        }
        if LineItem(**fields) == LineItem():
            continue
        subs = entry.get("sub")
        sub_prices = [
            s
            for sub in (cord._objects(subs, "menu.sub") if subs is not None else [])
            for s in _strings(sub.get("price"))
        ]
        sub_prices += [
            s
            for k, v in entry.items()
            if k.startswith("sub_") and "price" in k
            for s in _strings(v)
        ]
        entries.append(
            _Entry(
                raw=entry,
                discounts=tuple(_strings(entry.get("discountprice"))),
                sub_prices=tuple(sub_prices),
                item_subtotals=tuple(_strings(entry.get("itemsubtotal"))),
            )
        )
    return tuple(entries)


def _section_values(gt: Mapping[str, Any], section: str, key: str) -> list[str]:
    value = gt.get(section)
    groups = value if isinstance(value, list) else [value]
    return [s for g in groups if isinstance(g, Mapping) for s in _strings(g.get(key))]


def _leaves(value: Any, key: str | None = None) -> list[str]:
    """String leaves under `value`; with `key`, only those under that key at any depth."""
    if isinstance(value, Mapping):
        out: list[str] = []
        for k, v in value.items():
            nested = isinstance(v, Mapping) or (
                isinstance(v, list) and any(isinstance(x, Mapping) for x in v)
            )
            if nested:
                out += _leaves(v, key)
            elif key is None or k == key:
                out += _strings(v)
        return out
    if isinstance(value, list):
        return [s for v in value for s in _leaves(v, key)]
    return _strings(value) if key is None else []


_UNREADABLE: Final = "joined amounts"  # never parses as an amount


def _boxes(raw: Any) -> list[str]:
    return _strings(raw) if isinstance(raw, list) else []


def _calc_value(value: str | None, raw: Any) -> str | None:
    boxes = _boxes(raw)
    if len(boxes) < 2:
        return value
    amounts = [parse_amount(b) for b in boxes]
    if all(a is not None for a in amounts) and len(set(amounts)) == 1:
        return boxes[0]
    return _UNREADABLE


def _calc(receipt: Receipt, entries: Sequence[_Entry], gt: Mapping[str, Any]) -> Receipt:
    items = [
        item.model_copy(
            update={
                name: _calc_value(getattr(item, name), entry.raw.get(_ITEM_LABEL_KEY[name]))
                for name in ITEM_AMOUNTS
            }
        )
        for item, entry in zip(receipt.line_items, entries, strict=True)
    ]
    scalars = {
        name: _calc_value(getattr(receipt, name), _raw_scalar(gt, name)) for name in SCALAR_AMOUNTS
    }
    return receipt.model_copy(update={"line_items": items, **scalars})


def _read_label(row: LabelRow) -> _Label:
    gt = cord._parse_ground_truth(row.ground_truth, row.id)["gt_parse"]
    receipt = map_gt_parse(gt).receipt
    entries = _entries(gt)
    if len(entries) != len(receipt.line_items):
        raise CordFormatError("menu walk does not match the mapping")  # a bug here, not a label
    unmapped: dict[str, tuple[str, ...]] = {}
    for key in SUB_TOTAL_UNMAPPED:
        unmapped[f"sub_total.{key}"] = tuple(_section_values(gt, "sub_total", key))
    for key in TOTAL_UNMAPPED:
        unmapped[f"total.{key}"] = tuple(_section_values(gt, "total", key))
    unmapped["void_menu.price"] = tuple(_leaves(gt.get("void_menu"), "price"))
    unmapped["void_total"] = tuple(_leaves(gt.get("void_total")))
    unmapped["menu.discountprice"] = tuple(s for e in entries for s in e.discounts)
    unmapped["menu.sub.price"] = tuple(s for e in entries for s in e.sub_prices)
    unmapped["menu.itemsubtotal"] = tuple(s for e in entries for s in e.item_subtotals)
    calc = _calc(receipt, entries, gt)
    return _Label(receipt, calc, entries, gt, {k: v for k, v in unmapped.items() if v})


# --- findings ---------------------------------------------------------------------------------


def _finding(
    check: str,
    cls: str,
    fields: Mapping[str, Any],
    explanations: Sequence[str] = (),
    **computed: Any,
) -> dict[str, Any]:
    finding: dict[str, Any] = {"check": check, "class": cls, "fields": dict(fields)}
    finding.update(computed)
    finding["explanations"] = list(explanations)
    return finding


def _judge(
    check: str,
    labelled: Decimal,
    expected: Decimal,
    candidates: Iterable[tuple[str, Decimal | None]],
    *,
    fields: Mapping[str, Any],
    unmapped: Sequence[str] = (),
    other: Sequence[str] = (),
) -> dict[str, Any] | None:
    """None if `expected` equals `labelled`; else a finding, ambiguous when a rounding or a
    candidate reconciles it, or when amounts the mapping drops (`unmapped`) or `other` reasons
    leave it open, and inconsistent otherwise."""
    how = _rounding(expected, labelled)
    if how == "exact":
        return None
    explanations = [how] if how else []
    for name, value in candidates:
        if value is None or value == expected:
            continue
        fit = _rounding(value, labelled)
        if fit:
            explanations.append(name if fit == "exact" else f"{name}+{fit}")
    if not explanations:
        explanations = [f"unmapped_present:{p}" for p in unmapped] + list(other)
    return _finding(
        check,
        AMBIGUOUS if explanations else INCONSISTENT,
        fields,
        explanations,
        expected=_show(expected),
        labelled=_show(labelled),
        difference=_show(labelled - expected),
    )


def _raw_scalar(gt: Mapping[str, Any], field_name: str) -> Any:
    section, key = _LABEL_KEY[field_name]
    value = gt.get(section)
    for group in value if isinstance(value, list) else [value]:
        if isinstance(group, Mapping) and key in group:
            return group[key]
    return None


def _format_class(field_name: str, value: str, raw: Any) -> tuple[str, str]:
    """Why an amount does not parse, from the labelled value alone (deterministic rules)."""
    if isinstance(raw, list) and len(raw) > 1:
        parts = [parse_amount(p) if isinstance(p, str) else None for p in raw]
        if all(p is not None for p in parts):
            if len(set(parts)) == 1:
                return PARSE_OURS, "joined_equal_amounts"
            return AMBIGUOUS, "joined_different_amounts"
    text = unicodedata.normalize("NFKC", value).strip()
    if field_name == "quantity" and _UNIT_QUANTITY.fullmatch(text):
        return PARSE_OURS, "quantity_with_unit"
    if not any(c.isdigit() for c in text):
        return AMBIGUOUS, "no_digits"
    if parse_amount(_EDGE_SYMBOLS.sub("", text)) is not None:
        return PARSE_OURS, "printed_symbol"
    if any(c.isalpha() for c in text):
        return PARSE_LABEL, "text_in_amount"
    return AMBIGUOUS, "unreadable_amount"


def _amount_format(label: _Label) -> list[dict[str, Any]]:
    found = []
    targets: list[tuple[str, str, str | None, Any]] = [
        (name, name, getattr(label.receipt, name), _raw_scalar(label.gt, name))
        for name in SCALAR_AMOUNTS
    ]
    for i, (item, entry) in enumerate(zip(label.receipt.line_items, label.entries, strict=True)):
        targets += [
            (
                f"line_items[{i}].{name}",
                name,
                getattr(item, name),
                entry.raw.get(_ITEM_LABEL_KEY[name]),
            )
            for name in ITEM_AMOUNTS
        ]
    for path, name, value, raw in targets:
        if value is None or (len(_boxes(raw)) < 2 and parse_amount(value) is not None):
            continue
        cls, why = _format_class(name, value, raw)
        # How norm-v1 scores the value: as text (a numeric prediction never matches it), or as
        # an amount that may not be the labelled one ("2.650 0" reads as 2.65).
        form = amount_form(value)
        scored_as = {
            "as": "amount" if isinstance(form, Decimal) else "text",
            "value": display(form),
        }
        found.append(_finding("amount_format", cls, {path: value}, [why], scored_as=scored_as))
    return found


def _missing_fields(label: _Label) -> list[dict[str, Any]]:
    found = []
    receipt = label.receipt
    if receipt.total is None:
        found.append(_finding("missing_fields", AMBIGUOUS, {"total": None}, ["no_total"]))
    if not receipt.line_items:
        found.append(_finding("missing_fields", AMBIGUOUS, {"line_items": []}, ["no_line_items"]))
    for i, item in enumerate(receipt.line_items):
        if item.name is None:
            # The parent's four fields only: label-audit-v1 predates add-ons (receipt-v3), and
            # reads sub-item prices from the released label (`menu.sub.price` below).
            fields = {
                f"line_items[{i}].{k}": v for k, v in item.model_dump(exclude={"add_ons"}).items()
            }
            found.append(_finding("missing_fields", AMBIGUOUS, fields, ["item_without_name"]))
    return found


def _item_key(item: LineItem) -> tuple[Any, ...]:
    return (
        text_form(item.name),
        amount_form(item.quantity),
        amount_form(item.unit_price),
        amount_form(item.price),
    )


def _duplicate_items(label: _Label) -> tuple[list[dict[str, Any]], Decimal | None]:
    """Findings, and the price of the extra copies (None when a price does not parse)."""
    items = label.receipt.line_items
    seen: dict[tuple[Any, ...], list[int]] = {}
    for i, item in enumerate(items):
        seen.setdefault(_item_key(item), []).append(i)
    found = []
    extra: Decimal | None = Decimal(0)
    for indices in seen.values():
        if len(indices) < 2:
            continue
        first = items[indices[0]]
        fields = {
            f"line_items[{indices[0]}].{k}": v
            for k, v in first.model_dump(exclude={"add_ons"}).items()
        }
        fields["indices"] = indices
        found.append(
            _finding("duplicate_items", AMBIGUOUS, fields, [f"repeated_item:{len(indices)}"])
        )
        price = parse_amount(first.price) if first.price is not None else Decimal(0)
        extra = None if price is None or extra is None else extra + price * (len(indices) - 1)
    return found, (extra if found else None)


def _line_arithmetic(label: _Label) -> tuple[list[dict[str, Any]], bool]:
    found = []
    ran = False
    shown = label.receipt.line_items
    for i, (item, entry) in enumerate(zip(label.calc.line_items, label.entries, strict=True)):
        quantity, unit, price = (
            parse_amount(v) if v is not None else None
            for v in (item.quantity, item.unit_price, item.price)
        )
        if quantity is None or unit is None or price is None or quantity <= 0:
            continue
        ran = True
        expected = quantity * unit
        discounts = _sum(entry.discounts, absolute=True) if entry.discounts else None
        subs = _sum(entry.sub_prices) if entry.sub_prices else None
        candidates = [
            ("with_item_discount", None if discounts is None else expected - discounts),
            ("with_sub_item_prices", None if subs is None else expected + subs),
            ("price_is_unit_price", unit if quantity != 1 else None),
        ]
        unmapped = [
            p
            for p, present in (
                ("menu.discountprice", entry.discounts),
                ("menu.sub.price", entry.sub_prices),
                ("menu.itemsubtotal", entry.item_subtotals),
            )
            if present
        ]
        fields = {
            f"line_items[{i}].quantity": shown[i].quantity,
            f"line_items[{i}].unit_price": shown[i].unit_price,
            f"line_items[{i}].price": shown[i].price,
        }
        finding = _judge(
            "line_arithmetic", price, expected, candidates, fields=fields, unmapped=unmapped
        )
        if finding:
            found.append(finding)
    return found, ran


@dataclass(frozen=True)
class _Items:
    """The items' sum, or why there is none."""

    total: Decimal | None
    complete: bool  # every item has a parsed price
    without_price: int
    skip: str | None


def _items_sum(receipt: Receipt) -> _Items:
    if not receipt.line_items:
        return _Items(None, False, 0, "no_line_items")
    prices = [item.price for item in receipt.line_items]
    without = sum(p is None for p in prices)
    if without == len(prices):
        return _Items(None, False, without, "no_item_price")
    total = _sum(p for p in prices if p is not None)
    if total is None:
        return _Items(None, False, without, "item_price_unreadable")
    return _Items(total, without == 0, without, None)


def _amount(receipt: Receipt, name: str) -> tuple[Decimal | None, bool]:
    """(the parsed amount or 0 when not labelled, readable)."""
    value = getattr(receipt, name)
    if value is None:
        return Decimal(0), True
    amount = parse_amount(value)
    return amount, amount is not None


def _per_unit_sum(receipt: Receipt) -> Decimal | None:
    """The items' sum if each labelled price were a unit price (quantity x price); None unless
    every priced item has a readable quantity and one is not 1."""
    total, any_other = Decimal(0), False
    for item in receipt.line_items:
        if item.price is None:
            continue
        quantity = parse_amount(item.quantity) if item.quantity is not None else None
        price = parse_amount(item.price)
        if quantity is None or price is None:
            return None
        any_other = any_other or quantity != 1
        total += quantity * price
    return total if any_other else None


def _filled_sum(receipt: Receipt) -> Decimal | None:
    """The items' sum with each missing price taken as quantity x unit price; None unless every
    unpriced item has both."""
    total = Decimal(0)
    for item in receipt.line_items:
        if item.price is not None:
            amount = parse_amount(item.price)
        elif item.quantity is not None and item.unit_price is not None:
            quantity, unit = parse_amount(item.quantity), parse_amount(item.unit_price)
            amount = None if quantity is None or unit is None else quantity * unit
        else:
            amount = None
        if amount is None:
            return None
        total += amount
    return total


def _items_vs_subtotal(
    label: _Label, items: _Items, duplicates_extra: Decimal | None
) -> tuple[list[dict[str, Any]], str | None]:
    receipt, shown = label.calc, label.receipt
    if receipt.subtotal is None:
        return [], "no_subtotal"
    subtotal = parse_amount(receipt.subtotal)
    if subtotal is None:
        return [], "subtotal_unreadable"
    if items.total is None:
        return [], items.skip
    total = items.total
    tax, tax_ok = _amount(receipt, "tax")
    service, service_ok = _amount(receipt, "service_charge")
    entries = label.entries
    subs = _sum(s for e in entries for s in e.sub_prices)
    discounts = _sum((s for e in entries for s in e.discounts), absolute=True)
    has_subs = any(e.sub_prices for e in entries)
    has_discounts = any(e.discounts for e in entries)
    candidates: list[tuple[str, Decimal | None]] = []
    if tax_ok and service_ok and tax is not None and service is not None and (tax or service):
        candidates.append(("tax_inclusive", total - tax - service))
    if has_subs:
        candidates.append(("with_sub_item_prices", None if subs is None else total + subs))
    if has_discounts:
        candidates.append(("with_item_discounts", None if discounts is None else total - discounts))
    if has_subs and has_discounts and subs is not None and discounts is not None:
        candidates.append(("with_sub_item_prices_and_item_discounts", total + subs - discounts))
    if any(e.item_subtotals for e in entries):
        values = [
            e.item_subtotals[-1] if e.item_subtotals else item.price
            for e, item in zip(entries, receipt.line_items, strict=True)
        ]
        known = [v for v in values if v is not None]
        candidates.append(("with_item_subtotals", _sum(known)))
    per_unit = _per_unit_sum(receipt)
    if per_unit is not None:
        candidates.append(("prices_per_unit", per_unit))
    if items.without_price:
        candidates.append(("missing_prices_from_unit_price", _filled_sum(receipt)))
    if duplicates_extra is not None:
        candidates.append(("without_duplicate_items", total - duplicates_extra))
    fields: dict[str, Any] = {"subtotal": shown.subtotal}
    fields.update({f"line_items[{i}].price": it.price for i, it in enumerate(shown.line_items)})
    finding = _judge(
        "items_vs_subtotal",
        subtotal,
        total,
        candidates,
        fields=fields,
        unmapped=label.unmapped_paths(
            "menu.sub.price", "menu.discountprice", "menu.itemsubtotal", "void_menu.price"
        ),
        other=["items_without_price"] if items.without_price else [],
    )
    return ([finding] if finding else []), None


def _total_arithmetic(label: _Label, items: _Items) -> tuple[list[dict[str, Any]], str | None]:
    receipt, shown = label.calc, label.receipt
    if receipt.total is None:
        return [], "no_total"
    total = parse_amount(receipt.total)
    if total is None:
        return [], "total_unreadable"
    from_items = receipt.subtotal is None
    if not from_items:
        base = parse_amount(receipt.subtotal) if receipt.subtotal is not None else None
        if base is None:
            return [], "subtotal_unreadable"
    elif items.total is not None and items.complete:
        base = items.total
    else:
        return [], "no_base"
    parts = {}
    for name in ("tax", "service_charge", "discount"):
        amount, ok = _amount(receipt, name)
        if not ok or amount is None:
            return [], f"{name}_unreadable"
        parts[name] = amount
    tax, service, discount = parts["tax"], parts["service_charge"], abs(parts["discount"])
    expected = base + tax + service - discount

    candidates: list[tuple[str, Decimal | None]] = []
    flags = [("tax_inclusive", tax), ("service_inclusive", service), ("discount_applied", discount)]
    present = [(name, amount) for name, amount in flags if amount]
    for mask in range(1, 2 ** len(present)):
        chosen = [present[b] for b in range(len(present)) if mask >> b & 1]
        value = expected
        for name, amount in chosen:
            value = value + amount if name == "discount_applied" else value - amount
        candidates.append(("&".join(name for name, _ in chosen), value))
    if not from_items and items.total is not None and items.complete:
        candidates.append(("items_as_base", items.total + tax + service - discount))
    if from_items:
        subs = label.unmapped.get("menu.sub.price")
        if subs:
            found_subs = _sum(subs)
            candidates.append(
                ("with_sub_item_prices", None if found_subs is None else expected + found_subs)
            )
        item_discounts = label.unmapped.get("menu.discountprice")
        if item_discounts:
            amount = _sum(item_discounts, absolute=True)
            candidates.append(
                ("with_item_discounts", None if amount is None else expected - amount)
            )
    othersvc = label.unmapped.get("sub_total.othersvc_price")
    if othersvc:
        amount = _sum(othersvc)
        candidates.append(("with_other_service", None if amount is None else expected + amount))
    tas = label.unmapped.get("sub_total.tax_and_service")
    if tas:
        amount = _sum(tas)
        candidates.append(
            ("with_tax_and_service", None if amount is None else base + amount - discount)
        )
    etc = label.unmapped.get("sub_total.etc")
    if etc:
        plus, minus = _sum(etc), _sum(etc, absolute=True)
        candidates.append(("with_sub_total_etc", None if plus is None else expected + plus))
        candidates.append(("less_sub_total_etc", None if minus is None else expected - minus))

    fields = {
        name: getattr(shown, name)
        for name in ("subtotal", "tax", "service_charge", "discount", "total")
        if getattr(shown, name) is not None
    }
    if from_items:
        fields.update({f"line_items[{i}].price": it.price for i, it in enumerate(shown.line_items)})
    unmapped_paths = [
        "sub_total.othersvc_price",
        "sub_total.tax_and_service",
        "sub_total.etc",
        "total.total_etc",
        "void_total",
    ]
    if from_items:
        unmapped_paths += ["menu.sub.price", "menu.discountprice", "menu.itemsubtotal"]
    finding = _judge(
        "total_arithmetic",
        total,
        expected,
        candidates,
        fields=fields,
        unmapped=label.unmapped_paths(*unmapped_paths),
    )
    return ([finding] if finding else []), None


def _payment_arithmetic(label: _Label) -> tuple[list[dict[str, Any]], str | None]:
    receipt, shown = label.calc, label.receipt
    if receipt.cash is None or receipt.change is None or receipt.total is None:
        return [], "no_cash_change_or_total"
    cash, change, total = (parse_amount(v) for v in (receipt.cash, receipt.change, receipt.total))
    if cash is None or change is None or total is None:
        return [], "amount_unreadable"
    expected = cash - change
    candidates: list[tuple[str, Decimal | None]] = []
    if change < 0:
        candidates.append(("change_sign", cash - abs(change)))
    others = [s for key in OTHER_PAYMENTS for s in label.unmapped.get(f"total.{key}", ())]
    if others:
        amount = _sum(others)
        candidates.append(("with_other_payments", None if amount is None else expected + amount))
    # `total.total_etc` is unlabelled in meaning; on these receipts it is often a second payment.
    total_etc = label.unmapped.get("total.total_etc")
    if total_etc:
        amount = _sum(total_etc)
        candidates.append(("with_total_etc", None if amount is None else expected + amount))
    fields = {"cash": shown.cash, "change": shown.change, "total": shown.total}
    finding = _judge(
        "payment_arithmetic",
        total,
        expected,
        candidates,
        fields=fields,
        unmapped=label.unmapped_paths(
            "total.total_etc", "total.creditcardprice", "total.emoneyprice"
        ),
    )
    return ([finding] if finding else []), None


def _set(receipt: Receipt, path: str, value: Any) -> Receipt:
    """`receipt` with one field (a top-level field or `line_items[i].field`) set, unchecked."""
    data = receipt.model_dump(mode="json")
    if match := cord._ITEM_PATH.fullmatch(path):
        data["line_items"][int(match[1])][match[2]] = value
    else:
        data[path] = value
    return Receipt.model_validate(data)


def _corrected(label: _Label, corrections: Sequence[Correction]) -> _Label:
    """The label after the overlay's corrections (`cord.apply_correction`, which refuses one
    whose `was` no longer matches). The arithmetic reads a corrected value as corrected, not
    from the label's boxes; a corrected item list has no boxes or dropped amounts per item."""
    receipt = label.receipt
    for correction in corrections:
        receipt = apply_correction(receipt, correction)
    whole_list = any(c.path == "line_items" for c in corrections)
    entries = (
        tuple(_Entry({}, (), (), ()) for _ in receipt.line_items) if whole_list else label.entries
    )
    calc = _calc(receipt, entries, label.gt)
    for correction in corrections:
        if correction.path != "line_items":
            calc = _set(calc, correction.path, correction.value)
    return _Label(receipt, calc, entries, label.gt, label.unmapped)


def audit_document(row: LabelRow, corrections: Sequence[Correction] = ()) -> dict[str, Any]:
    """Every check on one label: its findings and the checks that could not run (with why).
    With `corrections` (the overlay's for this document, `--overlay`), the label after them; the
    document lists the corrected paths."""
    document: dict[str, Any] = {
        "id": row.id,
        "split": row.split,
        "label_sha256": row.label_sha256,
        "findings": [],
        "skipped": [],
    }
    if corrections:
        document["overlay_corrections"] = [c.path for c in corrections]
    try:
        label = _read_label(row)
    except (CordFormatError, ValidationError) as exc:
        # Conflicting duplicates are the label's; any other shape (or a value the schema
        # refuses) is a case our mapping does not handle.
        conflict = isinstance(exc, CordFormatError) and "labelled twice" in str(exc)
        reason = "conflicting_duplicate_key" if conflict else "unmapped_shape"
        if isinstance(exc, ValidationError):
            reason = "schema_refused"
        document["findings"].append(
            _finding("mapping", PARSE_LABEL if conflict else PARSE_OURS, {}, [reason])
        )
        document["skipped"] = [{"check": c, "reason": "mapping_failed"} for c in CHECKS[1:]]
        if corrections:
            raise AuditRefused(
                f"{row.id}: the overlay corrects a label that does not map"
            ) from None
        return document
    if corrections:
        try:
            label = _corrected(label, corrections)
        except (CordFormatError, ValidationError) as exc:
            # An overlay that does not apply is the overlay's error, never a label finding.
            raise AuditRefused(
                f"{row.id}: the overlay's correction does not apply: {exc}"
            ) from None

    findings: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    findings += _amount_format(label)
    findings += _missing_fields(label)
    duplicates, extra = _duplicate_items(label)
    findings += duplicates
    line, ran = _line_arithmetic(label)
    findings += line
    if not ran:
        skipped.append({"check": "line_arithmetic", "reason": "no_item_with_all_three"})
    items = _items_sum(label.calc)
    steps: list[tuple[str, Callable[[], tuple[list[dict[str, Any]], str | None]]]] = [
        ("items_vs_subtotal", lambda: _items_vs_subtotal(label, items, extra)),
        ("total_arithmetic", lambda: _total_arithmetic(label, items)),
        ("payment_arithmetic", lambda: _payment_arithmetic(label)),
    ]
    for check, step in steps:
        result, skip = step()
        findings += result
        if skip:
            skipped.append({"check": check, "reason": skip})
    document["findings"] = findings
    document["skipped"] = skipped
    return document


# --- the record -------------------------------------------------------------------------------


def summarise(documents: Sequence[Mapping[str, Any]], splits: Sequence[str]) -> dict[str, Any]:
    """Counts, all derived from `documents` (docs/evals/label-audit.md quotes only these)."""
    summary: dict[str, Any] = {
        "documents": {},
        "documents_with_findings": {},
        "findings": {},
        "checks_run": {},
        "checks_skipped": {},
        "exclusion_candidates": {},
    }
    for split in splits:
        docs = [d for d in documents if d["split"] == split]
        with_class = {
            cls: sum(any(f["class"] == cls for f in d["findings"]) for d in docs) for cls in CLASSES
        }
        with_class["any"] = sum(bool(d["findings"]) for d in docs)
        findings: dict[str, dict[str, int]] = {}
        for d in docs:
            for f in d["findings"]:
                findings.setdefault(f["check"], {}).setdefault(f["class"], 0)
                findings[f["check"]][f["class"]] += 1
        skipped: dict[str, Counter[str]] = {}
        for d in docs:
            for s in d["skipped"]:
                skipped.setdefault(s["check"], Counter())[s["reason"]] += 1
        summary["documents"][split] = len(docs)
        summary["documents_with_findings"][split] = with_class
        summary["findings"][split] = {
            check: dict(sorted(findings[check].items())) for check in CHECKS if check in findings
        }
        summary["checks_run"][split] = {
            check: len(docs) - sum(skipped.get(check, Counter()).values()) for check in CHECKS
        }
        summary["checks_skipped"][split] = {
            check: dict(sorted(skipped[check].items())) for check in CHECKS if check in skipped
        }
        summary["exclusion_candidates"][split] = with_class[INCONSISTENT]
    return summary


def exclusion_candidates(documents: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Documents with at least one `inconsistent` finding, keyed by id and label sha256."""
    return [
        {
            "id": d["id"],
            "split": d["split"],
            "label_sha256": d["label_sha256"],
            "checks": sorted({f["check"] for f in d["findings"] if f["class"] == INCONSISTENT}),
        }
        for d in documents
        if any(f["class"] == INCONSISTENT for f in d["findings"])
    ]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _inputs(snapshot: Path, splits: Sequence[str], *, hash_parquet: bool) -> dict[str, Any]:
    """What was read: each labels file's sha256 and rows, and each parquet file against the
    committed manifest (refused on a mismatch; `null` when not on disk or not hashed)."""
    manifest = json.loads(MANIFEST_FILE.read_text(encoding="utf-8"))
    inputs: dict[str, Any] = {}
    for split in splits:
        labels = snapshot / split / LABELS_FILE
        parquet = []
        for entry in manifest["files"]:
            if entry["split"] != split:
                continue
            local = snapshot / "parquet" / Path(entry["path"]).name
            on_disk = _sha256_file(local) if hash_parquet and local.is_file() else None
            if on_disk is not None and on_disk != entry["sha256"]:
                raise AuditRefused(f"{local.name}: sha256 does not match the manifest")
            parquet.append(
                {"path": entry["path"], "manifest_sha256": entry["sha256"], "sha256": on_disk}
            )
        with labels.open(encoding="utf-8") as f:
            rows = sum(1 for _ in f)
        inputs[split] = {
            "labels_file": f"evals/data/cord-v2/raw/{REVISION}/{split}/{LABELS_FILE}",
            "labels_sha256": _sha256_file(labels),
            "rows": rows,
            "parquet": parquet,
        }
    return inputs


def _fetch_info(snapshot: Path) -> dict[str, Any] | None:
    path = snapshot / "fetch.json"
    if not path.is_file():
        return None
    fetch = json.loads(path.read_text(encoding="utf-8"))
    return {"fetched_at": fetch.get("fetched_at"), "rows": fetch.get("rows")}


def new_run_id(started: datetime) -> str:
    return (
        f"{RUN_PREFIX}{started:%Y%m%d-%H%M%S}-{started.microsecond // 1000:03d}-"
        f"{secrets.token_hex(2)}"
    )


def audit_documents(
    snapshot: Path, splits: Sequence[str], overlay: Overlay | None = None
) -> list[dict[str, Any]]:
    """Every label of `splits` as released; with `overlay`, after it: its corrections applied
    and its excluded documents left out. An overlay entry of an audited split that names no
    document of that split here is refused (follow-up 191: a typo'd or stale id would otherwise
    correct or exclude nothing, unseen); entries of other splits are outside this audit."""
    rows = [row for split in splits for row in read_rows(split, snapshot)]
    if overlay is None:
        return [audit_document(row) for row in rows]
    _check_overlay_ids(overlay, splits, {row.id for row in rows})
    excluded = {e.id for e in overlay.exclusions}
    corrections: dict[str, list[Correction]] = {}
    for c in overlay.corrections:
        corrections.setdefault(c.id, []).append(c)
    return [
        audit_document(row, corrections.get(row.id, ())) for row in rows if row.id not in excluded
    ]


def _check_overlay_ids(overlay: Overlay, splits: Sequence[str], ids: set[str]) -> None:
    """AuditRefused if an exclusion or correction of one of `splits` names no document in
    `ids` (the labels read from the snapshot)."""
    prefixes = tuple(f"cord-v2-{split}-" for split in splits)
    entries = [("exclusion", e.id) for e in overlay.exclusions] + [
        (f"correction of {c.path}", c.id) for c in overlay.corrections
    ]
    unmatched = sorted(
        f"{kind} for {entry_id}"
        for kind, entry_id in entries
        if entry_id.startswith(prefixes) and entry_id not in ids
    )
    if unmatched:
        raise AuditRefused(
            f"overlay {overlay.version}: entries that match no audited document"
            f" ({', '.join(splits)} in this snapshot): {'; '.join(unmatched)}"
        )


def _excluded(snapshot: Path, splits: Sequence[str], overlay: Overlay) -> list[str]:
    """The overlay's excluded documents among these splits' labels."""
    excluded = {e.id for e in overlay.exclusions}
    return sorted(r.id for s in splits for r in read_rows(s, snapshot) if r.id in excluded)


def parameters() -> dict[str, Any]:
    return {
        "exact_tolerance": str(EXACT_TOLERANCE),
        "rounding_units": list(ROUNDING_UNITS),
        "unmapped_paths": sorted(
            [f"sub_total.{k}" for k in SUB_TOTAL_UNMAPPED]
            + [f"total.{k}" for k in TOTAL_UNMAPPED]
            + ["void_menu.price", "void_total", "menu.discountprice", "menu.sub.price"]
            + ["menu.itemsubtotal"]
        ),
    }


def run_audit(
    snapshot: Path | None = None,
    splits: Sequence[str] = SPLITS,
    *,
    now: datetime | None = None,
    git: GitState = git_snapshot,
    hash_parquet: bool = True,
    apply_overlay: bool = False,
    overlay: Overlay | None = None,
) -> dict[str, Any]:
    """The complete audit record. Refuses before reading labels when git can't name the commit.
    With `apply_overlay`, the labels after the overlay (`overlay`, default the committed one)."""
    snapshot = snapshot if snapshot is not None else snapshot_dir()
    if snapshot.name != REVISION:
        raise AuditRefused(f"the snapshot folder must be named {REVISION}, got {snapshot}")
    unknown = sorted(set(splits) - set(SPLITS))
    if unknown or not splits:
        raise AuditRefused(f"splits must be among {SPLITS}, got {list(splits)}")
    sha, dirty, tree = unpack_git(git())
    if sha == "unknown":
        raise AuditRefused("git could not name the commit: an audit record must carry its SHA")
    started = now or datetime.now(UTC)
    overlay = overlay or load_overlay()
    documents = audit_documents(snapshot, splits, overlay if apply_overlay else None)
    overlay_block: dict[str, Any] = {
        "version": overlay.version,
        "sha256": overlay.sha256(),
        "audited": overlay.audited,
        "applied": apply_overlay,
    }
    if apply_overlay:
        overlay_block["excluded"] = _excluded(snapshot, splits, overlay)
    attribution = (
        OVERLAY_ATTRIBUTION.format(revision=REVISION[:7], overlay=overlay.version)
        if apply_overlay
        else ATTRIBUTION.format(revision=REVISION[:7])
    )
    return {
        "record_format": RECORD_FORMAT,
        "run_id": new_run_id(started),
        "date": started.isoformat(),
        "purpose": (
            "label audit (S3.1): deterministic internal-consistency checks of the ground-truth "
            "labels; no model, no LLM judge, no image; not an accuracy result and not the blind "
            "audit of ADR 0016"
        ),
        "check_version": CHECK_VERSION,
        "pipeline_sha": sha,
        "working_tree_dirty": dirty,
        "working_tree": tree,  # follow-up 523 (`tree_state`); the flag keeps its old meaning
        "dataset": DATASET,
        "dataset_revision": REVISION,
        "splits": list(splits),
        "overlay": overlay_block,
        "mapping": {
            "schema_version": SCHEMA_VERSION,
            "normalisation_version": NORMALISATION_VERSION,
        },
        "parameters": parameters(),
        "inputs": _inputs(snapshot, splits, hash_parquet=hash_parquet),
        "fetch": _fetch_info(snapshot),
        "attribution": attribution,
        "summary": summarise(documents, splits),
        "exclusion_candidates": exclusion_candidates(documents),
        "documents": documents,
    }


def write_record(record: Mapping[str, Any], out_dir: Path = RUNS_DIR) -> Path:
    """`<run_id>.json` in `out_dir`; never overwrites a record."""
    path = out_dir / f"{record['run_id']}.json"
    out_dir.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(record, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return path


def load_record(path: Path) -> dict[str, Any]:
    record: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    if record.get("record_format") != RECORD_FORMAT:
        raise AuditRefused(f"{path.name}: not a {RECORD_FORMAT} record")
    return record


def verify(
    record: Mapping[str, Any], snapshot: Path | None = None, overlay: Overlay | None = None
) -> list[str]:
    """Re-run the record's checks on the snapshot; the parts that differ (empty when the same).

    Refuses a record of another check version (this code can't reproduce it) or one read from
    other label files than the snapshot's (their sha256 differ). A record made after the overlay
    (`overlay.applied`) is re-run after it (`overlay`, default the committed one), and refused if
    that overlay is not the record's (its sha256 differs)."""
    snapshot = snapshot if snapshot is not None else snapshot_dir()
    if record.get("check_version") != CHECK_VERSION:
        raise AuditRefused(
            f"{record.get('run_id')}: check version {record.get('check_version')!r}, the code's "
            f"is {CHECK_VERSION}: not reproducible here"
        )
    splits = record["splits"]
    for split in splits:
        recorded = record["inputs"][split]["labels_sha256"]
        if _sha256_file(snapshot / split / LABELS_FILE) != recorded:
            raise AuditRefused(f"{record['run_id']}: the {split} labels differ from the snapshot's")
    applied = record["overlay"].get("applied") is True
    if applied:
        overlay = overlay or load_overlay()
        if overlay.sha256() != record["overlay"]["sha256"]:
            raise AuditRefused(
                f"{record['run_id']}: made after overlay {record['overlay']['version']} with"
                f" sha256 {record['overlay']['sha256'][:12]}, the overlay here is"
                f" {overlay.version} {overlay.sha256()[:12]}: not reproducible here"
            )
    documents = audit_documents(snapshot, splits, overlay if applied else None)
    differ = []
    if documents != record["documents"]:
        differ.append("documents")
    if summarise(documents, splits) != record["summary"]:
        differ.append("summary")
    if exclusion_candidates(documents) != record["exclusion_candidates"]:
        differ.append("exclusion_candidates")
    if parameters() != record["parameters"]:
        differ.append("parameters")
    if (
        applied
        and overlay is not None
        and _excluded(snapshot, splits, overlay) != record["overlay"].get("excluded")
    ):
        differ.append("overlay.excluded")
    return differ


def summary_lines(record: Mapping[str, Any]) -> list[str]:
    s = record["summary"]
    dirty = ", working tree dirty" if record["working_tree_dirty"] else ""
    overlay = record["overlay"]
    labels = (
        f"labels after overlay {overlay['version']} ({len(overlay.get('excluded', []))} excluded)"
        if overlay.get("applied") is True
        else "labels as released"
    )
    lines = [
        f"{record['run_id']} ({record['check_version']}; CORD v2 {record['dataset_revision'][:7]}, "
        f"{labels}; commit {record['pipeline_sha']}{dirty})"
    ]
    for split in record["splits"]:
        with_class = s["documents_with_findings"][split]
        classes = ", ".join(f"{cls} {with_class[cls]}" for cls in CLASSES)
        lines.append(
            f"{split}: {s['documents'][split]} documents; with a finding: {with_class['any']} "
            f"({classes}); exclusion candidates {s['exclusion_candidates'][split]}"
        )
    lines.append("not the blind audit of ADR 0016: numbers stay 'labels unaudited'")
    return lines


def relative(path: Path) -> str:
    try:
        return path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return str(path)


# --- CLI (`python -m intake_evals audit-labels`, wired in __main__) ------------------------------


def _cli(args: argparse.Namespace) -> int:
    from intake_evals import label_exclusions

    try:
        snapshot = Path(args.snapshot) if args.snapshot else snapshot_dir()
        if args.verify:
            record = load_record(Path(args.verify))
            differ = verify(record, snapshot)
            if differ:
                print(f"{record['run_id']}: re-run findings DIFFER ({', '.join(differ)})")
                return 1
            print(f"{record['run_id']}: re-run findings equal the recorded findings")
            return 0
        if bool(args.exclusions_out) != bool(args.exclusions_version):
            raise AuditRefused("--exclusions-out and --exclusions-version go together")
        if args.overlay and args.exclusions_out:
            # The list keys on the labels as released (`label_exclusions`).
            raise AuditRefused("--exclusions-out reads the labels as released: not with --overlay")
        record = run_audit(
            snapshot,
            args.splits,
            hash_parquet=not args.no_parquet_hash,
            apply_overlay=args.overlay,
        )
        path = write_record(record, Path(args.out_dir))
        print(f"wrote {relative(path)}")
        print("\n".join(summary_lines(record)))
        if args.exclusions_out:
            exclusions = label_exclusions.from_record(record, args.exclusions_version)
            written = label_exclusions.write(exclusions, Path(args.exclusions_out))
            print(
                f"wrote {relative(written)} ({len(exclusions.entries)} entries; opt-in, off by "
                "default)"
            )
    except (AuditRefused, label_exclusions.LabelExclusionError, OSError) as exc:
        print(f"audit-labels: refused: {exc}", file=sys.stderr)
        return 2
    return 0


def add_command(sub: Any) -> None:
    """Register `audit-labels` on the CLI's subparsers."""
    audit = sub.add_parser(
        "audit-labels", help="deterministic label audit of CORD v2 (docs/evals/label-audit.md)"
    )
    audit.add_argument("--snapshot", help=f"the unpacked snapshot (default ${ENV_CORD_DIR})")
    audit.add_argument("--splits", nargs="+", default=list(SPLITS), choices=SPLITS)
    audit.add_argument("--out-dir", default=str(RUNS_DIR))
    audit.add_argument(
        "--no-parquet-hash",
        action="store_true",
        help="record the parquet sha256 as null instead of hashing the files on disk",
    )
    audit.add_argument("--exclusions-out", help="also write the exclusion list for this record")
    audit.add_argument("--exclusions-version", help='its version, e.g. "v1"')
    audit.add_argument(
        "--overlay",
        action="store_true",
        help="audit the labels after the label overlay (corrections applied, exclusions left out)",
    )
    audit.add_argument("--verify", metavar="RECORD", help="re-run a record's checks and compare")
    audit.set_defaults(func=_cli)
