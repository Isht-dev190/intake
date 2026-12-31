"""Rules `receipt-rules-v9` (schema receipt-v3): add-on lines under an item are grounded like
item values, and the items' sum may count their prices, charged on top of the item (as CORD v2
dev prints them: dev-0071 "Dum Dum Thai Coffee 19.000" + "Ice 1.000" = subtotal 20.000) or
already in it. Since `receipt-rules-v10` such a receipt goes to review for the priced add-on
(`add_on_priced`), with every other check still run. Every text and amount here is synthetic; no
number is a result. Pure: no database."""

from typing import Any

import pytest

from intake_api import rules
from intake_api.rules import RULES_VERSION, check
from intake_schemas.receipt import Receipt

ON_TOP = """DUM DUM CAFE
Dum Dum Thai Coffee 1 19.000
  Ice 1 1.000
Roti Bakar 1 5.000
SUBTOTAL 25.000
TOTAL 25.000
CASH 50.000
CHANGE 25.000
"""

ADD_ON_PATHS = ("line_items[0].add_ons[0].name", "line_items[0].add_ons[0].quantity")
ADD_ON_PRICE = "line_items[0].add_ons[0].price"


def _receipt(add_on_price: str | None = "1.000", **changes: Any) -> Receipt:
    base: dict[str, Any] = {
        "line_items": [
            {
                "name": "Dum Dum Thai Coffee",
                "quantity": "1",
                "unit_price": None,
                "price": "19.000",
                "add_ons": [{"name": "Ice", "quantity": "1", "price": add_on_price}],
            },
            {"name": "Roti Bakar", "quantity": "1", "unit_price": None, "price": "5.000"},
        ],
        "subtotal": "25.000",
        "total": "25.000",
        "cash": "50.000",
        "change": "25.000",
    }
    return Receipt.model_validate(base | changes)


def _rule(verdict: rules.Verdict, name: str) -> list[rules.RuleResult]:
    return [r for r in verdict.rules if r.rule == name]


def test_the_rules_version_is_v10() -> None:
    assert RULES_VERSION == "receipt-rules-v10"


def _only_the_price_check_fails(verdict: rules.Verdict) -> bool:
    """Every other rule passes, as under v9, which accepted it; `add_on_priced` (v10) reviews it."""
    failed = [(r.rule, r.fields) for r in verdict.rules if r.status == "fail"]
    return verdict.decision == "needs_review" and failed == [("add_on_priced", (ADD_ON_PRICE,))]


def test_add_on_charged_on_top_of_its_item_passes_every_sum() -> None:
    verdict = check(_receipt(), ON_TOP)
    assert _only_the_price_check_fails(verdict)
    [sums] = _rule(verdict, "items_sum_to_subtotal")
    assert sums.status == "pass" and ADD_ON_PRICE in sums.fields
    assert [p for p, state in verdict.fields.items() if state == "untrusted"] == [ADD_ON_PRICE]
    for path in (*ADD_ON_PATHS, ADD_ON_PRICE):
        assert [
            r.status for r in verdict.rules if r.fields == (path,) and r.rule == "grounded"
        ] == ["pass"]


def test_add_on_price_already_in_the_item_price_passes_every_sum() -> None:
    text = ON_TOP.replace("SUBTOTAL 25.000", "SUBTOTAL 24.000").replace(
        "TOTAL 25.000\nCASH 50.000\nCHANGE 25.000", "TOTAL 24.000\nCASH 50.000\nCHANGE 26.000"
    )
    receipt = _receipt(subtotal="24.000", total="24.000", change="26.000")
    verdict = check(receipt, text)
    assert _only_the_price_check_fails(verdict)
    [sums] = _rule(verdict, "items_sum_to_subtotal")
    assert sums.status == "pass" and ADD_ON_PRICE not in sums.fields


def test_add_on_price_not_on_the_page_goes_to_review() -> None:
    """Negative: an add-on price found nowhere in the parsed text is untrusted, as an item's."""
    verdict = check(_receipt(add_on_price="2.000"), ON_TOP)
    assert verdict.decision == "needs_review"
    assert verdict.fields[ADD_ON_PRICE] == "untrusted"
    assert [r.status for r in _rule(verdict, "grounded") if r.fields == (ADD_ON_PRICE,)] == ["fail"]


def test_add_on_name_not_on_the_page_goes_to_review() -> None:
    receipt = _receipt()
    data = receipt.model_dump(mode="json")
    data["line_items"][0]["add_ons"][0]["name"] = "Extra Shot"
    verdict = check(Receipt.model_validate(data), ON_TOP)
    assert verdict.decision == "needs_review"
    assert verdict.fields["line_items[0].add_ons[0].name"] == "untrusted"


def test_a_sum_neither_reading_gives_marks_the_add_on_price_untrusted() -> None:
    """Negative: the subtotal is neither the items alone (24.000) nor with the add-on (25.000)."""
    text = ON_TOP.replace("SUBTOTAL 25.000", "SUBTOTAL 26.000")
    verdict = check(_receipt(subtotal="26.000"), text)
    assert verdict.decision == "needs_review"
    [sums] = _rule(verdict, "items_sum_to_subtotal")
    assert sums.status == "fail" and ADD_ON_PRICE in sums.fields
    assert verdict.fields[ADD_ON_PRICE] == "untrusted"


def test_without_a_subtotal_the_total_may_count_the_add_ons() -> None:
    text = ON_TOP.replace("SUBTOTAL 25.000\n", "")
    verdict = check(_receipt(subtotal=None), text)
    assert _only_the_price_check_fails(verdict)
    [sums] = _rule(verdict, "sums_to_total")
    assert sums.status == "pass" and ADD_ON_PRICE in sums.fields


def test_without_a_subtotal_a_total_neither_reading_gives_fails() -> None:
    """Negative: without a subtotal, a total off both readings fails, add-on price included."""
    text = ON_TOP.replace("SUBTOTAL 25.000\n", "").replace("TOTAL 25.000", "TOTAL 27.000")
    receipt = _receipt(subtotal=None, total="27.000", change="23.000")
    verdict = check(receipt, text.replace("CHANGE 25.000", "CHANGE 23.000"))
    [sums] = _rule(verdict, "sums_to_total")
    assert sums.status == "fail" and ADD_ON_PRICE in sums.fields
    assert verdict.decision == "needs_review"


def test_an_unreadable_add_on_price_fails_amount_readable() -> None:
    text = ON_TOP.replace("Ice 1 1.000", "Ice 1 1.0O0")
    verdict = check(_receipt(add_on_price="1.0O0"), text)
    assert [r.status for r in _rule(verdict, "amount_readable") if r.fields == (ADD_ON_PRICE,)] == [
        "fail"
    ]
    assert verdict.decision == "needs_review"


def test_unpriced_and_zero_priced_add_ons_keep_the_items_arithmetic() -> None:
    for price, line in ((None, "  Ice 1"), ("0", "  Ice 1 0")):
        text = ON_TOP.replace("  Ice 1 1.000", line).replace("25.000", "24.000")
        text = text.replace("CHANGE 24.000", "CHANGE 26.000")
        receipt = _receipt(add_on_price=price, subtotal="24.000", total="24.000", change="26.000")
        verdict = check(receipt, text)
        assert verdict.decision == "accepted", price
        [sums] = _rule(verdict, "items_sum_to_subtotal")
        assert ADD_ON_PRICE not in sums.fields


def test_add_on_price_grounds_with_ocr_tolerance_in_image_modes() -> None:
    text = ON_TOP.replace("Ice 1 1.000", "Ice 1 1.O00")
    verdict = check(_receipt(), text, ocr_image=True)
    [grounding] = [r for r in _rule(verdict, "grounded") if r.fields == (ADD_ON_PRICE,)]
    assert grounding.status == "pass" and grounding.detail == rules.OCR_TOLERANT
    exact = check(_receipt(), text)
    assert exact.fields[ADD_ON_PRICE] == "untrusted"


def test_add_on_priced_names_the_add_on_by_number_never_by_its_text() -> None:
    """One result per priced add-on. The detail holds no document text: a planted name would
    otherwise reach the reviewer as the system's own words."""
    data = _receipt().model_dump(mode="json")
    data["line_items"][1]["add_ons"] = [
        {"name": "Ice", "quantity": None, "price": None},
        {"name": "Ice", "quantity": None, "price": "-1.000"},
    ]
    verdict = check(Receipt.model_validate(data), ON_TOP)
    found = _rule(verdict, "add_on_priced")
    assert [(r.status, r.fields) for r in found] == [
        ("fail", (ADD_ON_PRICE,)),
        ("fail", ("line_items[1].add_ons[1].price",)),
    ]
    assert [
        r.detail.split(" has a price")[0].removeprefix("in the extraction, ") for r in found
    ] == [
        "line 1, add-on 1",
        "line 2, add-on 2",
    ]
    assert not any("Ice" in r.detail or "1.000" in r.detail for r in found)


@pytest.mark.parametrize(
    "price",
    [
        "1.50",
        "Rp 1.50",
        "(1.50)",
        "-0.01",
        "0.001",
        "$1",
        "0 RIBU LIMA",
        "0 \u4e94\u5341",
        "FREE 0 5",
    ],
)
def test_a_price_other_than_plain_zeros_is_never_accepted(price: str) -> None:
    """The words after a 0 too, which `amount_minor` drops: a price that isn't plainly zero fails
    `add_on_priced`, or `amount_readable` when it doesn't read as an amount at all."""
    verdict = check(_receipt(add_on_price=price), ON_TOP.replace("Ice 1 1.000", f"Ice 1 {price}"))
    failed = {r.rule for r in verdict.rules if r.status == "fail" and r.fields == (ADD_ON_PRICE,)}
    assert failed & {"add_on_priced", "amount_readable"}
    assert verdict.decision == "needs_review"


@pytest.mark.parametrize(
    "price", [None, "0", "0.00", "Rp 0", "RM0.00", "-0", "(0)", "0,-", "0 IDR"]
)
def test_a_zero_price_is_not_a_priced_add_on(price: str | None) -> None:
    verdict = check(_receipt(add_on_price=price), ON_TOP)
    assert _rule(verdict, "add_on_priced") == []
