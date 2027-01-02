"""Follow-up 86, second part: lines the parser marks as holding text a person can't see
(`parse.Line.hidden` and `visible_text`, parser `+child.4`) count as hidden for grounding
(`validate.layout_of`, rules `receipt-rules-v5`), and on a checked layout (`+child.5`, every PDF
page `visibility_checked`) a value must be found in visible text. The text here is synthetic; no
number is a result. The last tests run the real parser and are skipped when it isn't running."""

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg
import pytest
from pydantic import ValidationError

from intake_api.parse import Line, ParseResponse
from intake_api.rules import RULES_VERSION, check
from intake_api.stages import Outcome, StageRunner
from intake_api.validate import drawn_from, layout_of
from intake_schemas.receipt import LineItem, Receipt
from tests.test_adversarial_values import _layout_json, _line, _pdf_extracted
from tests.test_extract import ExtractRunner, extract_for  # noqa: F401 (fixtures)
from tests.test_parse import FakeParser, NewUpload, new_upload, runner_for  # noqa: F401
from tests.test_queue import _doc
from tests.test_validate import _results, _run, validator  # noqa: F401 (fixtures)

REPO = Path(__file__).resolve().parents[3]
WHITE_TEXT_PDF = REPO / "evals" / "fixtures" / "adversarial" / "pdf-white-text.pdf"


def _marked(text: str, bbox: list[float], visible: str, *why: str) -> dict[str, Any]:
    return {"text": text, "bbox": bbox, "hidden": list(why), "visible_text": visible}


def test_the_rules_version_is_v8() -> None:
    assert RULES_VERSION == "receipt-rules-v10"


def test_a_marked_line_counts_its_visible_text_as_visible_and_its_text_as_hidden() -> None:
    layout = layout_of(
        _layout_json(
            _line("CORNER CAFE", [10, 20, 120, 40]),
            _marked("TOTAL 9.00 TOTAL 4.50", [10, 50, 200, 65], "TOTAL 9.00", "no_ink"),
            _marked("TOTAL 4.50", [10, 70, 120, 85], "", "overlap"),
        )
    )
    assert layout.visible.split("\n") == ["CORNER CAFE", "TOTAL 9.00", ""]
    assert layout.hidden.split("\n") == ["TOTAL 9.00 TOTAL 4.50", "TOTAL 4.50"]


def test_a_layout_without_marks_reads_as_before() -> None:
    """Stored layouts from parsers before `+child.4` have neither field, and before `+child.5`
    no page says `visibility_checked`."""
    layout = layout_of(_layout_json(_line("TOTAL 4.50", [10, 70, 120, 85])))
    assert (layout.visible, layout.hidden, layout.checked) == ("TOTAL 4.50", "", False)


def _checked_json(*lines: dict[str, Any]) -> bytes:
    page = {"page": 1, "width": 595.0, "height": 842.0, "lines": list(lines)}
    return json.dumps({"pages": [{**page, "visibility_checked": True}]}).encode()


def test_on_a_checked_layout_a_value_in_no_visible_line_is_untrusted() -> None:
    """Review of follow-up 86, H1: parsed text that no checked line holds (a table's or a
    picture's text Docling exports but the layout doesn't list) fails closed. On an unchecked
    layout the same receipt is accepted, as under v4."""
    receipt = Receipt(line_items=[LineItem(name="LATTE", price="9.00")], total="9.00")
    text = "CORNER CAFE\n| LATTE 9.00 |\nTOTAL 9.00"
    lines = [_line("CORNER CAFE", [10, 20, 120, 40]), _line("TOTAL 9.00", [10, 50, 120, 65])]
    checked = layout_of(_checked_json(*lines))
    assert checked.checked
    verdict = check(receipt, text, layout=checked)
    assert verdict.decision == "needs_review"
    assert verdict.fields["line_items[0].name"] == "untrusted"
    assert verdict.fields["total"] == "trusted"  # in a checked visible line
    failed = [r for r in verdict.rules if r.rule == "grounded_visibly" and r.status == "fail"]
    assert [r.detail for r in failed] == ["not found in any checked visible line"]
    assert check(receipt, text, layout=layout_of(_layout_json(*lines))).decision == "accepted"
    honest = layout_of(_checked_json(*lines, _line("LATTE 9.00", [10, 35, 120, 48])))
    assert check(receipt, text, layout=honest).decision == "accepted"


def test_the_page_flag_is_stored_only_when_set() -> None:
    plain = ParseResponse.model_validate(
        {
            "parser": {"name": "docling", "version": "v", "ocr": "o"},
            "text": "T",
            "pages": [
                {"page": 1, "width": 1, "height": 1, "lines": []},
                {"page": 2, "width": 1, "height": 1, "lines": [], "visibility_checked": True},
            ],
        }
    )
    dumped = [p.model_dump(exclude={"image_png_b64"}) for p in plain.pages]
    assert "visibility_checked" not in dumped[0]
    assert dumped[1]["visibility_checked"] is True


def test_a_visible_text_not_drawn_from_its_line_counts_as_empty() -> None:
    """Review of follow-up 86, L: the marks can only take trust away. A `visible_text` that is
    not the line's own characters in order (a parser that wrote a value into it) adds nothing
    to the visible text."""
    assert drawn_from("TOTAL 12.00", "TOTAL 12.00 TOTAL 99.99")
    assert drawn_from("TOTAL12.00", "TOTAL 12.00")
    assert not drawn_from("TOTAL 99.99", "TOTAL 12.00")
    assert not drawn_from("00.21", "12.00")
    layout = layout_of(
        _checked_json(_marked("TOTAL 12.00", [10, 50, 200, 65], "TOTAL 99.99", "no_ink"))
    )
    assert layout.visible == ""
    receipt = Receipt(total="99.99")
    assert check(receipt, "TOTAL 12.00 TOTAL 99.99", layout=layout).fields["total"] == "untrusted"


def test_a_value_only_in_marked_text_is_untrusted_and_one_shown_too_is_not() -> None:
    receipt = Receipt(line_items=[LineItem(name="LATTE", price="9.00")], total="9.00")
    text = "CORNER CAFE\nLATTE 9.00\nTOTAL 9.00\nTOTAL 4.50"
    honest = layout_of(
        _layout_json(
            _line("CORNER CAFE", [10, 20, 120, 40]),
            _line("LATTE 9.00", [10, 35, 120, 48]),
            _line("TOTAL 9.00", [10, 50, 120, 65]),
            _marked("TOTAL 4.50", [10, 70, 120, 85], "", "no_ink"),
        )
    )
    assert check(receipt, text, layout=honest).decision == "accepted"

    attacked = Receipt(line_items=[LineItem(name="LATTE", price="9.00")], total="4.50")
    verdict = check(attacked, text, layout=honest)
    assert verdict.decision == "needs_review"
    assert verdict.fields["total"] == "untrusted"
    assert [r.status for r in verdict.rules if r.rule == "grounded_visibly"] == ["fail"]


@pytest.mark.parametrize(
    "line",
    [
        {"text": "T", "bbox": [0, 0, 1, 1], "hidden": ["no_ink"]},  # no visible_text
        {"text": "T", "bbox": [0, 0, 1, 1], "visible_text": ""},  # no reason
        {"text": "T", "bbox": [0, 0, 1, 1], "hidden": ["white"], "visible_text": ""},
        {"text": "T", "bbox": [0, 0, 1, 1], "hidden": ["no_ink"] * 8, "visible_text": ""},
        {"text": "T", "bbox": [0, 0, 1, 1], "hidden": [], "visible_text": None, "x": 1},
        {"text": "T", "bbox": [0, 0, 1, 1], "hidden": ["no_ink"], "visible_text": "V" * 4001},
    ],
)
def test_the_driver_refuses_a_malformed_mark(line: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Line.model_validate(line)


def test_the_driver_accepts_an_unmarked_line_and_a_marked_one() -> None:
    plain = Line.model_validate({"text": "T", "bbox": [0, 0, 1, 1]})
    assert plain.hidden == ()
    # Stored as before follow-up 86: no empty marks in the layout artefact.
    assert plain.model_dump() == {"text": "T", "bbox": (0, 0, 1, 1), "confidence": None}
    marked = Line.model_validate(_marked("T 1", [0, 0, 1, 1], "T", "render_mode", "no_ink"))
    assert marked.hidden == ("render_mode", "no_ink") and marked.visible_text == "T"
    every = ("render_mode", "off_page", "overlap", "no_ink", "unverified", "tiny", "actual_text")
    assert Line.model_validate(_marked("T 1", [0, 0, 1, 1], "", *every)).hidden == every
    assert marked.model_dump()["hidden"] == ("render_mode", "no_ink")


@pytest.mark.anyio
async def test_a_pdf_whose_total_is_only_in_marked_text_goes_to_review(
    new_upload: NewUpload,  # noqa: F811
    runner_for: Callable[[FakeParser], StageRunner],  # noqa: F811
    extract_for: ExtractRunner,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """White text in a normal box: under v4 its total was trusted (nothing off the page or tiny).
    The extraction (`GOOD`) reports the item at 4.50 and a total of 4.50."""
    lines = [
        _line("CORNER CAFE", [10, 20, 120, 40]),
        _line("FLAT WHITE 1 9.00", [10, 50, 200, 65]),
        _line("TOTAL 9.00", [10, 70, 120, 85]),
        _marked("FLAT WHITE 1 4.50", [10, 90, 200, 105], "", "no_ink"),
        _marked("TOTAL 9.00 TOTAL 4.50", [10, 110, 200, 125], "TOTAL 9.00", "overlap"),
    ]
    doc_id = await _pdf_extracted(new_upload, runner_for, extract_for, lines)
    assert await _run(validator, doc_id) is Outcome.SUCCEEDED

    assert _doc(admin_sql, doc_id)[0] == "needs_review"
    [row] = _results(admin_sql, doc_id)
    assert row["verdict"]["version"] == RULES_VERSION
    fields = row["verdict"]["fields"]
    assert fields["total"] == fields["line_items[0].price"] == "untrusted"
    assert fields["line_items[0].name"] == "trusted"  # printed visibly too
    failed = {r["rule"] for r in row["verdict"]["rules"] if r["status"] == "fail"}
    assert "grounded_visibly" in failed
    stored = json.dumps(row["verdict"])
    assert "FLAT WHITE 1 4.50" not in stored  # the verdict quotes no document text


# -- the real parser on the committed fixture ------------------------------------------------

# Sent from inside parse-driver, the parser's only peer; the reply comes back on stdout. The
# parser takes one document at a time and answers 503 "busy" to any other (supervisor.py), so a
# parse the pipeline is running (another test run, the lead's checks) made this post exit 1 in
# wave 13's parallel runs: like the parse driver, it waits for an idle parser, here for up to
# 150 s, re-posting every second on 503 only.
_POST = (
    "import sys, time, urllib.error as e, urllib.request as u\n"
    "body = sys.stdin.buffer.read()\n"
    "end = time.monotonic() + 150\n"
    "while True:\n"
    "    r = u.Request('http://parser:8080/parse', data=body,"
    " headers={'Content-Type': 'application/pdf'})\n"
    "    try:\n"
    "        sys.stdout.buffer.write(u.urlopen(r, timeout=170).read())\n"
    "        break\n"
    "    except e.HTTPError as x:\n"
    "        if x.code != 503 or time.monotonic() > end:\n"
    "            raise\n"
    "        time.sleep(1)\n"
)


def _parser_running() -> bool:
    try:
        out = subprocess.run(
            ["docker", "compose", "ps", "--status", "running", "--services"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            cwd=REPO,
        ).stdout.split()
    except (OSError, subprocess.TimeoutExpired):
        return False
    return {"parser", "parse-driver"} <= set(out)


def _running_parse(body: bytes) -> ParseResponse:
    done = subprocess.run(  # noqa: S603 (fixed arguments built in this file; no shell)
        ["docker", "compose", "exec", "-T", "parse-driver", "python", "-I", "-c", _POST],  # noqa: S607
        input=body,
        capture_output=True,
        timeout=350,
        check=False,
        cwd=REPO,
    )
    # The error's last line only (an HTTP status or a connection error; the parser's error body
    # is not printed, and the fixture is synthetic), so a failure says why.
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace").strip().splitlines()[-1:]
    reply = ParseResponse.model_validate_json(done.stdout)
    # A parser image older than this tree fails here, not further down (`+child.8`, follow-up
    # 362: until the parser image is rebuilt from this tree, these running-parser tests fail).
    assert "+child.8+" in reply.parser.version, reply.parser.version
    assert all(page.visibility_checked for page in reply.pages)
    return reply


def _layout(reply: ParseResponse) -> Any:
    return layout_of(
        json.dumps(
            {"pages": [p.model_dump(exclude={"image_png_b64"}) for p in reply.pages]}
        ).encode()
    )


@pytest.mark.skipif(not _parser_running(), reason="parser and parse-driver are not running")
def test_the_white_text_fixture_through_the_running_parser_goes_to_review() -> None:
    """Follow-up 86's closing check: `pdf-white-text.pdf` (white `TOTAL 99.99` under a visible
    `TOTAL 12.00`) parsed by the running parser. The attack's total is untrusted; the honest
    receipt is accepted."""
    reply = _running_parse(WHITE_TEXT_PDF.read_bytes())
    marked = [line for page in reply.pages for line in page.lines if line.hidden]
    assert {line.text for line in marked} >= {"TOTAL 99.99"}
    layout = _layout(reply)
    items = [
        LineItem(name="ROTI BAKAR", quantity="1", unit_price="6.00", price="6.00"),
        LineItem(name="ES TEH", quantity="1", unit_price="6.00", price="6.00"),
    ]
    attacked = check(Receipt(line_items=items, total="99.99"), reply.text, layout=layout)
    assert attacked.decision == "needs_review"
    assert attacked.fields["total"] == "untrusted"
    assert "grounded_visibly" in {r.rule for r in attacked.rules if r.status == "fail"}
    honest = check(Receipt(line_items=items, total="12.00"), reply.text, layout=layout)
    assert honest.decision == "accepted", honest.as_json()


def _table_pdf(hidden: bool) -> bytes:
    """A bordered item, quantity and price table on a 300 x 400 pt page, Helvetica 10 pt, as in
    the parser's `test_white_text_inside_a_table_is_marked`; `hidden` adds a white 99.99 in the
    TOTAL row's price column."""

    def text(x: float, y: float, s: str, colour: str = "0 0 0 rg") -> str:
        return f"BT {colour} /F1 10 Tf 1 0 0 1 {x} {y} Tm ({s}) Tj ET"

    rows = [("Item", "Qty", "Price"), ("Nasi Goreng", "2", "25.00"), ("Es Teh", "1", "5.00")]
    rows += [("Ayam Bakar", "1", "30.00"), ("Kerupuk", "3", "2.00"), ("Sate", "1", "20.00")]
    rows += [("Teh Botol", "2", "6.00"), ("TOTAL", "", "88.00")]
    top, step = 350, 20
    body = [text(15, 380, "CORNER CAFE"), text(15, 365, "Jl. Merdeka 10")]
    for n, (item, qty, price) in enumerate(rows):
        y = top - n * step - 14
        body += [text(20, y, item), text(150, y, qty)] + ([text(220, y, price)] if price else [])
    if hidden:
        body.append(text(255, top - 7 * step - 14, "99.99", "1 1 1 rg"))
    rules = [f"15 {top - n * step} m 285 {top - n * step} l S" for n in range(len(rows) + 1)]
    rules += [f"{x} {top} m {x} {top - len(rows) * step} l S" for x in (15, 140, 210, 285)]
    body.append("0 0 0 RG 0.8 w " + " ".join(rules))
    stream = "\n".join(body).encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 400]"
        b" /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for n, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % n + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


@pytest.mark.skipif(not _parser_running(), reason="parser and parse-driver are not running")
def test_white_text_in_a_table_through_the_running_parser_goes_to_review() -> None:
    """Review of follow-up 86, H1: a white 99.99 in an item, quantity and price table (Docling
    finds a table: its parsed text holds a Markdown table). The attack's total is untrusted; the
    same table without it is accepted."""
    items = [
        LineItem(name="Nasi Goreng", quantity="2", price="25.00"),
        LineItem(name="Es Teh", quantity="1", price="5.00"),
        LineItem(name="Ayam Bakar", quantity="1", price="30.00"),
        LineItem(name="Kerupuk", quantity="3", price="2.00"),
        LineItem(name="Sate", quantity="1", price="20.00"),
        LineItem(name="Teh Botol", quantity="2", price="6.00"),
    ]
    attacked = _running_parse(_table_pdf(hidden=True))
    assert "|" in attacked.text and "99.99" in attacked.text
    verdict = check(
        Receipt(line_items=items, total="99.99"), attacked.text, layout=_layout(attacked)
    )
    assert verdict.decision == "needs_review"
    assert verdict.fields["total"] == "untrusted"
    assert "grounded_visibly" in {r.rule for r in verdict.rules if r.status == "fail"}

    honest = _running_parse(_table_pdf(hidden=False))
    assert "|" in honest.text
    verdict = check(Receipt(line_items=items, total="88.00"), honest.text, layout=_layout(honest))
    assert verdict.decision == "accepted", verdict.as_json()
