"""Rules `receipt-rules-v8` (follow-up 610): a line that names a subtotal or an item count and a
whole-word total of its own labels the total too, placed only by the text after its own label.
A checked PDF layout can give "SUBTOTAL 7.75 TAX 0.62 TOTAL 8.37" as one visible line; under v7
that line labelled no total and an honest receipt went to review. Every text and amount here is
synthetic; no number is a result. Pure: no database."""

import pytest

from intake_api import rules
from intake_api.rules import RULES_VERSION, Layout, check, label_kinds, near_label
from intake_schemas.receipt import Receipt
from tests.test_fault_drill import drill as fd

ONE_LINE = "DRILL CAFE #001 LATTE 4.50 MUFFIN 3.25 SUBTOTAL 7.75 TAX 0.62 TOTAL 8.37"
ITEMS = [
    {"name": "LATTE", "quantity": None, "unit_price": None, "price": "4.50"},
    {"name": "MUFFIN", "quantity": None, "unit_price": None, "price": "3.25"},
]


def _statuses(verdict: rules.Verdict, rule: str) -> list[str]:
    return [r.status for r in verdict.rules if r.rule == rule]


def test_the_rules_version_is_current() -> None:
    assert RULES_VERSION == "receipt-rules-v10"


@pytest.mark.parametrize(
    ("line", "kinds"),
    [
        ("subtotal 7.75 tax 0.62 total 8.37", {"subtotal", "tax", "total"}),
        ("sub total 7.75 grand total 8.37", {"subtotal", "total"}),
        ("total qty 3 total 8.37", {"count", "total"}),
        ("qty total 3 jumlah 8.37", {"count", "total"}),
        # Negative: "SUBTOTAL" holds no total label, nor do "Sub Total", "Sub-Total", "Total Qty"
        ("subtotal 7.75", {"subtotal"}),
        ("sub total 7.75", {"subtotal"}),
        ("sub-total 7.75", {"subtotal"}),
        ("total qty 3", {"count"}),
        ("subtotal 7.75 subtotals 8.37", {"subtotal"}),
        ("subtotal 7.75 totals 8.37", {"subtotal"}),  # "totals" is not the word "total"
    ],
)
def test_a_line_with_a_subtotal_labels_a_total_of_its_own(line: str, kinds: set[str]) -> None:
    assert label_kinds(line) == kinds


@pytest.mark.parametrize(
    ("value", "lines", "found"),
    [
        ("8.37", [ONE_LINE], True),
        ("8.37", ["SUB TOTAL 7.75 TOTAL 8.37"], True),
        ("8.37", ["SUBTOTAL 7.75 TOTAL Rp 8.37 CASH 10.00"], True),
        ("8.37", ["SUBTOTAL 7.75 TOTAL BAYAR 8.37"], True),  # "bayar" is no label beside a total
        ("8.37", ["TOTAL QTY 2 TOTAL 8.37"], True),
        # Negative: the amount after SUBTOTAL, or any other label, never places the total
        ("7.75", [ONE_LINE], False),
        ("0.62", [ONE_LINE], False),
        ("4.50", [ONE_LINE], False),
        ("7.75", ["SUB TOTAL 7.75 TOTAL 8.37"], False),
        ("10.00", ["SUBTOTAL 7.75 TOTAL 8.37 CASH 10.00"], False),
        ("2", ["TOTAL QTY 2 TOTAL 8.37"], False),
        ("7.75", ["SUBTOTAL 7.75"], False),
        # Negative: on such a line the total's own text only, never the next line
        ("8.37", ["SUBTOTAL 7.75 TOTAL", "8.37"], False),
        ("8.37", ["SUBTOTAL TOTAL", "8.37"], False),
    ],
)
def test_a_total_beside_a_subtotal_is_placed_by_its_own_label(
    value: str, lines: list[str], found: bool
) -> None:
    assert near_label(value, "total", lines) is found


@pytest.mark.parametrize(
    ("value", "ocr", "found"),
    [
        ("40.150", True, True),
        ("40.150", False, False),  # exact reading: neither "T0TAL" nor "40,1S0" reads
        ("40.000", True, False),  # the subtotal's amount
    ],
)
def test_an_ocr_line_with_a_subtotal_places_the_total_by_its_own_label(
    value: str, ocr: bool, found: bool
) -> None:
    assert near_label(value, "total", ["SUBT0TAL 40,000 T0TAL 40,1S0"], ocr=ocr) is found


@pytest.mark.parametrize(
    ("value", "lines", "found"),
    [
        ("8.37", ["5UB TOTAL 7.75 TOTAL 8.37"], True),
        # Negative (review of wave 18): the exact reading has no subtotal label ("5ub"), so its
        # first "total" looked like a total label of its own; a reading that sees "sub total"
        # covers it, whichever reading found it
        ("7.75", ["5UB TOTAL 7.75 TOTAL 8.37"], False),
        ("7.75", ["5UB TOTAL 7.75"], False),
        ("7.75", ["5UB TOTAL 7.75", "TOTAL 8.37"], False),
    ],
)
def test_an_ocr_subtotal_label_in_any_reading_covers_its_total_word(
    value: str, lines: list[str], found: bool
) -> None:
    assert near_label(value, "total", lines, ocr=True) is found


def test_an_honest_receipt_with_subtotal_and_total_on_one_line_is_accepted() -> None:
    receipt = Receipt.model_validate(
        {"line_items": ITEMS, "subtotal": "7.75", "tax": "0.62", "total": "8.37"}
    )
    for layout in (None, Layout(visible=ONE_LINE, hidden="", checked=True)):
        verdict = check(receipt, ONE_LINE, layout=layout)
        assert verdict.decision == "accepted", verdict.rules
        assert "untrusted" not in verdict.fields.values()
        assert _statuses(verdict, "near_label") == ["pass"]


def test_a_total_taken_from_the_subtotal_on_one_line_still_goes_to_review() -> None:
    """Negative: the model leaves the tax out and reads the subtotal as the total. Every sum
    checks, and 7.75 is on a line that now labels the total, but not after its label."""
    wrong = Receipt.model_validate({"line_items": ITEMS, "subtotal": "7.75", "total": "7.75"})
    for layout in (None, Layout(visible=ONE_LINE, hidden="", checked=True)):
        verdict = check(wrong, ONE_LINE, layout=layout)
        assert _statuses(verdict, "sums_to_total") == ["pass"]
        assert _statuses(verdict, "near_label") == ["fail"]
        assert verdict.fields["total"] == "untrusted"
        assert verdict.decision == "needs_review"


def test_the_drills_subtotal_receipt_is_accepted_on_one_visible_line() -> None:
    """The fault drill's `subtotal-review` receipt (scripts/fault_drill.py, follow-up 610), as
    the parser's layout groups it: under v7 it went to review; under v8 it is accepted, as it is
    with its lines apart."""
    receipt = Receipt.model_validate(fd.SUBTOTAL_RECEIPT)
    lines = ["DRILL CAFE #001", *fd.SUBTOTAL_RECEIPT_LINES]
    for joiner in (" ", "\n\n"):
        verdict = check(receipt, joiner.join(lines))
        assert verdict.decision == "accepted", verdict.rules
        assert verdict.fields["total"] == "trusted"
