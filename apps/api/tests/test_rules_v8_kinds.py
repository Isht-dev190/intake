"""Rules `receipt-rules-v8`, follow-up 701: on a line that names several kinds, every kind (not
only the total) is placed only by the text after its own labels, and "5ub total" is a subtotal
label in the exact reading. Every text and amount here is synthetic; no number is a result.
Pure: no database."""

import pytest

from intake_api.rules import check, label_kinds, near_label
from intake_schemas.receipt import Receipt

ONE_LINE = "SUBTOTAL 7.75 TAX 0.62 TOTAL 8.37"
ITEMS = [
    {"name": "LATTE", "quantity": None, "unit_price": None, "price": "4.50"},
    {"name": "MUFFIN", "quantity": None, "unit_price": None, "price": "3.25"},
]


@pytest.mark.parametrize(
    ("value", "kind", "lines", "found"),
    [
        ("7.75", "subtotal", [ONE_LINE], True),
        ("0.62", "tax", [ONE_LINE], True),
        ("8.37", "total", [ONE_LINE], True),
        ("0.62", "tax", ["TAX 0.62 TOTAL 8.37"], True),
        ("8.37", "total", ["TAX 0.62 TOTAL 8.37"], True),
        ("10.00", "cash", ["CASH 10.00 CHANGE 1.63"], True),
        ("1.63", "change", ["TUNAI 10.00 KEMBALI 1.63"], True),
        ("0.50", "service_charge", ["SUBTOTAL 7.75 SVC 0.50 TOTAL 8.25"], True),
        # Labels with no amount between read as one label for the amount after them
        ("1.000", "service_charge", ["SERVICE TAX 1.000"], True),
        ("1.000", "tax", ["SERVICE TAX 1.000"], True),
        ("1.00", "discount", ["TOTAL DISCOUNT 1.00"], True),
        # Negative (wave 18 review, 701): an amount after another kind's label never places one
        ("8.37", "subtotal", [ONE_LINE], False),
        ("0.62", "subtotal", [ONE_LINE], False),
        ("8.37", "tax", [ONE_LINE], False),
        ("7.75", "tax", [ONE_LINE], False),
        ("0.62", "total", ["TAX 0.62 TOTAL 8.37"], False),
        ("1.63", "cash", ["CASH 10.00 CHANGE 1.63"], False),
        ("10.00", "change", ["TUNAI 10.00 KEMBALI 1.63"], False),
        ("8.25", "service_charge", ["SUBTOTAL 7.75 SVC 0.50 TOTAL 8.25"], False),
        ("8.37", "subtotal", ["SUBTOTAL 7.75 TOTAL incl. PPN 8.37"], False),
        # Negative: on such a line, never an amount before its label or on the next line
        ("7.75", "subtotal", ["7.75 SUBTOTAL TAX 0.62"], False),
        ("7.75", "subtotal", ["SUBTOTAL TAX TOTAL", "7.75 0.62 8.37"], False),
        ("0.62", "tax", ["SUBTOTAL TAX TOTAL", "0.62"], False),
    ],
)
def test_each_kind_on_a_shared_line_is_placed_by_its_own_label(
    value: str, kind: str, lines: list[str], found: bool
) -> None:
    assert near_label(value, kind, lines) is found


@pytest.mark.parametrize(
    ("value", "kind", "found"),
    [
        ("40.000", "subtotal", True),
        ("40.150", "total", True),
        ("40.150", "subtotal", False),  # the total's amount
        ("40.000", "total", False),
    ],
)
def test_an_ocr_line_places_each_kind_by_its_own_label(value: str, kind: str, found: bool) -> None:
    assert near_label(value, kind, ["SUBT0TAL 40,0O0 T0TAL 40,1S0"], ocr=True) is found


def test_an_ocr_amount_ends_a_labels_segment() -> None:
    """Negative: "40,1S0" is an amount only to the OCR reading; it still ends the total's text,
    so the cash amount after it never places the total."""
    line = ["SUBT0TAL 40,0O0 T0TAL 40,1S0 CASH 50,0O0"]
    assert near_label("50.000", "total", line, ocr=True) is False
    assert near_label("40.150", "total", line, ocr=True) is True


def test_a_line_naming_one_kind_still_uses_the_next_line() -> None:
    assert near_label("7.75", "subtotal", ["SUBTOTAL:", "7.75"]) is True
    assert near_label("0.62", "tax", ["PB1 0.62"]) is True


@pytest.mark.parametrize(
    ("line", "kinds"),
    [
        ("5ub total 7.75", {"subtotal"}),
        ("su8 total 7.75", {"subtotal"}),
        ("5ub total 7.75 total 8.37", {"subtotal", "total"}),
        # Negative: no other word before "total" becomes a subtotal label
        ("pub total 7.75", {"total"}),
        ("5u total 7.75", {"total"}),
    ],
)
def test_ocr_digits_in_a_subtotal_word_are_a_subtotal_label(line: str, kinds: set[str]) -> None:
    assert label_kinds(line) == kinds


def test_a_total_taken_from_a_5ub_total_line_is_not_placed_without_ocr() -> None:
    """Negative (701): with OCR tolerance off, "5UB TOTAL 7.75" no longer labels a total."""
    assert near_label("7.75", "total", ["5UB TOTAL 7.75", "TOTAL 8.37"]) is False
    assert near_label("8.37", "total", ["5UB TOTAL 7.75", "TOTAL 8.37"]) is True
    assert near_label("7.75", "subtotal", ["5UB TOTAL 7.75", "TOTAL 8.37"]) is True


def test_a_tax_taken_from_the_total_on_one_line_goes_to_review() -> None:
    """Negative: prices include the tax, so the sums check without it and no arithmetic passes
    the tax (`tax_included`); under v8 as first written the total's amount on the same line
    placed it."""
    text = "SUBTOTAL 8.37 TOTAL 8.37 PPN 0.76"
    wrong = Receipt.model_validate({"subtotal": "8.37", "tax": "8.37", "total": "8.37"})
    verdict = check(wrong, text)
    assert [r.status for r in verdict.rules if r.rule == "tax_included"] == ["not_applicable"]
    assert verdict.fields["tax"] == "untrusted", verdict.rules
    assert verdict.decision == "needs_review"

    right = Receipt.model_validate({"subtotal": "8.37", "tax": "0.76", "total": "8.37"})
    verdict = check(right, text)
    assert verdict.fields["tax"] == "trusted", verdict.rules
    assert verdict.decision == "accepted", verdict.rules
