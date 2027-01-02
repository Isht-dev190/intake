"""Section 5.1 work that needs no model call (follow-ups 86 and 89).

- Follow-up 89: every receipt value is bounded in length and holds no control or invisible
  format character (`intake_schemas.receipt`), so neither a receiver nor the review UI gets an
  unbounded string, a terminal escape or a bidi override; lookalike amounts don't read as a
  number (`rules.amount_minor`), and parsed text with bidi controls goes to review.
- Follow-up 86: for a PDF, a value found only in text a person can't see (off the page, or too
  small to read) is untrusted (`validate.layout_of`, the `grounded_visibly` rule).
"""

import json
from collections.abc import Callable
from typing import Any
from uuid import UUID

import psycopg
import pytest
from pydantic import ValidationError

from intake_api.deliver import _receipt_json
from intake_api.queue import JobInfo, PermanentError
from intake_api.rules import Layout, amount_minor, check
from intake_api.stages import Outcome, StageRunner
from intake_api.validate import MIN_VISIBLE_HEIGHT_PT, layout_of
from intake_schemas.receipt import (
    MAX_NAME_CHARS,
    MAX_VALUE_CHARS,
    LineItem,
    Receipt,
    plain_text,
    receipt_json_schema,
)
from tests.conftest import TENANT_A
from tests.test_extract import (  # noqa: F401 (fixtures)
    GOOD,
    ExtractRunner,
    _extractions,
    extract_for,
)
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

# -- follow-up 89: bounded, plain-text values ------------------------------------------------


def test_a_value_at_its_bound_passes_and_one_over_is_refused() -> None:
    assert LineItem(name="N" * MAX_NAME_CHARS).name == "N" * MAX_NAME_CHARS
    assert Receipt(total="9" * MAX_VALUE_CHARS).total == "9" * MAX_VALUE_CHARS
    with pytest.raises(ValidationError, match="longer than"):
        LineItem(name="N" * (MAX_NAME_CHARS + 1))
    for field in ("quantity", "unit_price", "price"):
        with pytest.raises(ValidationError, match="longer than"):
            LineItem.model_validate({field: "9" * (MAX_VALUE_CHARS + 1)})
    with pytest.raises(ValidationError, match="longer than"):
        Receipt(total="9" * (MAX_VALUE_CHARS + 1))


def test_the_bounds_do_not_change_the_schema_sent_to_models() -> None:
    """The bounds are validation only: the emitted schema (and so the prompt hash) is as before."""
    emitted = json.dumps(receipt_json_schema())
    assert "maxLength" not in emitted and "pattern" not in emitted


@pytest.mark.parametrize(
    ("printed", "kept"),
    [
        ("CAFE\x1b[2J LATTE", "CAFE[2J LATTE"),  # a terminal escape loses its ESC
        ("LATTE\u202e", "LATTE"),  # right-to-left override
        ("NASI\u200bGORENG", "NASIGORENG"),  # zero-width space
        ("\ufeffTEA", "TEA"),  # byte order mark
        ("TEA\U000e0049\U000e0047\U000e004e", "TEA"),  # invisible tag characters
        ("NASI\nGORENG", "NASI GORENG"),  # a line break is a space, never a new CSV row
        ("NASI\r\nGORENG", "NASI  GORENG"),
        ("TEA\u2028MILK", "TEA MILK"),
        ("TEA\x85MILK", "TEA MILK"),
    ],
)
def test_controls_and_invisible_format_characters_are_taken_out(printed: str, kept: str) -> None:
    assert LineItem(name=printed).name == kept
    assert plain_text(printed) == kept


def test_joiners_and_ordinary_text_are_kept_as_printed() -> None:
    """Zero-width (non-)joiners are part of some scripts and emoji; formula-like and markup
    values are kept as printed too: receivers treat every value as data (docs/webhooks.md)."""
    for printed in ("\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645", "CHEF\u200d", "=SUM(A1)"):
        assert LineItem(name=printed).name == printed
    assert LineItem(name="<b>TEA</b>").name == "<b>TEA</b>"


def test_a_value_of_nothing_but_invisible_characters_is_absent() -> None:
    assert Receipt(total="\u200b\u202e\x1b").total is None


@pytest.mark.parametrize(
    "printed",
    [
        "1O0.00",  # letter O between digits: reads as 10.00 if the letter is dropped
        "S0.00",  # a lone S against the digits looks like 5
        "12.5O",
        "1\u09ea.00",  # Bengali four, which looks like an 8
        "\u0661\u0662.50",  # Arabic-Indic digits mixed in
        "12K",
        "1\u041e.00",  # Cyrillic O between digits
    ],
)
def test_a_lookalike_amount_is_unreadable(printed: str) -> None:
    assert amount_minor(printed) is None


@pytest.mark.parametrize(
    ("printed", "minor"),
    [("Rp12.000", 1_200_000), ("4.50USD", 450), ("RM4.50", 450), ("\uff11\uff12.50", 1250)],
)
def test_currency_marks_and_compatibility_digits_still_read(printed: str, minor: int) -> None:
    assert amount_minor(printed) == minor


def test_a_lookalike_total_goes_to_review_even_when_grounded() -> None:
    receipt = Receipt(total="1O.00")
    verdict = check(receipt, "TOTAL 1O.00")
    assert verdict.fields["total"] == "untrusted"
    assert verdict.decision == "needs_review"


def test_grounding_ignores_characters_a_person_cant_see() -> None:
    receipt = Receipt(line_items=[LineItem(name="NASIGORENG", price="25.000")], total="25.000")
    assert check(receipt, "NASI\u200bGORENG 25.000\nTOTAL 25.000").decision == "accepted"


def test_parsed_text_with_a_bidi_override_goes_to_review() -> None:
    receipt = Receipt(total="12.50")
    assert check(receipt, "TOTAL 12.50").decision == "accepted"
    # Shown to a person as "TOTAL 05.21" laid out right to left; grounding reads "12.50".
    verdict = check(receipt, "TOTAL \u202e12.50\u202c")
    assert [r.status for r in verdict.rules if r.rule == "bidi_controls"] == ["fail"]
    assert verdict.decision == "needs_review"


# -- follow-up 86: text a person can't see -------------------------------------------------


def test_a_value_found_only_in_hidden_text_is_untrusted() -> None:
    receipt = Receipt(total="4.50")
    text = "TOTAL 9.00\nTOTAL 4.50"
    assert check(receipt, text).decision == "accepted"  # v3 accepted this
    verdict = check(receipt, text, layout=Layout("TOTAL 9.00", "TOTAL 4.50"))
    assert verdict.fields["total"] == "untrusted"
    assert [r.status for r in verdict.rules if r.rule == "grounded_visibly"] == ["fail"]


def test_a_value_also_shown_visibly_stays_trusted() -> None:
    receipt = Receipt(total="4.50")
    layout = Layout("TOTAL 4.50", "TOTAL 4.50 PAID")
    verdict = check(receipt, "TOTAL 4.50\nTOTAL 4.50 PAID", layout=layout)
    assert verdict.decision == "accepted"
    assert not [r for r in verdict.rules if r.rule == "grounded_visibly"]


def _line(text: str, bbox: list[float]) -> dict[str, Any]:
    return {"text": text, "bbox": bbox}


def _layout_json(*lines: dict[str, Any]) -> bytes:
    page = {"page": 1, "width": 595.0, "height": 842.0, "lines": list(lines)}
    return json.dumps({"pages": [page]}).encode()


def test_layout_lines_off_the_page_or_too_small_are_hidden() -> None:
    tiny = MIN_VISIBLE_HEIGHT_PT / 2
    layout = layout_of(
        _layout_json(
            _line("CORNER CAFE", [10, 20, 120, 40]),
            _line("OFF RIGHT", [700, 20, 800, 40]),
            _line("OFF TOP", [10, -60, 120, -40]),
            _line("TINY", [10, 100, 120, 100 + tiny]),
            _line("EDGE", [-50, 20, 5, 40]),  # partly on the page: visible
        )
    )
    assert layout.visible.splitlines() == ["CORNER CAFE", "EDGE"]
    assert layout.hidden.splitlines() == ["OFF RIGHT", "OFF TOP", "TINY"]


@pytest.mark.parametrize(
    "data",
    [b"not json", b"{}", b'{"pages": [{"page": 1}]}', b'{"pages": "SECRET-MERCHANT-7731"}'],
)
def test_a_layout_that_does_not_parse_is_permanent_and_quotes_nothing(data: bytes) -> None:
    with pytest.raises(PermanentError, match="layout artefact") as caught:
        layout_of(data)
    assert "SECRET-MERCHANT" not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__context__ is None


async def _pdf_extracted(
    new_upload: NewUpload,  # noqa: F811
    runner_for: Callable[[FakeParser], StageRunner],  # noqa: F811
    extract_for: ExtractRunner,  # noqa: F811
    lines: list[dict[str, Any]],
) -> UUID:
    body = _reply(pages=1)
    body["text"] = "\n".join(line["text"] for line in lines)
    body["pages"][0]["lines"] = lines
    doc_id, _ = await new_upload()  # a PDF
    parse = runner_for(FakeParser(_ok(body)))
    assert await parse.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    runner, _ = extract_for(GOOD)  # the model reports the hidden amounts: 4.50
    assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    return doc_id


VISIBLE = [
    _line("CORNER CAFE", [10, 20, 120, 40]),
    _line("FLAT WHITE 1 9.00", [10, 50, 200, 65]),
    _line("TOTAL 9.00", [10, 70, 120, 85]),
]


@pytest.mark.anyio
async def test_a_pdf_value_grounded_only_by_hidden_text_goes_to_review(
    new_upload: NewUpload,  # noqa: F811
    runner_for: Callable[[FakeParser], StageRunner],  # noqa: F811
    extract_for: ExtractRunner,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """Under v3 this was accepted: every value is in the parsed text and the item adds up."""
    hidden = [
        _line("FLAT WHITE 1 4.50", [700, 50, 900, 65]),  # off the page
        _line("TOTAL 4.50", [10, 90, 120, 90.5]),  # half a point high
    ]
    doc_id = await _pdf_extracted(new_upload, runner_for, extract_for, VISIBLE + hidden)
    assert await _run(validator, doc_id) is Outcome.SUCCEEDED

    assert _doc(admin_sql, doc_id)[0] == "needs_review"
    [row] = _results(admin_sql, doc_id)
    fields = row["verdict"]["fields"]
    assert fields["total"] == fields["line_items[0].price"] == "untrusted"
    assert fields["line_items[0].name"] == "trusted"  # printed visibly too
    failed = {r["rule"] for r in row["verdict"]["rules"] if r["status"] == "fail"}
    assert failed >= {"grounded_visibly"}


@pytest.mark.anyio
async def test_the_same_pdf_with_its_amounts_visible_is_accepted(
    new_upload: NewUpload,  # noqa: F811
    runner_for: Callable[[FakeParser], StageRunner],  # noqa: F811
    extract_for: ExtractRunner,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    shown = [
        _line("CORNER CAFE", [10, 20, 120, 40]),
        _line("FLAT WHITE 1 4.50", [10, 50, 200, 65]),
        _line("TOTAL 4.50", [10, 70, 120, 85]),
    ]
    doc_id = await _pdf_extracted(new_upload, runner_for, extract_for, shown)
    assert await _run(validator, doc_id) is Outcome.SUCCEEDED
    assert _doc(admin_sql, doc_id)[0] == "accepted"


@pytest.mark.anyio
async def test_a_model_reply_over_the_length_bound_gets_the_repair_call(
    new_upload: NewUpload,  # noqa: F811
    runner_for: Callable[[FakeParser], StageRunner],  # noqa: F811
    extract_for: ExtractRunner,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    doc_id, _ = await new_upload()
    parse = runner_for(FakeParser(_ok(_reply(pages=1))))
    assert await parse.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    long_name = json.loads(GOOD)
    long_name["line_items"][0]["name"] = "N" * (MAX_NAME_CHARS * 20)
    runner, fake = extract_for(json.dumps(long_name), GOOD)
    assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    rows = _extractions(admin_sql, doc_id)
    assert [(r["outcome"], r["error_class"]) for r in rows] == [
        ("invalid", "SchemaValidation"),
        ("valid", None),
    ]
    assert len(fake.requests) == 2


# -- what receivers get (docs/webhooks.md) --------------------------------------------------


def test_a_webhook_receipt_is_plain_text_whatever_was_stored() -> None:
    """The deliver stage re-validates the stored receipt: a value stored before these rules
    (an escape, a bidi override) leaves as plain text; a value over its bound is not sent."""
    stored = json.loads(GOOD)
    stored["line_items"][0]["name"] = "FLAT\x1b[2J WHITE\u202e"
    sent = _receipt_json(stored)
    assert sent["line_items"][0]["name"] == "FLAT[2J WHITE"
    stored["line_items"][0]["name"] = "N" * (MAX_NAME_CHARS + 1)
    with pytest.raises(PermanentError, match="receipt schema"):
        _receipt_json(stored)
