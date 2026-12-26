"""The rules baseline (ADR 0014, option 1): the pure `extract_receipt` on synthetic receipt texts,
and the extract stage's `rules` mode end to end (real parse and validate stages, real Postgres
and object store), where no provider may ever be called."""

import shutil
import threading
import time
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest

from intake_api import baseline, rules, worker
from intake_api.baseline import (
    BASELINE_VERSION,
    MAX_INPUT_CHARS,
    PROVIDER_NAME,
    config_hash,
    extract_receipt,
    input_truncated,
)
from intake_api.blobstore import S3BlobStore
from intake_api.extract import ExtractStage
from intake_api.providers import FakeProvider, ProviderRouter, SpendGuard, fake_config
from intake_api.queue import JobInfo
from intake_api.rules import check
from intake_api.stages import Outcome, StageRunner
from intake_schemas.receipt import (
    MAX_NAME_CHARS,
    MAX_VALUE_CHARS,
    SCHEMA_VERSION,
    LineItem,
    Receipt,
)
from tests.conftest import TENANT_A, SessionsFor, service_settings
from tests.test_extract import Parsed, _extractions, parsed  # noqa: F401 (fixtures)
from tests.test_parse import NewUpload, new_upload, runner_for  # noqa: F401 (fixtures)
from tests.test_queue import NO_WAIT, _doc, _jobs
from tests.test_validate import _results, validator  # noqa: F401 (fixtures)

pytestmark = pytest.mark.anyio

INDONESIAN = """RM KOPI SEDERHANA
Jl. Sudirman No. 12
Telp 021 5551234
2 NASI GORENG 50.000
ES TEH 1 8.000
KERUPUK 2 x 2.500 5.000
Sub Total 63.000
PB1 10% 6.300
SERVICE 5% 3.150
TOTAL 72.450
TUNAI 100.000
KEMBALI 27.550"""

ENGLISH = """CORNER CAFE
| FLAT WHITE | 1 | 4.50 |
|---|---|---|
| MUFFIN | 2 | 7.00 |
SUBTOTAL 11.50
TAX 0.92
TOTAL $12.42
CASH 20.00
CHANGE 7.58"""


# -- extract_receipt ----------------------------------------------------------------------


def test_an_indonesian_receipt_is_read_field_by_field() -> None:
    receipt = extract_receipt(INDONESIAN)
    assert receipt.line_items == [
        LineItem(name="NASI GORENG", quantity="2", price="50.000"),
        LineItem(name="ES TEH", quantity="1", price="8.000"),
        LineItem(name="KERUPUK", quantity="2", unit_price="2.500", price="5.000"),
    ]
    assert (receipt.subtotal, receipt.tax, receipt.service_charge) == ("63.000", "6.300", "3.150")
    assert (receipt.total, receipt.cash, receipt.change) == ("72.450", "100.000", "27.550")
    assert receipt.discount is None


def test_an_english_receipt_in_a_markdown_table_is_read() -> None:
    receipt = extract_receipt(ENGLISH)
    assert receipt.line_items == [
        LineItem(name="FLAT WHITE", quantity="1", price="4.50"),
        LineItem(name="MUFFIN", quantity="2", price="7.00"),
    ]
    assert (receipt.subtotal, receipt.tax, receipt.total) == ("11.50", "0.92", "$12.42")
    assert (receipt.cash, receipt.change) == ("20.00", "7.58")


def test_every_value_is_copied_as_printed_so_it_is_grounded() -> None:
    for text in (INDONESIAN, ENGLISH):
        verdict = check(extract_receipt(text), text)
        assert verdict.decision == "accepted", verdict.as_json()


def test_a_character_the_schema_refuses_is_dropped_from_the_text_not_fatal() -> None:
    # Follow-up 137 (closed): the receipt schema refuses U+0000 and lone surrogates, so a parse that
    # carries one must not make every rules run fail (five `error` rows, then dead).
    for bad in ("\x00", "\ud800"):
        receipt = extract_receipt(f"KO{bad}PI 41.000\nTOTAL 4{bad}1.000")
        assert receipt.line_items == [LineItem(name="KOPI", price="41.000")], repr(bad)
        assert receipt.total == "41.000", repr(bad)


def test_subtotal_is_never_taken_as_the_total() -> None:
    for label in ("SUBTOTAL", "Sub Total", "Sub-Total", "SUBTTL"):
        receipt = extract_receipt(f"KOPI 41.000\n{label} 41.000\nPB1 10% 4.100")
        assert receipt.subtotal == "41.000", label
        assert receipt.total is None, label
        assert receipt.tax == "4.100", label


def test_total_labels_and_grand_total_preference() -> None:
    assert extract_receipt("JUMLAH 45.000").total == "45.000"
    assert extract_receipt("Total Bayar Rp 45.000").total == "45.000"
    assert extract_receipt("Total incl. PPN 45.000").total == "45.000"
    receipt = extract_receipt("TOTAL 41.000\nPPN 4.100\nGRAND TOTAL 45.100")
    assert (receipt.total, receipt.tax) == ("45.100", "4.100")


def test_a_label_and_its_value_on_separate_lines() -> None:
    assert extract_receipt("TOTAL\n45.000").total == "45.000"
    assert extract_receipt("TOTAL\nTHANK YOU").total is None


def test_counts_percentages_and_discounts() -> None:
    receipt = extract_receipt("Total Item: 3\nDiskon -5.000\nTOTAL 40.000")
    assert (receipt.total, receipt.discount) == ("40.000", "-5.000")
    assert extract_receipt("PPN 10%").tax is None  # a rate, not an amount


def test_no_total_gives_none() -> None:
    receipt = extract_receipt("NASI GORENG 25.000\nTHANK YOU")
    assert receipt.total is None
    assert receipt.line_items == [LineItem(name="NASI GORENG", price="25.000")]


@pytest.mark.parametrize(
    "text",
    ["", "   \n\n", "lorem ipsum 12 dolor\n%%%% ####", "|---|---|", "12/03/2026 14:30", "x 2 @"],
)
def test_garbage_gives_an_empty_receipt(text: str) -> None:
    assert extract_receipt(text) == Receipt()


def test_header_lines_and_small_numbers_are_not_items() -> None:
    text = "Telp 021 5551234\nMEJA 12\nJl. Merdeka No. 7\nKasir: ANI 0001\nTEH 8.000\nTOTAL 8.000"
    assert extract_receipt(text).line_items == [LineItem(name="TEH", price="8.000")]


def test_the_same_text_always_gives_the_same_receipt() -> None:
    first = extract_receipt(INDONESIAN)
    assert all(extract_receipt(INDONESIAN) == first for _ in range(20))
    assert extract_receipt(INDONESIAN).model_dump() == first.model_dump()


def test_the_configuration_hash_is_stable_and_names_the_version() -> None:
    assert BASELINE_VERSION == "rules-baseline-v1"
    assert config_hash() == config_hash()
    assert len(config_hash()) == 64


@pytest.fixture
def fresh_hash() -> Iterator[None]:
    baseline.config_hash.cache_clear()
    yield
    baseline.config_hash.cache_clear()


@pytest.mark.parametrize("module", [0, 1, 2], ids=["baseline", "rules", "receipt_schema"])
def test_the_configuration_hash_covers_every_module_the_output_depends_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_hash: None, module: int
) -> None:
    """Review L2: `amount_minor` (rules.py) and `_blank_to_none` (the receipt schema) change
    the output as much as the baseline's own source, so an edit to either is a new hash."""
    from intake_api import rules
    from intake_schemas import receipt

    real = (baseline.__file__, rules.__file__, receipt.__file__)
    assert real == baseline._SOURCES
    copies = [str(tmp_path / f"{i}.py") for i in range(3)]
    for source, copy in zip(real, copies, strict=True):
        shutil.copyfile(source, copy)
    monkeypatch.setattr(baseline, "_SOURCES", tuple(copies))
    before = baseline.config_hash()
    with open(copies[module], "a", encoding="utf-8", newline="\n") as f:
        f.write("\n# an edit\n")
    baseline.config_hash.cache_clear()
    assert baseline.config_hash() != before


def test_a_name_printed_with_a_separator_inside_it_is_not_grounded() -> None:
    """Review L3, a known limit: `*`, `#` and `|` become spaces before tokenising, so the name
    is not the text as printed, and the grounding check sends the receipt to review."""
    text = "NASI*GORENG 25.000\nTOTAL 25.000"
    receipt = extract_receipt(text)
    assert receipt.line_items == [LineItem(name="NASI GORENG", price="25.000")]
    verdict = check(receipt, text)
    assert verdict.fields["line_items[0].name"] == "untrusted"
    assert verdict.fields["line_items[0].price"] == "trusted"
    assert verdict.decision == "needs_review"


# Review M1: before the fix a 200,000-token line took 4.5 s in `_item` (quadratic; ~115 s at a
# million tokens). Linear, it takes about 0.4 s on the dev machine; the bound leaves CI slack.
LONG_LINE = "NASI " + "1 " * 200_000


def test_a_very_long_line_is_read_in_linear_time() -> None:
    started = time.perf_counter()
    assert baseline._item(LONG_LINE) is None  # no price at the end: not an item
    assert time.perf_counter() - started < 2.0


def test_the_rules_read_at_most_the_cap_and_say_so() -> None:
    started = time.perf_counter()
    assert extract_receipt("TOTAL 9.000\n" + LONG_LINE).total == "9.000"
    assert extract_receipt(LONG_LINE + "\nTOTAL 9.000").total is None  # past the cap
    assert extract_receipt("KOPI 8.000\n" * 300_000).line_items[0].price == "8.000"
    assert time.perf_counter() - started < 2.0
    assert input_truncated(LONG_LINE)
    assert not input_truncated("x" * MAX_INPUT_CHARS)


def test_the_cap_never_cuts_a_line_in_two() -> None:
    """A line across the cap is dropped whole: cut, "TOTAL 72.450" would read as "72.4", a value
    still found in the text."""
    last = "TOTAL 72.450"
    head = "KOPI 8.000\n"
    filler = "x" * (MAX_INPUT_CHARS - len(head) - len("TOTAL 72.4") - 1)
    text = head + filler + "\n" + last
    assert text[:MAX_INPUT_CHARS].endswith("TOTAL 72.4") and input_truncated(text)
    receipt = extract_receipt(text)
    assert receipt.total is None
    assert receipt.line_items == [LineItem(name="KOPI", price="8.000")]
    # A cap that falls on a line break keeps the line before it.
    exact = "x" * (MAX_INPUT_CHARS - len(last) - 1) + "\n" + last + "\nGRAND TOTAL 1.000"
    assert extract_receipt(exact).total == "72.450"


def test_an_item_line_longer_than_the_name_bound_keeps_its_price_and_loses_its_name() -> None:
    """Follow-up 161: a whole line over `MAX_NAME_CHARS` that ends in a price used to make the
    receipt fail validation, so a rules run on that document errored until dead."""
    long_name = " ".join(["WORD"] * 60)
    assert len(long_name) > MAX_NAME_CHARS
    at_bound = "A" * MAX_NAME_CHARS
    receipt = extract_receipt(f"{long_name} 8.000\n{at_bound} 9.000\nTOTAL 17.000")
    assert receipt.line_items == [
        LineItem(name=None, price="8.000"),
        LineItem(name=at_bound, price="9.000"),
    ]
    assert receipt.total == "17.000"


def test_no_amount_the_rules_read_can_exceed_the_value_bound() -> None:
    """Negative: `amount_minor` refuses a token over `rules.MAX_AMOUNT_CHARS`, which is within the
    schema's `MAX_VALUE_CHARS`, so a long digit run is no total and can't fail the receipt."""
    assert rules.MAX_AMOUNT_CHARS <= MAX_VALUE_CHARS
    assert extract_receipt(f"TOTAL {'1' * (MAX_VALUE_CHARS + 1)}").total is None
    assert extract_receipt(f"TOTAL {'9' * (rules.MAX_AMOUNT_CHARS + 1)}").total is None


# -- the extract stage in rules mode ------------------------------------------------------


class _Forbidden(Exception):
    pass


async def _never(*_: Any) -> Decimal:
    raise _Forbidden("the spend guard was consulted")


def _rules_runner(
    sessions_for: SessionsFor, store_for: Callable[[str], S3BlobStore]
) -> tuple[StageRunner, FakeProvider]:
    """Rules mode with a router whose only provider raises if called and a guard that raises if
    consulted: a rules run must reach neither."""
    sessions = sessions_for("extract")
    fake = FakeProvider(fake_config(), [_Forbidden("a provider was called")])
    guard = SpendGuard(per_run_cap_usd=Decimal(0), per_day_cap_usd=Decimal(0), spent_today=_never)
    stage = ExtractStage(
        store_for("extract"),
        ProviderRouter([fake]),
        guard,
        sessions,
        mode="rules",
        thinking=True,  # ignored by the rules, and recorded as off
        pipeline_version="test",
    )
    return StageRunner("extract", stage, sessions, NO_WAIT), fake


async def _run(runner: StageRunner, doc_id: UUID) -> Outcome:
    return await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1)


async def test_rules_mode_records_a_free_run_and_calls_no_provider(
    parsed: Parsed,  # noqa: F811
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await parsed(INDONESIAN)
    runner, fake = _rules_runner(sessions_for, store_for)
    assert await _run(runner, doc_id) is Outcome.SUCCEEDED

    assert fake.requests == []
    assert _doc(admin_sql, doc_id) == ("extracted", "ok", None, 1)
    assert [j[0] for j in _jobs(admin_sql, doc_id)] == ["parse", "extract", "validate"]
    [row] = _extractions(admin_sql, doc_id)
    assert (row["provider"], row["model_requested"], row["model_served"]) == (
        PROVIDER_NAME,
        BASELINE_VERSION,
        BASELINE_VERSION,
    )
    assert (row["outcome"], row["output"]) == ("valid", extract_receipt(INDONESIAN).model_dump())
    assert (row["input_mode"], row["thinking"], row["repair_attempts"]) == ("text", False, 0)
    assert (row["prompt_hash"], row["schema_version"]) == (config_hash(), SCHEMA_VERSION)
    assert (row["cost_usd"], row["input_tokens"], row["output_tokens"]) == (Decimal(0), 0, 0)
    assert row["latency_ms"] is not None and row["latency_ms"] >= 0
    assert (row["pipeline_version"], row["input_truncated"]) == ("test", False)
    assert row["parse_artefact_id"] is not None and row["run_attempt"] == 1


async def test_rules_mode_runs_off_the_event_loop_and_records_a_truncated_input(
    parsed: Parsed,  # noqa: F811
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
    admin_sql: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review M1: the rules run in a worker thread, and a text past the cap is recorded as
    truncated (it was recorded as read whole)."""
    text = INDONESIAN + "\n" + "THANK YOU\n" * (MAX_INPUT_CHARS // 10)
    assert input_truncated(text)
    doc_id = await parsed(text)
    threads: list[threading.Thread] = []
    real = baseline.extract_receipt

    def spy(parsed_text: str) -> Receipt:
        threads.append(threading.current_thread())
        return real(parsed_text)

    monkeypatch.setattr(baseline, "extract_receipt", spy)
    runner, fake = _rules_runner(sessions_for, store_for)
    assert await _run(runner, doc_id) is Outcome.SUCCEEDED

    assert fake.requests == []
    assert len(threads) == 1 and threads[0] is not threading.main_thread()
    [row] = _extractions(admin_sql, doc_id)
    assert (row["outcome"], row["input_truncated"]) == ("valid", True)
    assert row["output"] == real(text).model_dump()
    assert row["output"]["total"] == "72.450"


@pytest.mark.parametrize(
    ("text", "decision"),
    [
        (INDONESIAN, "accepted"),
        # The item prices don't add up to the printed subtotal: the rules send it to review.
        ("TEH 8.000\nKOPI 9.000\nSUBTOTAL 18.000\nTOTAL 18.000", "needs_review"),
        # No total found: never accepted.
        ("TEH 8.000\nTHANK YOU", "needs_review"),
    ],
)
async def test_validate_decides_on_a_rules_extraction_as_the_rules_say(
    parsed: Parsed,  # noqa: F811
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
    validator: StageRunner,  # noqa: F811
    admin_sql: psycopg.Connection,
    text: str,
    decision: str,
) -> None:
    doc_id = await parsed(text)
    runner, fake = _rules_runner(sessions_for, store_for)
    assert await _run(runner, doc_id) is Outcome.SUCCEEDED
    assert await _run(validator, doc_id) is Outcome.SUCCEEDED

    assert fake.requests == []
    assert _doc(admin_sql, doc_id)[0] == decision
    [result] = _results(admin_sql, doc_id)
    assert result["decision"] == decision
    assert result["verdict"] == check(extract_receipt(text), text).as_json()


# -- the worker ---------------------------------------------------------------------------


async def test_the_rules_worker_loads_no_provider_keys_and_has_no_provider(
    sessions_for: SessionsFor, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*_: Any) -> None:
        raise _Forbidden("provider settings were loaded")

    monkeypatch.setattr(worker, "load_provider_settings", forbidden)
    settings = service_settings("extract", extract_mode="rules")
    async with worker.stage_work("extract", settings, sessions_for("extract")) as work:
        assert isinstance(work, ExtractStage)
        assert work.mode == "rules"
        assert work.router.providers == []


@pytest.mark.parametrize("override", [{"extract_provider": "ollama"}, {"extract_thinking": True}])
async def test_the_rules_worker_refuses_settings_it_would_ignore(
    sessions_for: SessionsFor, override: dict[str, Any]
) -> None:
    settings = service_settings("extract", extract_mode="rules", **override)
    with pytest.raises(SystemExit, match="no effect in rules mode"):
        async with worker.stage_work("extract", settings, sessions_for("extract")):
            pass
