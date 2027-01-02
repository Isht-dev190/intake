"""Rules `receipt-rules-v6`: the Markdown export read unescaped on a checked layout (follow-up
368), rounding for a fractional quantity (46) and `near_label` (47). Every text and amount here
is synthetic; no number is a result."""

import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any
from uuid import UUID

import psycopg
import pytest

from intake_api import baseline
from intake_api.queue import JobInfo
from intake_api.rules import (
    Layout,
    check,
    label_kinds,
    line_amount_ok,
    markdown_plain,
    near_label,
    price_step,
)
from intake_api.stages import Outcome, StageRunner
from intake_schemas.receipt import LineItem, Receipt
from tests.conftest import TENANT_A
from tests.test_extract import ExtractRunner, extract_for  # noqa: F401 (fixtures)
from tests.test_parse import (  # noqa: F401 (fixtures)
    FakeParser,
    NewUpload,
    _ok,
    _reply,
    new_upload,
    runner_for,
)
from tests.test_queue import _doc
from tests.test_validate import _results, _run, validator  # noqa: F401 (fixtures)


def _status(verdict: Any, rule: str) -> list[str]:
    return [r.status for r in verdict.rules if r.rule == rule]


# -- 368: Docling's Markdown escapes ------------------------------------------------------------


@pytest.mark.parametrize(
    ("export", "plain"),
    [
        (r"FISH \_CHIPS", "FISH _CHIPS"),
        ("FISH &amp; CHIPS &lt;2&gt;", "FISH & CHIPS <2>"),
        ("&amp;lt;", "&lt;"),  # one pass: the document printed "&lt;"
        ("&amp;#52;.50", "&#52;.50"),  # printed as such; never read as "4.50"
        ("&#52;.50 &quot; &nbsp;", "&#52;.50 &quot; &nbsp;"),  # Docling makes none of these
        (r"A\\_B", r"A\_B"),
        ("TOTAL 4.50", "TOTAL 4.50"),
    ],
)
def test_markdown_plain_undoes_exactly_doclings_escapes(export: str, plain: str) -> None:
    assert markdown_plain(export) == plain


def _checked(*visible: str, hidden: str = "") -> Layout:
    return Layout("\n".join(visible), hidden, checked=True)


AMP = Receipt(line_items=[LineItem(name="FISH & CHIPS", price="4.50")], total="4.50")
UNDERSCORE = Receipt(line_items=[LineItem(name="FISH_CHIPS", price="4.50")], total="4.50")


@pytest.mark.parametrize(
    ("receipt", "export", "line"),
    [
        (AMP, "FISH &amp; CHIPS 4.50\n\nTOTAL 4.50", "FISH & CHIPS 4.50"),
        (UNDERSCORE, "FISH\\_CHIPS 4.50\n\nTOTAL 4.50", "FISH_CHIPS 4.50"),
    ],
)
def test_an_honest_value_with_an_escaped_character_is_trusted(
    receipt: Receipt, export: str, line: str
) -> None:
    """Under v5 the name was ungrounded (`&`) or found only in the export (`\\_`): review."""
    verdict = check(receipt, export, layout=_checked(line, "TOTAL 4.50"))
    assert verdict.decision == "accepted", verdict.rules
    assert verdict.fields["line_items[0].name"] == "trusted"


def test_a_printed_entity_is_not_read_as_the_character_it_names() -> None:
    """A person sees "FISH &amp; CHIPS" printed; Docling exports it as `&amp;amp;`."""
    export = "FISH &amp;amp; CHIPS 4.50\n\nTOTAL 4.50"
    verdict = check(AMP, export, layout=_checked("FISH &amp; CHIPS 4.50", "TOTAL 4.50"))
    assert verdict.decision == "needs_review"
    assert verdict.fields["line_items[0].name"] == "untrusted"


def test_the_unescape_cannot_ground_a_value_found_only_in_hidden_text() -> None:
    export = "FISH CHIPS 4.50\n\nFISH\\_CHIPS 4.50\n\nTOTAL 4.50"
    layout = _checked("FISH CHIPS 4.50", "TOTAL 4.50", hidden="FISH_CHIPS 4.50")
    verdict = check(UNDERSCORE, export, layout=layout)
    assert verdict.decision == "needs_review"
    assert verdict.fields["line_items[0].name"] == "untrusted"
    details = [r.detail for r in verdict.rules if r.rule == "grounded_visibly"]
    assert details == ["found only in text a person can't see"]


def test_the_layout_is_never_unescaped() -> None:
    """A Docling export that left `&amp;` alone (a code item, say) unescapes to `&`, but the
    visible line a person reads still says `&amp;`: the value is not trusted."""
    export = "FISH &amp; CHIPS 4.50\n\nTOTAL 4.50"
    verdict = check(AMP, export, layout=_checked("FISH &amp; CHIPS 4.50", "TOTAL 4.50"))
    assert verdict.fields["line_items[0].name"] == "untrusted"
    assert _status(verdict, "grounded_visibly") == ["fail"]


def test_a_value_copied_with_the_escape_is_not_trusted() -> None:
    copied = Receipt(line_items=[LineItem(name="FISH\\_CHIPS", price="4.50")], total="4.50")
    export = "FISH\\_CHIPS 4.50\n\nTOTAL 4.50"
    verdict = check(copied, export, layout=_checked("FISH_CHIPS 4.50", "TOTAL 4.50"))
    assert verdict.fields["line_items[0].name"] == "untrusted"


@pytest.mark.parametrize(
    "layout", [None, Layout("FISH & CHIPS 4.50\nTOTAL 4.50", "x", checked=False)]
)
def test_text_without_a_checked_layout_is_read_as_it_is(layout: Layout | None) -> None:
    """Image OCR text and layouts from parsers before `+child.5` are not the Markdown export (or
    not known to be): an `&amp;` in them is what was read, so nothing is unescaped (as v5)."""
    verdict = check(AMP, "FISH &amp; CHIPS 4.50\nTOTAL 4.50", layout=layout)
    assert verdict.fields["line_items[0].name"] == "untrusted"
    name = [r.status for r in verdict.rules if r.fields == ("line_items[0].name",)]
    assert name == ["fail"]  # `grounded`: not in the text as read


# -- 46: rounding on a fractional quantity ------------------------------------------------------


@pytest.mark.parametrize(
    ("printed", "step"),
    [("8.75", 1), ("8,7", 10), ("8.750", 100), ("875", 100), ("Rp 8.333", 100), ("x", None)],
)
def test_the_step_of_a_printed_price(printed: str, step: int | None) -> None:
    assert price_step(printed) == step


@pytest.mark.parametrize(
    ("quantity", "unit", "price", "ok"),
    [
        ("1.235", "4.99", "6.16", True),  # 6.16265 rounded
        ("1.235", "4.99", "6.17", True),  # rounded up
        ("1.235", "4.99", "6.15", False),  # more than one step off
        ("1.235", "4.99", "6.18", False),
        ("0.3333", "25.000", "8.333", True),  # 8332.5 rupiah, whole rupiah printed
        ("0.3333", "25.000", "8.332", True),
        ("0.3333", "25.000", "8.335", False),
        ("0.35", "25.000", "8.750", True),  # exact
        ("2", "4.99", "9.98", True),
        ("2", "4.99", "9.97", False),  # a whole quantity stays exact
        ("2", "4.99", "9.99", False),
        ("1.0", "4.99", "5.00", False),  # 1.0 is a whole quantity
        ("1.5", "-2.00", "-3.00", True),
        ("1.5", "3.33", "4.99", True),
        ("1.5", "3.33", "5.01", False),
    ],
)
def test_line_amount_allows_rounding_only_for_a_fractional_quantity(
    quantity: str, unit: str, price: str, ok: bool
) -> None:
    item = LineItem(name="APPLES", quantity=quantity, unit_price=unit, price=price)
    receipt = Receipt(line_items=[item], total=price)
    text = f"APPLES {quantity} x {unit} {price}\nTOTAL {price}"
    verdict = check(receipt, text)
    assert _status(verdict, "line_amount") == ["pass" if ok else "fail"]
    assert (verdict.decision == "accepted") is ok


def test_line_amount_is_not_applicable_when_a_part_does_not_read() -> None:
    assert line_amount_ok(Decimal("1.5"), 100, None, None) is None
    assert line_amount_ok(None, 100, 150, 1) is None


# -- 47: a summary amount near its label --------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "kinds"),
    [
        ("total 13.42", {"total"}),
        ("grand total 13.42", {"total"}),
        ("sub total 12.20", {"subtotal"}),
        ("subtotal 12.20", {"subtotal"}),
        ("total qty 3", {"count"}),
        ("total bayar 50.000", {"total"}),
        ("tunai 100.000", {"cash"}),
        ("total incl. ppn 55.000", {"total"}),
        ("pb1 5.000", {"tax"}),
        ("service tax 1.000", {"service_charge", "tax"}),
        ("total discount 5.000", {"discount", "total"}),
        ("kembali 45.000", {"change"}),
        ("nasi goreng 25.000", set()),
    ],
)
def test_label_kinds(line: str, kinds: set[str]) -> None:
    assert label_kinds(line) == kinds


@pytest.mark.parametrize(
    ("lines", "found"),
    [
        (["total 13.42"], True),
        (["total:", "13.42"], True),  # Docling splits the label from its amount
        (["| total | 13.42 |"], True),
        (["subtotal 13.42", "total 14.00"], False),
        (["total 14.00", "13.42"], False),  # the label line has its own amount
        (["total", "cash 13.42"], False),  # the next line is another field's
        (["13.42", "total"], False),
        (["nasi 13.42"], False),
    ],
)
def test_near_label(lines: list[str], found: bool) -> None:
    assert near_label("13.42", "total", lines) is found


ITEMS = [{"name": "FLAT WHITE", "quantity": "2", "unit_price": "4.50", "price": "9.00"}]


def test_a_total_taken_from_the_subtotal_line_goes_to_review() -> None:
    """The model leaves the tax out and reads the subtotal as the total: every sum checks, so
    under v5 this was accepted with the wrong total."""
    text = "FLAT WHITE 2 x 4.50 9.00\nSUBTOTAL 9.00\nTAX 0.90\nTOTAL 9.90"
    wrong = Receipt.model_validate({"line_items": ITEMS, "subtotal": "9.00", "total": "9.00"})
    verdict = check(wrong, text)
    assert _status(verdict, "sums_to_total") == ["pass"]
    assert _status(verdict, "near_label") == ["fail"]
    assert verdict.fields["total"] == "untrusted"
    assert verdict.fields["subtotal"] == "trusted"  # its arithmetic passed
    assert verdict.decision == "needs_review"

    right = Receipt.model_validate(
        {"line_items": ITEMS, "subtotal": "9.00", "tax": "0.90", "total": "9.90"}
    )
    verdict = check(right, text)
    assert verdict.decision == "accepted", verdict.rules
    # Only the total: subtotal and tax are passed by arithmetic.
    assert [r.fields for r in verdict.rules if r.rule == "near_label"] == [("total",)]


def test_a_total_with_no_label_anywhere_goes_to_review() -> None:
    receipt = Receipt.model_validate({"total": "9.90"})
    assert check(receipt, "CORNER CAFE\n9.90").decision == "needs_review"
    assert check(receipt, "CORNER CAFE\nTOTAL 9.90").decision == "accepted"


def test_an_amount_no_arithmetic_checks_needs_its_label() -> None:
    """Tax under the "included in prices" reading rests on grounding alone: under v5 any
    printed amount passed as the tax."""
    text = "FLAT WHITE 2 x 4.50 9.00\nTOTAL 9.00\nTABLE 12 0.90\nPPN 0.82"
    taken = Receipt.model_validate({"line_items": ITEMS, "tax": "0.90", "total": "9.00"})
    verdict = check(taken, text)
    assert _status(verdict, "tax_included") == ["not_applicable"]
    assert verdict.fields["tax"] == "untrusted"
    assert verdict.decision == "needs_review"

    honest = Receipt.model_validate({"line_items": ITEMS, "tax": "0.82", "total": "9.00"})
    assert check(honest, text).decision == "accepted"


def test_cash_and_change_checked_by_arithmetic_skip_the_label_rule() -> None:
    text = "TEA 3.00\nTOTAL 3.00\nTUNAI 5.00\n2.00"  # "KEMBALI" lost to OCR
    receipt = Receipt.model_validate(
        {
            "line_items": [{"name": "TEA", "price": "3.00"}],
            "total": "3.00",
            "cash": "5.00",
            "change": "2.00",
        }
    )
    verdict = check(receipt, text)
    assert _status(verdict, "change_from_cash") == ["pass"]
    assert verdict.decision == "accepted", verdict.rules


@pytest.mark.parametrize(
    "text",
    [
        "NASI GORENG 2 x 25.000 50.000\nSUBTOTAL 50.000\nPB1 5.000\nTOTAL 55.000",
        "LATTE 4.50\nTotal:\n4.50",
        "| TEA | 3.00 |\n| TOTAL | 3.00 |\n| CASH | 5.00 |\n| CHANGE | 2.00 |",
        "TEA 3.00\nSubtotal 3.00\nService 0.30\nTotal 3.30\nTunai 5.00\nKembali 1.70",
    ],
)
def test_the_rules_baselines_summary_amounts_are_near_their_labels(text: str) -> None:
    """The baseline reads summary amounts by the same labels: what it reads passes."""
    receipt = baseline.extract_receipt(text)
    assert receipt.total is not None
    verdict = check(receipt, text)
    assert "fail" not in _status(verdict, "near_label"), verdict.rules


# -- through the validate stage, against Postgres -----------------------------------------------


async def _checked_pdf(
    new_upload: NewUpload,  # noqa: F811
    runner_for: Callable[[FakeParser], StageRunner],  # noqa: F811
    extract_for: ExtractRunner,  # noqa: F811
    export: str,
    lines: list[str],
    receipt: Receipt,
) -> UUID:
    body = _reply(pages=1)
    body["text"] = export
    body["pages"][0]["lines"] = [
        {"text": text, "bbox": [10, 20 + 20 * i, 200, 35 + 20 * i]} for i, text in enumerate(lines)
    ]
    body["pages"][0]["visibility_checked"] = True
    doc_id, _ = await new_upload()  # a PDF
    parse = runner_for(FakeParser(_ok(body)))
    assert await parse.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    runner, _ = extract_for(json.dumps(receipt.model_dump()))
    assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    return doc_id


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("printed", "decision", "name_state"),
    [
        ("FISH & CHIPS 4.50", "accepted", "trusted"),
        ("FISH &amp; CHIPS 4.50", "needs_review", "untrusted"),  # the entity is what is printed
    ],
)
async def test_validate_reads_a_checked_pdfs_export_unescaped(
    new_upload: NewUpload,  # noqa: F811
    runner_for: Callable[[FakeParser], StageRunner],  # noqa: F811
    extract_for: ExtractRunner,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    admin_sql: psycopg.Connection,
    printed: str,
    decision: str,
    name_state: str,
) -> None:
    export = printed.replace("&", "&amp;") + "\n\nTOTAL 4.50"  # as Docling escapes it
    doc_id = await _checked_pdf(
        new_upload, runner_for, extract_for, export, [printed, "TOTAL 4.50"], AMP
    )
    assert await _run(validator, doc_id) is Outcome.SUCCEEDED

    assert _doc(admin_sql, doc_id)[0] == decision
    [row] = _results(admin_sql, doc_id)
    assert row["verdict"]["version"] == "receipt-rules-v10"
    assert row["verdict"]["fields"]["line_items[0].name"] == name_state
    assert row["verdict"]["fields"]["total"] == "trusted"
    assert "CHIPS" not in json.dumps(row["verdict"])  # the verdict quotes no document text
