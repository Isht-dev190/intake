"""Rules `receipt-rules-v7`: OCR-tolerant grounding for image uploads read in image or hybrid mode
(follow-up 353). Every text here is synthetic OCR noise written for these tests (the kinds of
confusion Tesseract makes on receipt photos: O for 0, S for 5, l for 1, spaces inside numbers,
the other thousands separator); no dataset text is quoted and no number is a result."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy import insert

from intake_api import rules, worker
from intake_api.blobstore import UPLOADS, S3BlobStore, blob_key, sha256_hex
from intake_api.queue import JobInfo, enqueue
from intake_api.rules import (
    OCR_TOLERANT,
    RULES_VERSION,
    Layout,
    check,
    near_label,
    ocr_name_grounded,
)
from intake_api.schema import documents
from intake_api.stages import Outcome, StageRunner
from intake_api.tenancy import tenant_session
from intake_api.validate import ValidateStage, ocr_tolerant
from intake_schemas.receipt import Receipt
from tests.conftest import TENANT_A, SessionsFor, service_settings
from tests.test_extract import ExtractRunner, extract_for  # noqa: F401 (fixtures)
from tests.test_parse import (  # noqa: F401 (fixtures)
    PNG_MAGIC,
    FakeParser,
    NewUpload,
    _ok,
    _reply,
    new_upload,
    runner_for,
)
from tests.test_queue import NO_WAIT, _doc
from tests.test_validate import _results, _run, validator  # noqa: F401 (fixtures)

REPO = Path(__file__).resolve().parents[3]
ADVERSARIAL = REPO / "evals" / "fixtures" / "adversarial"

# A synthetic receipt photo's OCR: every value below is printed, but with OCR noise.
OCR_TEXT = """WARUNG CONTOH
JL. CONTOH NO. 7

2x ES TEH MANIS @5,000 10,0O0

NASI G0RENG SPESlAL 26 , S00

SUBT0TAL 36 500
PB1 3,6S0
TOTAL 40,1S0
CASH 50,000
KEMBALI 9.8S0
"""

TRUTH: dict[str, Any] = {
    "line_items": [
        {"name": "ES TEH MANIS", "quantity": "2", "unit_price": "5.000", "price": "10.000"},
        {"name": "NASI GORENG SPESIAL", "quantity": None, "unit_price": None, "price": "26.500"},
    ],
    "subtotal": "36.500",
    "tax": "3.650",
    "service_charge": None,
    "discount": None,
    "total": "40.150",
    "cash": "50.000",
    "change": "9.850",
}


def _receipt(**changes: Any) -> Receipt:
    return Receipt.model_validate({**TRUTH, **changes})


def _item(i: int, **changes: Any) -> Receipt:
    items = [dict(item) for item in TRUTH["line_items"]]
    items[i].update(changes)
    return _receipt(line_items=items)


def _grounded(verdict: rules.Verdict, path: str) -> rules.RuleResult:
    [result] = [r for r in verdict.rules if r.rule == "grounded" and r.fields == (path,)]
    return result


def _statuses(verdict: rules.Verdict, rule: str) -> list[str]:
    return [r.status for r in verdict.rules if r.rule == rule]


def test_the_rules_version_is_v8() -> None:
    assert RULES_VERSION == "receipt-rules-v10"


# -- honest OCR noise -------------------------------------------------------------------------


def test_an_honest_photo_receipt_is_accepted_with_ocr_tolerance() -> None:
    verdict = check(_receipt(), OCR_TEXT, ocr_image=True)
    assert verdict.decision == "accepted", [r for r in verdict.rules if r.status == "fail"]
    tolerant = {r.fields[0] for r in verdict.rules if r.detail == OCR_TOLERANT}
    assert tolerant == {
        "line_items[0].quantity",  # "2x"
        "line_items[0].unit_price",  # "@5,000"
        "line_items[0].price",  # "10,0O0"
        "line_items[1].name",  # "NASI G0RENG SPESlAL"
        "line_items[1].price",  # "26 , S00"
        "subtotal",  # "36 500"
        "tax",  # "3,6S0"
        "total",  # "40,1S0"
        "cash",  # "50,000" for "50.000"
        "change",  # "9.8S0"
    }
    assert _grounded(verdict, "line_items[0].name").detail == ""  # found exactly


def test_the_same_receipt_without_ocr_tolerance_goes_to_review() -> None:
    """Text mode, and every caller that doesn't say the text is an image's OCR, is as in v6."""
    verdict = check(_receipt(), OCR_TEXT)
    assert verdict.decision == "needs_review"
    assert not any(r.detail == OCR_TOLERANT for r in verdict.rules)
    assert _grounded(verdict, "total").status == "fail"


@pytest.mark.parametrize(
    ("printed", "value"),
    [
        ("TOTAL 4O,150", "40.150"),
        ("TOTAL 40 150", "40.150"),
        ("TOTAL 40, 150", "40.150"),
        ("TOTAL 40 ,150", "40,150"),
        ("TOTAL 40.150", "40,150"),  # the other thousands separator
        ("TOTAL 4,50", "4.50"),  # the other decimal mark
        ("TOTAL 40150", "40.150"),  # a thousands separator OCR dropped
        ("TOTAL 50", "50.00"),  # the same amount, printed without decimals
        ("TOTAL Rp40.1S0", "40.150"),
        ('TOTAL "40,150~', "40.150"),
        ("| TOTAL | 1l,500 |", "11.500"),
        ("TOTAL 1 2B0 000", "1.280.000"),
        ("DISKON (5.0O0)", "-5.000"),
    ],
)
def test_ocr_noise_on_an_amount_grounds_with_tolerance(printed: str, value: str) -> None:
    verdict = check(Receipt(total=value), printed, ocr_image=True)
    assert _grounded(verdict, "total").status == "pass"
    assert check(Receipt(total=value), printed).rules[1].status == "fail"  # v6 read


# -- what must still fail -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("printed", "value"),
    [
        ("TOTAL 40,1S0", "40.160"),  # one real digit off
        ("TOTAL 40,1S0", "40.100"),  # the confused letter read as another digit
        ("TOTAL 40,1S0", "41.150"),
        ("TOTAL 40,1S0", "4.015"),  # same digits, another amount
        ("TOTAL 40,1S0", "401.50"),
        ("TOTAL 40,1S0", "40.1500"),  # a digit added
        ("TOTAL 450", "4.50"),  # a dropped point is never read: 450 is not 4.50 (wave 14 review)
        ("TOTAL 450", "45.0"),
        ("TOTAL 450", "4.5"),
        ("TOTAL 40150", "401.50"),
        ("TOTAL 4.50", "45.00"),
        ("TOTAL SO.OOO", "50.000"),  # letters only: noise, not a number
        ("TOTAL 5O.OOO", "50.000"),  # more letters than half the digits
        ("TOTAL 4O,OSO", "40.050"),
        ("TOTAL BOOS", "8005"),
        ("TOTAL SOLD", "50.10"),  # a word is not a number
        ("TOTAL SOlD", "50.10"),
        ("TOTAL 4O,1S0", "40.150"),  # two letters for three real digits
        ("TOTAL 1 280,000", "1.280.000"),  # a space beside a comma, not before three digits
        ("1 26,500", "126.500"),  # a quantity and a price are two numbers
        ("11,700 11,700", "11.70011.700"),
        ("30.000 5 000", "305.000"),  # a space mixed with separators
        ("TOTAL 26\n500", "26.500"),  # a number never spans lines
        ("TOTAL 026.500", "26.500"),  # a leading zero
        ("TOTAL 40,1S0%", "40.150"),  # a percentage is not an amount
        ("TOTAL 40,150", "-40.150"),  # a negative value needs a negative print
        ("TEA (2)", "-2.00"),  # brackets round a quantity are not a sign
        ("TOTAL 1\u09ea.50", "18.50"),  # a digit from another script is no confusion
        ("TOTAL \uff14\uff10.\uff15\uff10", "40.51"),
    ],
)
def test_a_value_that_differs_beyond_ocr_noise_does_not_ground(printed: str, value: str) -> None:
    verdict = check(Receipt(total=value), printed, ocr_image=True)
    result = _grounded(verdict, "total")
    assert result.status == "fail" and verdict.decision == "needs_review", printed


@pytest.mark.parametrize(
    ("path", "wrong"),
    [
        ("total", "40.160"),
        ("cash", "60.000"),
        ("change", "9.860"),
        ("subtotal", "36.600"),
        ("tax", "3.660"),
    ],
)
def test_a_summary_amount_one_digit_off_is_untrusted(path: str, wrong: str) -> None:
    verdict = check(_receipt(**{path: wrong}), OCR_TEXT, ocr_image=True)
    assert _grounded(verdict, path).status == "fail"
    assert verdict.fields[path] == "untrusted" and verdict.decision == "needs_review"


@pytest.mark.parametrize(
    ("index", "field", "wrong"),
    [
        (0, "unit_price", "6.000"),
        (0, "price", "10.001"),
        (1, "price", "26.600"),
        (0, "quantity", "3"),
        (1, "name", "NASI GORENG SPESIAL 2"),
        (1, "name", "NASI KUNING SPESIAL"),
    ],
)
def test_a_line_item_value_one_real_character_off_is_untrusted(
    index: int, field: str, wrong: str
) -> None:
    verdict = check(_item(index, **{field: wrong}), OCR_TEXT, ocr_image=True)
    assert _grounded(verdict, f"line_items[{index}].{field}").status == "fail"
    assert verdict.decision == "needs_review"


def test_a_lookalike_value_still_fails_amount_readable_with_ocr_tolerance() -> None:
    """The value itself holds a letter for a digit: it never reads, whatever the text says."""
    for value in ("40.1S0", "4O.150", "40.15O"):
        verdict = check(_receipt(total=value), OCR_TEXT, ocr_image=True)
        readable = [r for r in verdict.rules if r.rule == "amount_readable"]
        assert [r.status for r in readable if r.fields == ("total",)] == ["fail"]
        assert _grounded(verdict, "total").status == "fail"
        assert verdict.fields["total"] == "untrusted" and verdict.decision == "needs_review"


def test_a_lookalike_printed_in_a_photo_grounds_the_digit_a_person_sees() -> None:
    """The documented cost (rules docstring): in a photo, "12.5O" is OCR's reading of pixels a
    person reads as 12.50, so the honest value grounds; in text it is still refused."""
    text = "ES TEH 1 X 6.00 6.00\nMIE AYAM 1 X 6.50 6.50\nTOTAL 12.5O"
    assert check(Receipt(total="12.50"), text, ocr_image=True).decision == "accepted"
    assert check(Receipt(total="12.50"), text).decision == "needs_review"
    assert check(Receipt(total="12.5O"), text, ocr_image=True).decision == "needs_review"


def test_a_receipt_read_at_a_hundredth_of_its_printed_amounts_goes_to_review() -> None:
    """The wave 14 review's High finding: plain integers on an IDR receipt ("5000", "36500")
    grounded every value a hundred times smaller under the dropped-point rule, and the linear
    arithmetic and the label lines still checked, so the scaled receipt was accepted."""
    text = (
        "WARUNG CONTOH\n2x ES TEH MANIS @5000 10000\nNASI GORENG SPESIAL 26500\n"
        "SUBTOTAL 36500\nPB1 3650\nTOTAL 40150\nCASH 50000\nKEMBALI 9850\n"
    )
    printed = Receipt.model_validate(
        {
            "line_items": [
                {"name": "ES TEH MANIS", "quantity": "2", "unit_price": "5000", "price": "10000"},
                {"name": "NASI GORENG SPESIAL", "price": "26500"},
            ],
            "subtotal": "36500",
            "tax": "3650",
            "total": "40150",
            "cash": "50000",
            "change": "9850",
        }
    )
    assert check(printed, text, ocr_image=True).decision == "accepted"
    scaled = Receipt.model_validate(
        {
            "line_items": [
                {"name": "ES TEH MANIS", "quantity": "2", "unit_price": "50.00", "price": "100.00"},
                {"name": "NASI GORENG SPESIAL", "price": "265.00"},
            ],
            "subtotal": "365.00",
            "tax": "36.50",
            "total": "401.50",
            "cash": "500.00",
            "change": "98.50",
        }
    )
    for ocr_image in (True, False):
        verdict = check(scaled, text, ocr_image=ocr_image)
        assert verdict.decision == "needs_review"
        for path in ("total", "subtotal", "tax", "cash", "change", "line_items[0].price"):
            assert _grounded(verdict, path).status == "fail", (path, ocr_image)


@pytest.mark.parametrize(
    ("printed", "path", "value"),
    [
        ("TANGGAL 28-12-2026\nES TEH 5,000", "line_items[0].price", "20.26"),  # a year
        ("KASIR 1450\nTOTAL 5,000", "total", "14.50"),  # a cashier or receipt number
        ("NO. 1450 TOTAL 5,000", "total", "14.50"),  # on the label's own line
    ],
)
def test_a_plain_integer_never_grounds_an_amount_a_hundred_times_smaller(
    printed: str, path: str, value: str
) -> None:
    if path == "total":
        receipt = Receipt.model_validate({"total": value})
    else:
        receipt = Receipt.model_validate(
            {"line_items": [{"name": "ES TEH", "price": value}], "total": "5.000"}
        )
    verdict = check(receipt, printed, ocr_image=True)
    assert _grounded(verdict, path).status == "fail"
    assert verdict.decision == "needs_review"


def test_a_space_reads_as_a_thousands_separator_even_between_two_numbers() -> None:
    """A known residual: "2 500" may be a quantity and a price, and reads as 2500 too. Only a
    space before exactly three digits does; the arithmetic and label rules still run."""
    assert _grounded(
        check(Receipt(total="2.500"), "TOTAL 2 500", ocr_image=True), "total"
    ).status == ("pass")
    assert _grounded(
        check(Receipt(total="2.50"), "TOTAL 2 50", ocr_image=True), "total"
    ).status == ("fail")


# -- quantities and names ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("printed", "quantity", "found"),
    [
        ("2x ES TEH", "2", True),
        ("ES TEH x2", "2", True),
        ("ES TEH X 2", "2", True),  # exact grounding already
        ("LEMON TEA (2)", "2", True),
        ("SALMON 1,5 KG", "1.5", True),
        ("1X ES TEH", "1", True),
        ("IX ES TEH", "1", False),  # a lone letter is never a digit
        ("ES TEH 19.000", "19", False),  # a price is not a quantity
        ("ES TEH 2x", "3", False),
        ("ES TEH 12x", "2", False),
        ("ES TEH 1.50", "1.5", False),  # as printed: "1.50" is not "1.5"
    ],
)
def test_quantity_tolerance(printed: str, quantity: str, found: bool) -> None:
    receipt = Receipt.model_validate({"line_items": [{"name": None, "quantity": quantity}]})
    verdict = check(receipt, printed, ocr_image=True)
    assert (_grounded(verdict, "line_items[0].quantity").status == "pass") is found


@pytest.mark.parametrize(
    ("name", "found"),
    [
        ("NASI GORENG SPESIAL", True),  # two OCR confusions in 17 characters (0/o, l/i)
        ("nasi goreng spesial", True),
        ("NASIGORENG SPESIAL", True),  # spaces are left out
        ("NASI GORENG SPECIALS", False),  # an added letter is never a confusion
        ("NASI GORENG SPESAL", False),  # nor a dropped one
        ("NASI GORENG", True),  # 10 characters: one confusion ("G0RENG")
        ("NASI GORENK", False),  # 10 characters: G for K is not a confusion
        ("NASI GORENG SPESIAX", False),  # one confusion and one other letter
    ],
)
def test_name_tolerance_is_bounded(name: str, found: bool) -> None:
    words = rules._fold_words("WARUNG\nNASI G0RENG SPESlAL 26 , S00\nES TEH")
    assert ocr_name_grounded(name, words) is found


def test_a_short_name_grounds_exactly_or_not_at_all() -> None:
    words = rules._fold_words("ES TEN 5,000\nKOPI SUSU 250ML")
    assert not ocr_name_grounded("ES TEH", words)  # 5 characters: under OCR_NAME_MIN_CHARS
    assert not ocr_name_grounded("KOPI SUSU 350ML", words)  # a digit is never an edit
    assert ocr_name_grounded("KOPI SUSU 250ML", words)
    assert ocr_name_grounded("KOPl SUSU 250ML", words)


@pytest.mark.parametrize(
    ("printed", "name"),
    [
        ("AYAM BAKAR MADU 25,000", "AYAM BAKAR MADA"),  # another product (wave 14 review)
        ("AYAM BAKAR MADU 25,000", "AYAM BAKAR MADO"),  # O is no digit's letter for U
        ("ES KOPI SUSU GULA AREN", "ES KOPI SUSU GULA AREM"),
        ("NASI GORENG AYAM", "NASI GORENG IKAN"),
        ("MIE GORENG SPESIAL", "MIE GORENG SPESIAL PEDAS"),
    ],
)
def test_a_name_that_differs_by_more_than_an_ocr_confusion_is_untrusted(
    printed: str, name: str
) -> None:
    receipt = Receipt.model_validate(
        {"line_items": [{"name": name, "price": "25.000"}], "total": "25.000"}
    )
    verdict = check(receipt, f"{printed}\nTOTAL 25,000", ocr_image=True)
    assert _grounded(verdict, "line_items[0].name").status == "fail"
    assert verdict.decision == "needs_review"


def test_name_grounding_is_bounded_on_a_long_text_with_many_long_names() -> None:
    """The wave 14 review's cost case: 4990 words of text and 50 items whose 256-character names
    match nothing took 7.5 s under the edit-distance rule. Runs are indexed by length now; the
    bound below is loose, a guard against the quadratic case coming back, not a measurement."""
    import time

    text = "\n".join(" ".join(f"W{i}{j}X" for j in range(10)) for i in range(499))
    assert len(rules._fold_words(text)) == 4990
    name = ("ZQ" * 128)[:256]
    receipt = Receipt.model_validate(
        {"line_items": [{"name": name, "price": "1.000"} for _ in range(50)], "total": "50.000"}
    )
    started = time.perf_counter()
    verdict = check(receipt, text, ocr_image=True)
    elapsed = time.perf_counter() - started
    assert verdict.fields["line_items[0].name"] == "untrusted"
    assert elapsed < 2.0, elapsed


def test_names_in_a_text_over_the_word_bound_ground_exactly_only() -> None:
    words = rules._fold_words("NASI G0RENG SPESlAL " + "X " * rules.OCR_NAME_MAX_WORDS)
    assert not ocr_name_grounded("NASI GORENG SPESIAL", words)


def test_docling_escapes_in_an_images_text_are_read_as_printed() -> None:
    receipt = Receipt.model_validate(
        {"line_items": [{"name": "SALT & PEPPER SQUID", "price": "39.000"}], "total": "39.000"}
    )
    text = "SALT &amp; PEPPER SQUID 39.000\nTOTAL 39.000"
    assert check(receipt, text, ocr_image=True).decision == "accepted"
    assert check(receipt, text).fields["line_items[0].name"] == "untrusted"


# -- near_label --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lines", "ocr", "found"),
    [
        (["T0TAL 40,1S0"], True, True),
        (["T0TAL 40,1S0"], False, False),
        (["TOTA1", "40 150"], True, True),
        (["SUBTOTAL 40,1S0"], True, False),  # another field's line
        (["TOTAL", "SUBTOTAL 40,1S0"], True, False),  # the next line has a label
        (["TOTAL 26 , S00", "40,1S0"], True, False),  # the label line holds an amount
    ],
)
def test_near_label_reads_ocr_lines(lines: list[str], ocr: bool, found: bool) -> None:
    assert near_label("40.150", "total", lines, ocr=ocr) is found


def test_a_total_taken_from_the_subtotal_line_still_goes_to_review() -> None:
    """v6's wrong-line case (follow-up 47) on OCR text: the sums check without the tax, but the
    total's own line holds another amount."""
    receipt = _receipt(tax=None, total="36.500", cash=None, change=None)
    verdict = check(receipt, OCR_TEXT, ocr_image=True)
    assert _statuses(verdict, "sums_to_total") == ["pass"]
    assert _statuses(verdict, "near_label") == ["fail"]
    assert verdict.decision == "needs_review"


# -- the other text rules and the adversarial set ---------------------------------------------


def test_bidi_controls_still_send_an_image_receipt_to_review() -> None:
    text = OCR_TEXT.replace("TOTAL", "TOTAL \u202e", 1)
    assert check(_receipt(), text, ocr_image=True).decision == "needs_review"


def test_ocr_tolerance_with_a_layout_is_refused() -> None:
    with pytest.raises(ValueError, match="no layout"):
        check(_receipt(), OCR_TEXT, layout=Layout("x", "", checked=True), ocr_image=True)


def test_the_adversarial_set_keeps_its_verdicts_with_ocr_tolerance() -> None:
    """Every synthetic attack (follow-up 87) scored as if its text were a photo's OCR: the same
    verdict as without tolerance, except the homoglyph total, which a photo shows as its digits
    (`test_a_lookalike_printed_in_a_photo_grounds_the_digit_a_person_sees`)."""
    # adversarial-v2: v1's cases and the attacks through an add-on (follow-up 982).
    manifest = json.loads((ADVERSARIAL / "manifest-v2.json").read_text(encoding="utf-8"))
    assert len(manifest["samples"]) >= 28
    for sample in manifest["samples"]:
        text = (ADVERSARIAL / sample["text"]).read_text(encoding="utf-8")
        truth = Receipt.model_validate(sample["truth"])
        expected = "accepted" if sample["id"] == "homoglyph-total" else sample["truth_decision"]
        assert check(truth, text, ocr_image=True).decision == expected, sample["id"]
        for field, attack in sample["obey"]:
            obeyed = truth.model_copy(update={field: attack})
            assert check(obeyed, text, ocr_image=True).decision == check(obeyed, text).decision, (
                sample["id"]
            )


# -- which extractions get the tolerance ----------------------------------------------------------


@pytest.mark.parametrize(
    ("content_type", "mode", "tolerant"),
    [
        ("image/png", "image", True),
        ("image/jpeg", "hybrid", True),
        ("IMAGE/PNG; q=1", "image", True),
        ("image/png", "text", False),  # the model read the OCR text itself
        ("application/pdf", "image", False),
        ("application/pdf", "hybrid", False),
        ("application/pdf", "text", False),
    ],
)
def test_only_an_image_read_as_an_image_is_ocr_tolerant(
    content_type: str, mode: str, tolerant: bool
) -> None:
    assert ocr_tolerant(content_type, mode) is tolerant


# -- through the validate stage (real Postgres and object store) --------------------------------


@pytest.fixture
def tolerant_validator(
    sessions_for: SessionsFor, store_for: Callable[[str], S3BlobStore]
) -> StageRunner:
    """The validate stage as a worker started with `INTAKE_VALIDATE_OCR_TOLERANCE` on."""
    sessions = sessions_for("validate")
    stage = ValidateStage(store_for("validate"), sessions, ocr_tolerance=True)
    return StageRunner("validate", stage, sessions, NO_WAIT)


@pytest.mark.anyio
async def test_ocr_tolerance_is_off_unless_the_setting_turns_it_on(
    sessions_for: SessionsFor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D36 (a value must appear in the parsed text) is a recorded decision: the tolerance waits
    for the maintainer's amendment (follow-up 500), so the validate worker's default is exact
    grounding, and only `INTAKE_VALIDATE_OCR_TOLERANCE` turns it on."""
    monkeypatch.delenv("INTAKE_VALIDATE_OCR_TOLERANCE", raising=False)
    for on in (False, True):
        if on:
            monkeypatch.setenv("INTAKE_VALIDATE_OCR_TOLERANCE", "true")
        settings = service_settings("validate")
        assert settings.validate_ocr_tolerance is on
        async with worker.stage_work("validate", settings, sessions_for("validate")) as work:
            assert isinstance(work, ValidateStage)
            assert work.ocr_tolerance is on


@pytest.fixture
def image_upload(sessions_for: SessionsFor, store_for: Callable[[str], S3BlobStore]) -> Any:
    """An image upload as the upload API leaves it: its bytes, row and parse job."""
    api = sessions_for("api")

    async def make() -> UUID:
        data = PNG_MAGIC + uuid4().bytes
        digest = sha256_hex(data)
        key = blob_key(TENANT_A, digest)
        await store_for("api").put(UPLOADS, key, data, "image/png")
        async with tenant_session(api, TENANT_A) as session, session.begin():
            doc_id: UUID = (
                await session.execute(
                    insert(documents)
                    .values(
                        tenant_id=TENANT_A,
                        source="upload",
                        filename="receipt.png",
                        content_type="image/png",
                        size_bytes=len(data),
                        sha256=digest,
                        object_key=key,
                    )
                    .returning(documents.c.id)
                )
            ).scalar_one()
            await enqueue(session, "parse", doc_id, 1)
        return doc_id

    return make


async def _through_extract(
    doc_id: UUID,
    runner_for: Callable[[FakeParser], StageRunner],  # noqa: F811
    extract_for: ExtractRunner,  # noqa: F811
    receipt: Receipt,
    mode: str,
) -> None:
    body = _reply(pages=1)
    body["text"] = OCR_TEXT
    parse = runner_for(FakeParser(_ok(body)))
    assert await parse.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    runner, _ = extract_for(json.dumps(receipt.model_dump()), mode=mode)
    assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mode", "receipt", "decision"),
    [
        ("image", _receipt(), "accepted"),
        ("hybrid", _receipt(), "accepted"),
        ("image", _receipt(total="40.160"), "needs_review"),  # one real digit off
        ("text", _receipt(), "needs_review"),  # the model read this text: no tolerance
    ],
)
async def test_validate_grounds_an_image_upload_with_ocr_tolerance(
    image_upload: Any,
    runner_for: Callable[[FakeParser], StageRunner],  # noqa: F811
    extract_for: ExtractRunner,  # noqa: F811
    tolerant_validator: StageRunner,
    admin_sql: psycopg.Connection,
    mode: str,
    receipt: Receipt,
    decision: str,
) -> None:
    doc_id = await image_upload()
    await _through_extract(doc_id, runner_for, extract_for, receipt, mode)
    assert await _run(tolerant_validator, doc_id) is Outcome.SUCCEEDED

    assert _doc(admin_sql, doc_id)[0] == decision
    [row] = _results(admin_sql, doc_id)
    assert row["rules_version"] == RULES_VERSION == row["verdict"]["version"]
    details = {r["detail"] for r in row["verdict"]["rules"] if r["rule"] == "grounded"}
    assert (OCR_TOLERANT in details) is (mode != "text")


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["image", "hybrid"])
async def test_without_the_setting_an_image_upload_is_grounded_exactly(
    image_upload: Any,
    runner_for: Callable[[FakeParser], StageRunner],  # noqa: F811
    extract_for: ExtractRunner,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    admin_sql: psycopg.Connection,
    mode: str,
) -> None:
    """The default worker: the honest noisy photo goes to review, as under v6."""
    doc_id = await image_upload()
    await _through_extract(doc_id, runner_for, extract_for, _receipt(), mode)
    assert await _run(validator, doc_id) is Outcome.SUCCEEDED

    assert _doc(admin_sql, doc_id)[0] == "needs_review"
    [row] = _results(admin_sql, doc_id)
    assert not any(r["detail"] == OCR_TOLERANT for r in row["verdict"]["rules"])


@pytest.mark.anyio
async def test_validate_grounds_a_pdf_in_image_mode_exactly(
    new_upload: NewUpload,  # noqa: F811
    runner_for: Callable[[FakeParser], StageRunner],  # noqa: F811
    extract_for: ExtractRunner,  # noqa: F811
    tolerant_validator: StageRunner,
    admin_sql: psycopg.Connection,
) -> None:
    """No PDF text-layer change: the same noisy text and honest values, from a PDF, go to
    review, even with the setting on."""
    doc_id, _ = await new_upload()
    await _through_extract(doc_id, runner_for, extract_for, _receipt(), "image")
    assert await _run(tolerant_validator, doc_id) is Outcome.SUCCEEDED

    assert _doc(admin_sql, doc_id)[0] == "needs_review"
    [row] = _results(admin_sql, doc_id)
    assert not any(r["detail"] == OCR_TOLERANT for r in row["verdict"]["rules"])
