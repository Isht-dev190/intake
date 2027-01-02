"""`receipt-rules-v6` `near_label` never reads hidden text (wave 13 review, Medium): with a
layout that is checked or holds hidden text, the label rule reads only the layout's visible
lines, so a hidden "TOTAL 50.00" line can't vouch for a total taken from the subtotal line.
Every text and amount here is synthetic; no number is a result."""

from typing import Any

import pytest

from intake_api.rules import Layout, check
from intake_schemas.receipt import Receipt

VISIBLE = ("Coffee 50.00", "SUBTOTAL 50.00", "TAX 5.00", "TOTAL 55.00")
# The model read the subtotal line's amount as the total and left the tax out.
WRONG_LINE = Receipt(subtotal="50.00", total="50.00")


def _status(verdict: Any, rule: str) -> list[str]:
    return [r.status for r in verdict.rules if r.rule == rule]


def _text(*lines: str) -> str:
    return "\n".join(lines)


def test_without_the_hidden_line_the_wrong_line_total_goes_to_review() -> None:
    """The control: the total's only label line says 55.00."""
    layout = Layout(_text(*VISIBLE), "", checked=True)
    verdict = check(WRONG_LINE, _text(*VISIBLE), layout=layout)
    assert verdict.decision == "needs_review"
    assert _status(verdict, "near_label") == ["fail"]


@pytest.mark.parametrize("checked", [True, False])
def test_a_hidden_total_line_never_places_the_total(checked: bool) -> None:
    """The reproduction: the parsed text (Docling's export) holds the hidden line too. Before the
    fix the label rule read the parsed text and passed, so the receipt was accepted; the value
    is also visible (on the subtotal line), so `grounded_visibly` doesn't flag it."""
    hidden = "TOTAL 50.00"
    layout = Layout(_text(*VISIBLE), hidden, checked=checked)
    verdict = check(WRONG_LINE, _text(*VISIBLE, hidden), layout=layout)
    assert verdict.decision == "needs_review"
    assert _status(verdict, "near_label") == ["fail"]
    assert verdict.fields["total"] == "untrusted"
    assert "fail" not in _status(verdict, "grounded_visibly")


def test_a_visible_label_line_still_places_the_total() -> None:
    """Negative of the above: the right total on a visible TOTAL line passes as before."""
    right = Receipt(subtotal="50.00", tax="5.00", total="55.00")
    layout = Layout(_text(*VISIBLE), "TOTAL 50.00", checked=True)
    verdict = check(right, _text(*VISIBLE, "TOTAL 50.00"), layout=layout)
    assert verdict.decision == "accepted", verdict.rules
    assert "fail" not in _status(verdict, "near_label")


def test_without_a_layout_the_parsed_text_is_read() -> None:
    """Images have no layout: the label rule reads the parsed text's lines."""
    right = Receipt(subtotal="50.00", tax="5.00", total="55.00")
    assert check(right, _text(*VISIBLE)).decision == "accepted"
