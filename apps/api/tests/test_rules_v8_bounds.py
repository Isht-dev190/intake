"""Rules `receipt-rules-v8`, wave 19 review: the shared-line search (`rules._segments`) is bounded
in time on untrusted text, and an amount joined to a label by punctuation ends a kind's text, as
grounding reads it. Every text and amount here is synthetic; no number is a result, and the time
bounds are generous ceilings, not measurements. Pure: no database."""

import re
import time

import pytest

from intake_api import rules
from intake_api.rules import MAX_LINE_LABELS, check, near_label
from intake_schemas.receipt import Receipt

# A line of labels with no amount between them, about 30,000 characters (the text-mode cap): the
# search slice by slice took seconds at a few hundred labels and grew with the cube of their count.
LABELS_LINE = "subtotal " + " ".join(["total"] * 4998)
CEILING_S = 1.0


def _elapsed(call: object) -> float:
    start = time.perf_counter()
    assert callable(call)
    call()
    return time.perf_counter() - start


@pytest.mark.parametrize("ocr", [False, True])
def test_a_long_line_of_labels_returns_quickly_and_places_nothing(ocr: bool) -> None:
    assert len(LABELS_LINE) > 29_990
    assert rules.label_kinds(LABELS_LINE) == {"subtotal", "total"}
    found: list[bool] = []
    took = _elapsed(lambda: found.append(near_label("9.99", "total", [LABELS_LINE], ocr=ocr)))
    assert found == [False]
    assert took < CEILING_S, took


@pytest.mark.parametrize("ocr", [False, True])
@pytest.mark.parametrize(
    "line",
    [
        LABELS_LINE,
        ("total 1.00 subtotal 2.00 " * 1300)[:30_000],
        ("t0tal 4O,0O0 subt0ta1 " * 1500)[:30_000],
        ("sub total total cash total bayar tax " * 900)[:30_000],
    ],
)
def test_the_search_itself_is_not_cubic_past_the_label_bound(
    monkeypatch: pytest.MonkeyPatch, line: str, ocr: bool
) -> None:
    """With the label bound lifted, the search alone still returns quickly on such lines."""
    monkeypatch.setattr(rules, "MAX_LINE_LABELS", 10**9)
    took = _elapsed(lambda: near_label("9.99", "total", [line], ocr=ocr))
    assert took < CEILING_S, took


@pytest.mark.parametrize("ocr_image", [False, True])
def test_check_on_a_long_line_of_labels_returns_quickly(ocr_image: bool) -> None:
    """Through `check`, as the validate worker runs it: the total grounds, so its label is
    checked on the long line."""
    receipt = Receipt.model_validate({"total": "9.99"})
    text = LABELS_LINE + " 9.99"
    verdicts = []
    took = _elapsed(lambda: verdicts.append(check(receipt, text, ocr_image=ocr_image)))
    near = [r.status for r in verdicts[0].rules if r.rule == "near_label"]
    assert near == ["fail"]
    assert verdicts[0].decision == "needs_review"
    assert took < CEILING_S, took


def test_a_line_past_the_label_bound_places_nothing() -> None:
    """Negative: one label start past `MAX_LINE_LABELS` and the line places no kind (fails
    closed); at the bound it reads as before."""

    def line(taxes: int) -> str:
        return "SUBTOTAL 7.75 " + "TAX " * taxes + "TOTAL 8.37"

    at_bound = line(MAX_LINE_LABELS - 2)  # subtotal, the taxes and total: MAX_LINE_LABELS starts
    assert near_label("8.37", "total", [at_bound]) is True
    assert near_label("7.75", "subtotal", [at_bound]) is True
    past = line(MAX_LINE_LABELS - 1)
    assert near_label("8.37", "total", [past]) is False
    assert near_label("7.75", "subtotal", [past]) is False


@pytest.mark.parametrize(
    "line",
    [
        "SUBTOTAL:7.75 TAX:0.62 TOTAL:8.37",
        "SUBTOTAL 7.75, TAX 0.62, TOTAL 8.37",
        "SUBTOTAL 7.75; TAX 0.62; TOTAL 8.37",
        "SUBTOTAL=7.75 TAX=0.62 TOTAL=8.37",
        "SUBTOTAL: 7.75, TAX: 0.62; TOTAL= 8.37",
        "| SUBTOTAL | 7.75 | TAX | 0.62 | TOTAL | 8.37 |",
    ],
)
def test_an_amount_joined_by_punctuation_ends_a_kinds_text(line: str) -> None:
    """Negative (wave 19 review): an amount beside ":", ",", ";" or "=" is an amount, so a
    subtotal or a tax taken from the total (or the tax) is not placed; each kind's own amount
    still is."""
    assert near_label("8.37", "subtotal", [line]) is False
    assert near_label("0.62", "subtotal", [line]) is False
    assert near_label("8.37", "tax", [line]) is False
    assert near_label("7.75", "tax", [line]) is False
    assert near_label("0.62", "total", [line]) is False
    assert near_label("7.75", "total", [line]) is False
    assert near_label("7.75", "subtotal", [line]) is True
    assert near_label("0.62", "tax", [line]) is True
    assert near_label("8.37", "total", [line]) is True


@pytest.mark.parametrize(
    "line", ["PPN=0.76 SUBTOTAL=8.37 TOTAL=8.37", "PPN 0.76, SUBTOTAL 8.37, TOTAL 8.37"]
)
def test_a_tax_taken_from_the_total_beside_punctuation_goes_to_review(line: str) -> None:
    """Negative, through `check`: prices include the tax, so no arithmetic passes it
    (`tax_included`) and only its label places it; "=0.76" and "0.76," were no amount to the
    search, so the tax's text ran on to the total's amount."""
    wrong = Receipt.model_validate({"subtotal": "8.37", "tax": "8.37", "total": "8.37"})
    verdict = check(wrong, line)
    assert [r.status for r in verdict.rules if r.rule == "tax_included"] == ["not_applicable"]
    assert verdict.fields["tax"] == "untrusted", verdict.rules
    assert verdict.decision == "needs_review"

    right = Receipt.model_validate({"subtotal": "8.37", "tax": "0.76", "total": "8.37"})
    verdict = check(right, line)
    assert verdict.fields["tax"] == "trusted", verdict.rules
    assert verdict.decision == "accepted", verdict.rules


def test_an_ocr_amount_joined_by_punctuation_places_its_own_kind_only() -> None:
    line = ["SUBT0TAL:40,0O0;T0TAL=40,1S0"]
    assert near_label("40.000", "subtotal", line, ocr=True) is True
    assert near_label("40.150", "total", line, ocr=True) is True
    assert near_label("40.150", "subtotal", line, ocr=True) is False
    assert near_label("40.000", "total", line, ocr=True) is False


def test_a_cash_label_before_a_total_ends_the_subtotals_text() -> None:
    """Negative (wave 19 fixer): a cash label is "right after a total" only after one; a total
    later on the line made every earlier cash label read so, and the cash amount placed the
    subtotal."""
    line = ["SUBTOTAL 7.75 CASH 10.00 TOTAL 8.37"]
    assert near_label("10.00", "subtotal", line) is False
    assert near_label("7.75", "subtotal", line) is True
    assert near_label("8.37", "total", line) is True
    # "Total Bayar" and "TOTAL: CASH" are still the total to pay
    assert near_label("10.00", "total", ["SUBTOTAL 9.00 TOTAL: CASH 10.00"]) is True


def _label_reads_per_word(line: str) -> list[str]:
    """`rules._label_reads` as first written (a substitution per word), for comparison."""
    reads = [line]
    words = rules._WORD_WITH_LETTER_AND_DIGIT.findall(line)
    if words:
        for table in (rules._OCR_LETTERS_L, rules._OCR_LETTERS_I):
            read = line
            for word in words:
                read = re.sub(rf"\b{re.escape(word)}\b", word.translate(table), read)
            reads.append(read)
    return reads


@pytest.mark.parametrize(
    "line",
    [
        "subt0ta1 40,0o0 t0tal 40,1s0",
        "t0tal t0tal 5ub total su8 total",
        "total2 t0tal2 1o 0o0 a1b2c3",
        "no digits in words here 12.50",
        "",
    ],
)
def test_the_one_pass_label_reads_match_the_per_word_reads(line: str) -> None:
    assert rules._label_reads(line) == _label_reads_per_word(line)
