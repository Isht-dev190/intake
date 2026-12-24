"""D36 validation rules: pure functions, no database."""

from decimal import Decimal
from typing import Any

import pytest

from intake_api.rules import amount_minor, check, grounded, quantity_of
from intake_schemas.receipt import Receipt

TEXT = """CORNER CAFE
FLAT WHITE   2 x 4.50   9.00
CROISSANT    1 x 3.20   3.20
SUBTOTAL 12.20
TAX 1.22
TOTAL 13.42
CASH 20.00
CHANGE 6.58
"""


def _receipt(**changes: Any) -> Receipt:
    base: dict[str, Any] = {
        "line_items": [
            {"name": "FLAT WHITE", "quantity": "2", "unit_price": "4.50", "price": "9.00"},
            {"name": "CROISSANT", "quantity": "1", "unit_price": "3.20", "price": "3.20"},
        ],
        "subtotal": "12.20",
        "tax": "1.22",
        "service_charge": None,
        "discount": None,
        "total": "13.42",
        "cash": "20.00",
        "change": "6.58",
    }
    return Receipt.model_validate(base | changes)


def _status(verdict: Any, rule: str) -> list[str]:
    return [r.status for r in verdict.rules if r.rule == rule]


@pytest.mark.parametrize(
    ("printed", "minor"),
    [
        ("4.50", 450),
        ("4,50", 450),
        ("4.5", 450),
        ("12.000", 1_200_000),  # Indonesian thousands, as in CORD
        ("12,000", 1_200_000),
        ("1,234.56", 123_456),
        ("1.234,56", 123_456),
        ("Rp 12.000", 1_200_000),
        ("$4.50", 450),
        ("-1.00", -100),
        ("(1.00)", -100),
        ("12000", 1_200_000),
        ("0", 0),
    ],
)
def test_printed_amounts_read_in_minor_units(printed: str, minor: int) -> None:
    assert amount_minor(printed) == minor


@pytest.mark.parametrize("printed", [None, "", "free", "4.50.1", "12,34,5", "1.2.3", "--"])
def test_text_that_is_not_an_amount_reads_as_none(printed: str | None) -> None:
    assert amount_minor(printed) is None


@pytest.mark.parametrize(
    ("printed", "value"),
    [("2", Decimal(2)), ("2x", Decimal(2)), ("x 2", Decimal(2)), ("1,5 kg", Decimal("1.5"))],
)
def test_quantities(printed: str, value: Decimal) -> None:
    assert quantity_of(printed) == value


def test_quantity_with_two_numbers_is_not_read() -> None:
    assert quantity_of("2 x 3") is None


def test_a_consistent_grounded_receipt_is_accepted() -> None:
    verdict = check(_receipt(), TEXT)
    assert verdict.decision == "accepted", verdict.rules
    assert {r.status for r in verdict.rules} == {"pass"}
    assert verdict.fields["total"] == "trusted"
    assert verdict.fields["service_charge"] == "absent"


def test_a_value_not_in_the_parsed_text_is_untrusted() -> None:
    """The OCR read '7./0'; a model that 'corrects' it to 7.70 has not copied the receipt."""
    verdict = check(_receipt(), TEXT.replace("13.42", "13./2"))
    assert verdict.decision == "needs_review"
    assert verdict.fields["total"] == "untrusted"
    assert "fail" in _status(verdict, "grounded")


def test_grounding_ignores_case_and_spacing_only() -> None:
    assert check(_receipt(), TEXT.lower().replace("   ", " ")).decision == "accepted"


def test_a_line_whose_amounts_dont_multiply_is_untrusted() -> None:
    text = TEXT.replace("9.00", "8.00")
    items = _receipt().model_dump()["line_items"]
    items[0]["price"] = "8.00"
    verdict = check(_receipt(line_items=items, subtotal="11.20"), text.replace("12.20", "11.20"))
    assert _status(verdict, "line_amount")[0] == "fail"
    assert verdict.fields["line_items[0].price"] == "untrusted"
    assert verdict.decision == "needs_review"


def test_items_that_dont_sum_to_the_subtotal_fail() -> None:
    verdict = check(_receipt(subtotal="12.00"), TEXT.replace("12.20", "12.00"))
    assert _status(verdict, "items_sum_to_subtotal") == ["fail"]
    assert verdict.decision == "needs_review"


def test_tax_included_in_prices_is_accepted() -> None:
    text = TEXT.replace("TOTAL 13.42", "TOTAL 12.20").replace("CHANGE 6.58", "CHANGE 7.80")
    verdict = check(_receipt(total="12.20", change="7.80"), text)
    assert _status(verdict, "subtotal_to_total") == ["pass"]
    assert verdict.decision == "accepted"


def test_a_total_that_matches_neither_reading_fails() -> None:
    text = TEXT.replace("13.42", "14.00").replace("6.58", "6.00")
    verdict = check(_receipt(total="14.00", change="6.00"), text)
    assert _status(verdict, "subtotal_to_total") == ["fail"]
    assert verdict.fields["total"] == "untrusted"


def test_wrong_change_fails() -> None:
    verdict = check(_receipt(change="6.00"), TEXT + "6.00")
    assert _status(verdict, "change_from_cash") == ["fail"]


def test_no_total_is_never_accepted() -> None:
    verdict = check(_receipt(total=None, cash=None, change=None), TEXT)
    assert verdict.decision == "needs_review"
    assert _status(verdict, "total_present") == ["fail"]


def test_an_unreadable_amount_makes_rules_not_applicable_not_passing() -> None:
    items = _receipt().model_dump()["line_items"]
    items[0]["price"] = "nine"
    verdict = check(_receipt(line_items=items), TEXT + " nine")
    assert _status(verdict, "line_amount")[0] == "not_applicable"
    assert _status(verdict, "items_sum_to_subtotal") == ["not_applicable"]
    # Nothing failed and everything is grounded, so this one is accepted; the arithmetic that
    # could have caught a misread simply didn't apply.
    assert verdict.decision == "accepted"


def test_indonesian_receipt_with_thousands_separators() -> None:
    text = "NASI GORENG 2 x 25.000 50.000\nSUBTOTAL 50.000\nPB1 5.000\nTOTAL 55.000"
    receipt = Receipt.model_validate(
        {
            "line_items": [
                {"name": "NASI GORENG", "quantity": "2", "unit_price": "25.000", "price": "50.000"}
            ],
            "subtotal": "50.000",
            "tax": "5.000",
            "total": "55.000",
        }
    )
    verdict = check(receipt, text)
    assert verdict.decision == "accepted", verdict.rules


def test_the_verdict_is_plain_json() -> None:
    import json

    out = check(_receipt(), TEXT).as_json()
    assert json.loads(json.dumps(out)) == out
    assert out["version"] == "receipt-rules-v1"


@pytest.mark.parametrize(
    ("value", "text", "found"),
    [
        ("4.50", "total 4.50", True),
        ("4.50", "total 14.50", False),
        ("4.50", "total 4.500", False),
        ("1", "qty 12", False),
        ("1", "qty 1 x", True),
        ("flat white", "flat white 4.50", True),
        ("Rp 12.000", "rp 12.000", True),
    ],
)
def test_grounding_matches_whole_tokens_only(value: str, text: str, found: bool) -> None:
    assert grounded(value, text) is found
