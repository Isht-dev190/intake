"""Grounding report (`intake_evals.grounding`, follow-ups 353, 500, 480 and 481).

Every record, text and label here is synthetic and hand-written; none is copied from CORD and none
is a result.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from intake_api import rules
from intake_evals import adapters, cord, grounding, harness
from intake_evals.__main__ import main
from intake_evals.grounding import GroundingRefused, Texts
from intake_evals.metrics import METRIC_VERSION
from intake_evals.normalise import NORMALISATION_VERSION
from intake_schemas.receipt import SCHEMA_VERSION, Receipt

NOW = datetime(2026, 12, 29, 9, 0, 0, tzinfo=UTC)
GIT = ("abc1234", False)
SOURCE = adapters.child_source_digest()
EXPORT = adapters.text_export_sha256()
CURRENT = f"docling-test+child.9+src.{SOURCE}+tess.x"
OLDER = "docling-test+child.1+src.000000000000+tess.x"

Values = Mapping[str, Any]

EXACT = "fx-a"  # every value in the text as printed: correct and trusted
OCR = "fx-b"  # the total read as "12.5O0" by OCR: correct, grounded only with tolerance
WRONG_SEEN = "fx-c"  # a wrong total that the text holds: wrong and trusted
WRONG_OCR = "fx-d"  # a wrong total, in the text only through OCR noise: tolerance accepts it
WRONG_UNSEEN = "fx-e"  # a wrong total and a tax the text lacks: wrong and ungrounded
TRUTH: Mapping[str, Values] = {
    EXACT: {"total": "12.500", "cash": "20.000", "change": "7.500"},
    OCR: {"total": "12.500"},
    WRONG_SEEN: {"total": "12.500"},
    WRONG_OCR: {"total": "12.500"},
    WRONG_UNSEEN: {"total": "12.500"},
}
PREDICTED: Mapping[str, Values | None] = {
    EXACT: {"total": "12.500", "cash": "20.000", "change": "7.500"},
    OCR: {"total": "12.500"},
    WRONG_SEEN: {"total": "13.000"},
    WRONG_OCR: {"total": "13.000"},
    WRONG_UNSEEN: {"total": "99.000", "tax": "1.000"},
}
TEXTS: Mapping[str, str] = {
    EXACT: "KOPI\nTOTAL 12.500\nCASH 20.000\nCHANGE 7.500",
    OCR: "KOPI\nTOTAL 12.5O0",
    WRONG_SEEN: "KOPI\nTOTAL 13.000",
    WRONG_OCR: "KOPI\nTOTAL 13.0O0",
    WRONG_UNSEEN: "KOPI\nTOTAL 12.500",
}
# Docling's Markdown escape between a label and its amount: a label in the exact reading only,
# since the tolerant pass reads the text through `rules.markdown_plain` ("TOTAL_12.500").
ESCAPED = "fx-f"
ESCAPED_TEXT = "KOPI\nTOTAL\\_12.500"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _receipt(values: Values) -> dict[str, Any]:
    fields = ("subtotal", "tax", "service_charge", "discount", "total", "cash", "change")
    return {"line_items": [], **{f: values.get(f) for f in fields}}


def _prediction(sid: str, values: Values | None) -> dict[str, Any]:
    return {
        "sample_id": sid,
        "receipt": None if values is None else _receipt(values),
        "latency_s": 1.0,
        "cost_usd": "0",
        "error": None if values is not None else "ProviderUnavailableError",
        "input_tokens": None,
        "output_tokens": None,
        "model_served": None,
        "repair_calls": 0,
    }


def record(
    *,
    mode: str = "hybrid",
    repeats: Mapping[int, Mapping[str, Values | None]] | None = None,
    name_texts: bool = True,
    truth: Mapping[str, Values] = TRUTH,
    source_texts: Mapping[str, str] = TEXTS,
    **overrides: Any,
) -> dict[str, Any]:
    by_repeat = repeats or {r: PREDICTED for r in (1, 2, 3)}
    notes = "synthetic grounding fixture"
    if name_texts:
        hashes = {sid: _sha(t) for sid, t in source_texts.items()}
        notes += f"; parsed_text sha256 by sample: {json.dumps(hashes, sort_keys=True)}; more"
    configuration: dict[str, Any] = {
        "name": f"fixture/{mode}",
        "purpose": harness.FIXTURE_PURPOSE,
        "provider": "fake",
        "input_mode": mode,
        "thinking": False,
        "prompt_sha256": "p" * 64,
        "split": "dev",
        "dataset": "cord-v2",
        "dataset_revision": "fixture",
        "overlay_sha256": "o" * 64,
        "labels_audited": False,
        "label_exclusions": None,
        "parser_version": CURRENT if name_texts else None,
        "notes": notes,
    }
    out: dict[str, Any] = {
        "record_format": harness.RECORD_FORMAT,
        "run_id": "eval-fixture-grounding",
        "purpose": harness.FIXTURE_PURPOSE,
        "pipeline_sha": "abc1234",
        "working_tree_dirty": False,
        "configuration": configuration,
        "schema": {"version": SCHEMA_VERSION, "sha256": harness.schema_sha256()},
        "metric_version": METRIC_VERSION,
        "normalisation_version": NORMALISATION_VERSION,
        "samples": [{"id": sid, "truth": _receipt(t)} for sid, t in truth.items()],
        "repeats": [
            {"repeat": r, "predictions": [_prediction(s, v) for s, v in preds.items()]}
            for r, preds in by_repeat.items()
        ],
    }
    for key, value in overrides.items():
        if key in configuration or key == "rules_version":
            configuration[key] = value
        else:
            out[key] = value
    return out


def texts(
    drop: tuple[str, ...] = (), source: Mapping[str, str] = TEXTS, selected_by: str = "record"
) -> Texts:
    kept = {
        sid: grounding.Text(sid, t, _sha(t), (CURRENT,), True)
        for sid, t in source.items()
        if sid not in drop
    }
    version = CURRENT if selected_by == "parser version" else None
    return Texts(kept, drop, selected_by, version)


def _write(path: Path, data: Mapping[str, Any]) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _counts(body: Mapping[str, Any], grounding_name: str, repeat: int = 0) -> dict[str, int]:
    found: dict[str, int] = body["repeats"][repeat]["counts"][grounding_name]
    return dict(found)


def _doc(body: Mapping[str, Any], sid: str, repeat: int = 0) -> dict[str, Any]:
    docs: list[dict[str, Any]] = body["repeats"][repeat]["documents"]
    return next(d for d in docs if d["sample_id"] == sid)


# --- classes and decisions -------------------------------------------------------------------


def test_each_class_under_exact_grounding() -> None:
    body = grounding.report_body(record(), texts())
    assert _doc(body, EXACT)["exact"]["fields"]["total"] == "correct_trusted"
    ocr = _doc(body, OCR)["exact"]
    assert ocr["fields"]["total"] == "correct_ungrounded"
    assert ocr["field_rules"] == {"total": ["grounded"]}
    assert _doc(body, WRONG_SEEN)["exact"]["fields"]["total"] == "wrong_trusted"
    unseen = _doc(body, WRONG_UNSEEN)["exact"]["fields"]
    assert unseen["total"] == "wrong_ungrounded"
    assert unseen["tax"] == "wrong_ungrounded"  # a value the label lacks is wrong
    assert unseen["subtotal"] == "absent"
    exact = _counts(body, "exact")
    assert exact["correct_trusted"] == 3  # total, cash and change of the exact document
    assert exact["correct_ungrounded"] == 1
    assert exact["wrong_trusted"] == 1
    assert exact["wrong_ungrounded"] == 3  # the wrong OCR-noise total, the unseen total and tax
    assert exact["correct_other_rule"] == exact["wrong_other_rule"] == 0
    assert sum(exact[c] for c in grounding.CLASSES) == len(TRUTH) * 7


def test_a_value_found_but_failing_another_rule_is_other_rule() -> None:
    # Cash minus total is not the change: all three are in the text, all three untrusted by
    # `change_from_cash`, not by grounding.
    truth = Receipt.model_validate(
        _receipt({"total": "12.500", "cash": "20.000", "change": "7.500"})
    )
    predicted = Receipt.model_validate(
        _receipt({"total": "12.500", "cash": "20.000", "change": "8.500"})
    )
    text = "KOPI\nTOTAL 12.500\nCASH 20.000\nCHANGE 8.500"
    verdict = grounding.verdicts(predicted, text, "hybrid")["exact"]
    classes, field_rules = grounding.classify(truth, predicted, verdict)
    assert classes["total"] == classes["cash"] == "correct_other_rule"
    assert classes["change"] == "wrong_other_rule"
    assert field_rules["change"] == ["change_from_cash"]
    assert grounding.field_failures(verdict)["cash"] == ["change_from_cash"]


def test_other_rule_fields_are_split_by_the_rule_that_failed_them() -> None:
    # Follow-up 400: `change_from_cash` fails total, cash and change; the two correct values count
    # under it, alone, and the wrong change too, on the wrong side.
    truth = Receipt.model_validate(
        _receipt({"total": "12.500", "cash": "20.000", "change": "7.500"})
    )
    predicted = Receipt.model_validate(
        _receipt({"total": "12.500", "cash": "20.000", "change": "8.500"})
    )
    text = "KOPI\nTOTAL 12.500\nCASH 20.000\nCHANGE 8.500"
    doc = grounding.document("fx-x", truth, predicted, text, "hybrid")["exact"]
    assert doc["other_rule_by_rule"] == {
        "correct": {"change_from_cash": {"fields": 2, "sole": 2}},
        "wrong": {"change_from_cash": {"fields": 1, "sole": 1}},
    }
    classes = {"total": "correct_other_rule", "tax": "correct_other_rule", "cash": "wrong_trusted"}
    split = grounding.other_rule_by_rule(
        classes, {"total": ["near_label", "total_from_parts"], "cash": ["near_label"]}
    )
    assert split["correct"] == {
        grounding.NO_FAILED_RULE: {"fields": 1, "sole": 1},
        "near_label": {"fields": 1, "sole": 0},
        "total_from_parts": {"fields": 1, "sole": 0},
    }
    assert split["wrong"] == {}  # a trusted field is not split


def test_near_label_splits_out_across_repeats() -> None:
    truth = {ESCAPED: {"total": "12.500"}}
    source = {ESCAPED: ESCAPED_TEXT}
    rec = record(truth=truth, source_texts=source, repeats={r: truth for r in (1, 2, 3)})
    body = grounding.report_body(rec, texts(source=source))
    assert body["repeats"][0]["other_rule_by_rule"]["tolerant"]["correct"] == {
        "near_label": {"fields": 1, "sole": 1}
    }
    assert body["repeats"][0]["other_rule_by_rule"]["exact"] == {"correct": {}, "wrong": {}}
    near = body["summary"]["other_rule_by_rule"]["tolerant"]["correct"]["near_label"]
    assert near["fields"]["per_repeat"] == near["sole"]["per_repeat"] == [1, 1, 1]
    assert body["summary"]["other_rule_by_rule"]["exact"] == {"correct": {}, "wrong": {}}


def _items(*items: tuple[str, str, str, str]) -> list[dict[str, str]]:
    return [{"name": n, "quantity": q, "unit_price": u, "price": p} for n, q, u, p in items]


def test_line_items_failing_line_amount_are_counted_as_exact_or_not() -> None:
    # 2 x 5.000 is not 9.000: line_amount fails the first item of each prediction. In the first
    # the item is CORD's own (exact); in the second the price differs from CORD's (not exact).
    printed = ("KOPI", "2", "5.000", "9.000")
    truth = Receipt.model_validate(
        {
            **_receipt({"total": "12.000"}),
            "line_items": _items(printed, ("TEH", "1", "3.000", "3.000")),
        }
    )
    same = Receipt.model_validate(
        {
            **_receipt({"total": "12.000"}),
            "line_items": _items(printed, ("TEH", "1", "3.000", "3.000")),
        }
    )
    other = Receipt.model_validate(
        {
            **_receipt({"total": "12.000"}),
            "line_items": _items(("KOPI", "2", "5.000", "9.500"), ("TEH", "1", "3.000", "3.000")),
        }
    )
    text = "KOPI 2 5.000 9.000 9.500\nTEH 1 3.000 3.000\nTOTAL 12.000"
    for predicted, expected in (
        (same, {"exact": 1, "not_exact": 0}),
        (other, {"exact": 0, "not_exact": 1}),
    ):
        verdict = grounding.verdicts(predicted, text, "hybrid")["exact"]
        assert any(r.rule == "line_amount" and r.status == "fail" for r in verdict.rules)
        assert grounding.line_amount_items(truth, predicted, verdict) == expected
    # One to one: a second copy of CORD's one item is not exact.
    twice = Receipt.model_validate(
        {**_receipt({"total": "18.000"}), "line_items": _items(printed, printed)}
    )
    verdict = grounding.verdicts(twice, text, "hybrid")["exact"]
    assert grounding.line_amount_items(truth, twice, verdict) == {"exact": 1, "not_exact": 1}


def test_tolerance_trusts_ocr_noise_and_counts_what_it_costs() -> None:
    body = grounding.report_body(record(), texts())
    ocr, wrong = _doc(body, OCR), _doc(body, WRONG_OCR)
    assert (ocr["exact"]["decision"], ocr["tolerant"]["decision"]) == ("needs_review", "accepted")
    assert ocr["exact"]["failed_rules"] == ["grounded"]
    assert ocr["tolerant"]["failed_rules"] == []
    assert ocr["tolerant"]["fields"]["total"] == "correct_trusted"
    assert ocr["tolerant"]["values_ocr_tolerant"] == 1
    assert wrong["tolerant"]["fields"]["total"] == "wrong_trusted"
    assert wrong["tolerant"]["accepted_with_wrong_scalar"]
    flips = body["repeats"][0]["flips"]
    assert flips["review_to_accepted"] == 2
    assert flips["review_to_accepted_with_wrong_scalar"] == 1
    assert flips["accepted_to_review"] == 0
    exact, tolerant = _counts(body, "exact"), _counts(body, "tolerant")
    assert (exact["accepted"], tolerant["accepted"]) == (2, 4)
    assert (exact["review_fully_correct"], tolerant["review_fully_correct"]) == (1, 0)
    # Exact grounding already accepts the wrong total the text holds: that cost is not tolerance's.
    assert exact["accepted_with_wrong_scalar"] == 1
    assert tolerant["accepted_with_wrong_scalar"] == 2


def test_the_tolerant_pass_reads_markdown_plain_so_a_document_can_go_back_to_review() -> None:
    truth = {ESCAPED: {"total": "12.500"}}
    source = {ESCAPED: ESCAPED_TEXT}
    rec = record(truth=truth, source_texts=source, repeats={r: truth for r in (1, 2, 3)})
    body = grounding.report_body(rec, texts(source=source))
    doc = _doc(body, ESCAPED)
    assert (doc["exact"]["decision"], doc["tolerant"]["decision"]) == ("accepted", "needs_review")
    assert doc["tolerant"]["field_rules"] == {"total": ["near_label"]}
    assert doc["tolerant"]["fields"]["total"] == "correct_other_rule"
    assert body["summary"]["flips"]["accepted_to_review"]["per_repeat"] == [1, 1, 1]
    lines = grounding.limits(rec, texts(source=source))
    assert any("markdown_plain" in line for line in lines)


def test_an_unseen_value_stays_ungrounded_with_tolerance() -> None:
    body = grounding.report_body(record(), texts())
    doc = _doc(body, WRONG_UNSEEN)
    assert doc["tolerant"]["decision"] == "needs_review"
    assert doc["tolerant"]["fields"]["total"] == "wrong_ungrounded"
    assert "grounded" in doc["tolerant"]["failed_rules"]


def test_an_image_first_record_is_reported_on_texts_chosen_by_parser_version() -> None:
    rec = record(mode="image-first", name_texts=False)
    body = grounding.report_body(rec, texts(selected_by="parser version"))
    assert (_counts(body, "exact")["accepted"], _counts(body, "tolerant")["accepted"]) == (2, 4)
    lines = grounding.limits(rec, texts(selected_by="parser version"))
    assert any("which the run never read" in line for line in lines)


def test_spread_across_repeats_and_failed_predictions() -> None:
    second = {**PREDICTED, OCR: {"total": "99.000"}}
    third = {**PREDICTED, EXACT: None}
    body = grounding.report_body(record(repeats={1: PREDICTED, 2: second, 3: third}), texts())
    tolerant_accepted = body["summary"]["tolerant"]["accepted"]
    assert tolerant_accepted["per_repeat"] == [4, 3, 3]
    assert (tolerant_accepted["min"], tolerant_accepted["max"]) == (3, 4)
    assert tolerant_accepted["spread"] == 1
    assert tolerant_accepted["mean"] == {"num": 10, "den": 3, "value": 10 / 3}
    assert body["repeats"][2]["failed_predictions"] == [EXACT]
    assert body["summary"]["docs_validated"]["per_repeat"] == [5, 5, 4]


def test_a_sample_without_text_is_left_out() -> None:
    body = grounding.report_body(record(), texts(drop=(OCR,)))
    assert body["summary"]["docs_validated"]["per_repeat"] == [4, 4, 4]
    assert all(d["sample_id"] != OCR for d in body["repeats"][0]["documents"])


# --- refusals ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"input_mode": "text-first"}, "image and hybrid modes only"),
        ({"dataset": "adversarial-synthetic"}, "not cord-v2"),
        ({"metric_version": "metric-v0"}, "metric"),
        ({"schema": {"version": "receipt-v1", "sha256": harness.schema_sha256()}}, "receipt-v1"),
        ({"rules_version": "receipt-rules-v7"}, "rules version"),
    ],
)
def test_refuses_records_it_cannot_reproduce(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(GroundingRefused, match=message):
        grounding.report_body(record(**overrides), texts())


def test_refuses_the_committed_holdout_record() -> None:
    """Negative: refused for its sample set, before its documents are looked up in any text."""
    holdout = harness.load_record(harness.RUNS_DIR / "eval-20261231-173111-084-0d0f.json")
    with pytest.raises(GroundingRefused, match="sample set 'dev-holdout'"):
        grounding.report_body(holdout, texts())


def test_refuses_a_record_with_no_text_at_all() -> None:
    with pytest.raises(GroundingRefused, match="no parsed text"):
        grounding.report_body(record(), texts(drop=tuple(TEXTS)))


def test_refuses_a_malformed_prediction_without_quoting_it() -> None:
    rec = record()
    rec["repeats"][0]["predictions"][0]["receipt"] = {"total": ["SECRET-VALUE"]}
    with pytest.raises(GroundingRefused, match="does not match the receipt schema") as caught:
        grounding.report_body(rec, texts())
    assert "SECRET-VALUE" not in str(caught.value)
    del rec["repeats"][0]["predictions"][0]["receipt"]
    with pytest.raises(GroundingRefused, match="malformed record"):
        grounding.report_body(rec, texts())


def test_refuses_a_failure_record(tmp_path: Path) -> None:
    path = _write(tmp_path / "r.json", {**record(), "record_format": "eval-run-stopped-v1"})
    with pytest.raises(GroundingRefused):
        grounding.build_report(path, texts(), now=NOW, git=lambda: GIT)


def test_a_partial_report_is_refused_unless_allowed(tmp_path: Path) -> None:
    path = _write(tmp_path / "r.json", record())
    with pytest.raises(GroundingRefused, match="--allow-missing"):
        grounding.build_report(path, texts(drop=(OCR,)), now=NOW, git=lambda: GIT)
    report = grounding.build_report(
        path, texts(drop=(OCR,)), allow_missing=True, now=NOW, git=lambda: GIT
    )
    assert (report["complete"], report["samples_left_out"]) == (False, [OCR])
    full = grounding.build_report(path, texts(), now=NOW, git=lambda: GIT)
    assert (full["complete"], full["samples_left_out"]) == (True, [])


def test_the_source_block_names_what_the_record_ran_under(tmp_path: Path) -> None:
    path = _write(tmp_path / "r.json", record())
    source = grounding.build_report(path, texts(), now=NOW, git=lambda: GIT)["source"]
    assert source["call_provenance"] == grounding.PREDATES_PROVENANCE
    config = source["configuration"]
    assert (config["thinking"], config["prompt_sha256"]) == (False, "p" * 64)
    assert (config["overlay_sha256"], config["label_exclusions"]) == ("o" * 64, None)
    assert "text_export_sha256" in config


def test_refuses_a_fixture_report_in_docs_runs(tmp_path: Path) -> None:
    path = _write(tmp_path / "r.json", record())
    report = grounding.build_report(path, texts(), now=NOW, git=lambda: GIT)
    with pytest.raises(GroundingRefused, match="test fixture"):
        grounding.write_report(report, harness.RUNS_DIR)
    assert grounding.write_report(report, tmp_path).name == f"{report['run_id']}.json"


def test_refuses_without_a_commit(tmp_path: Path) -> None:
    path = _write(tmp_path / "r.json", record())
    with pytest.raises(GroundingRefused, match="SHA"):
        grounding.build_report(path, texts(), now=NOW, git=lambda: ("unknown", True))


def test_the_rules_source_hash_covers_the_schema_and_this_module() -> None:
    assert "intake_schemas.receipt" in grounding.RULES_SOURCES
    assert "intake_evals.grounding" in grounding.RULES_SOURCES
    assert grounding.rules_source_sha256() != grounding.rules_source_sha256(("intake_api.rules",))


# --- texts from the parse cache ------------------------------------------------------------------


def _entry(
    folder: Path, sid: str, text: str, parser: str, *, image: str | None = None, **kw: Any
) -> Path:
    image = image or f"img-{sid}"
    data = {
        "format": kw.pop("format", adapters.CACHE_FORMAT),
        "sample_id": sid,
        "image_sha256": image,
        "document_id": "00000000-0000-0000-0000-000000000000",
        "parser_version": parser,
        "text_export": kw.pop("text_export", EXPORT),
        "ocr": None,
        "artefact_sha256": kw.pop("artefact_sha256", _sha(text)),
        "parse_wall_s": 1.0,
        "parsed_at": "2026-12-29T00:00:00+00:00",
        "text": text,
    }
    name = f"{sid}.{image[:16]}.{hashlib.sha256(parser.encode()).hexdigest()[:12]}.json"
    path = folder / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


IMAGES = {sid: f"img-{sid}" for sid in TEXTS}


def _load(folder: Path, wanted: Mapping[str, str] | None, **kw: Any) -> Texts:
    return grounding.load_texts(
        list(TEXTS),
        wanted=wanted,
        directory=folder,
        image_hashes=IMAGES,
        child_source=SOURCE,
        text_export=EXPORT,
        **kw,
    )


def test_texts_named_by_the_record_need_the_exact_bytes(tmp_path: Path) -> None:
    for sid, text in TEXTS.items():
        _entry(tmp_path, sid, text if sid != OCR else text + " changed", CURRENT)
    _entry(tmp_path, EXACT, TEXTS[EXACT], OLDER)  # the same bytes from an older parser too
    found = _load(tmp_path, {sid: _sha(t) for sid, t in TEXTS.items()})
    assert found.selected_by == "record"
    assert found.missing == (OCR,)
    assert found.by_sample[EXACT].parser_versions == tuple(sorted((CURRENT, OLDER)))
    assert found.by_sample[EXACT].matches_checkout


def test_texts_by_parser_version_prefer_this_tree_and_flag_older(tmp_path: Path) -> None:
    for sid, text in TEXTS.items():
        _entry(tmp_path, sid, text, CURRENT)
        _entry(tmp_path, sid, text + " old", OLDER)
    current = _load(tmp_path, None)
    assert current.parser_version == CURRENT
    assert all(t.matches_checkout for t in current.by_sample.values())
    older = _load(tmp_path, None, parser_version=OLDER)
    assert older.parser_version == OLDER
    assert not any(t.matches_checkout for t in older.by_sample.values())
    report_limits = grounding.limits(record(name_texts=False, mode="image-first"), older)
    assert any("does not run this tree's child.py" in line for line in report_limits)


def test_several_older_parser_versions_are_refused_without_a_choice(tmp_path: Path) -> None:
    for sid, text in TEXTS.items():
        _entry(tmp_path, sid, text, OLDER)
        _entry(tmp_path, sid, text, OLDER.replace("child.1", "child.2"))
    with pytest.raises(GroundingRefused, match="--parser-version"):
        _load(tmp_path, None)


def test_an_entry_of_another_image_or_format_is_not_used(tmp_path: Path) -> None:
    _entry(tmp_path, EXACT, TEXTS[EXACT], CURRENT, image="img-not-the-pinned-one")
    _entry(tmp_path, OCR, TEXTS[OCR], CURRENT, format="parse-cache-v1")
    found = _load(tmp_path, None)
    assert EXACT in found.missing and OCR in found.missing
    assert found.other_format_entries == 1


def test_the_page_image_files_beside_an_entry_are_not_entries(tmp_path: Path) -> None:
    """Follow-up 220: the parse cache keeps page images beside an entry (`.pages`,
    `.page<N>.png`); the report reads the entries' text only and counts no other format."""
    path = _entry(tmp_path, EXACT, TEXTS[EXACT], CURRENT)
    listing = {"format": adapters.PAGES_FORMAT, "page_images_sha256": ["a" * 64]}
    path.with_suffix(".pages").write_text(json.dumps(listing), encoding="utf-8")
    path.with_suffix(".page1.png").write_bytes(b"\x89PNG\r\n\x1a\nsynthetic")
    found = _load(tmp_path, None)
    assert EXACT not in found.missing
    assert found.other_format_entries == 0


def test_an_entry_whose_text_does_not_match_its_hash_is_refused(tmp_path: Path) -> None:
    _entry(tmp_path, EXACT, TEXTS[EXACT], CURRENT, artefact_sha256="0" * 64)
    with pytest.raises(GroundingRefused, match="artefact hash"):
        _load(tmp_path, None)


def test_a_corrupt_entry_is_refused_by_name_without_its_text(tmp_path: Path) -> None:
    path = _entry(tmp_path, EXACT, "SECRET-TEXT", CURRENT)
    path.write_text(path.read_text(encoding="utf-8")[:-5], encoding="utf-8")  # cut JSON
    with pytest.raises(GroundingRefused, match=path.name) as caught:
        _load(tmp_path, None)
    assert "SECRET-TEXT" not in str(caught.value)
    data = {"format": adapters.CACHE_FORMAT, "sample_id": EXACT, "unknown": "SECRET-TEXT"}
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(GroundingRefused, match="not a readable") as caught:
        _load(tmp_path, None)
    assert "SECRET-TEXT" not in str(caught.value)


def test_a_parse_cache_error_from_the_checkout_is_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing() -> str:
        raise adapters.ParseCacheError("child source not found")

    monkeypatch.setattr(adapters, "child_source_digest", missing)
    with pytest.raises(GroundingRefused, match="child source"):
        grounding.load_texts(list(TEXTS), wanted=None, directory=tmp_path, image_hashes=IMAGES)


def test_record_text_hashes_read_from_the_notes() -> None:
    assert grounding.record_text_hashes(record()) == {s: _sha(t) for s, t in TEXTS.items()}
    assert grounding.record_text_hashes(record(name_texts=False)) is None


# --- the CLI and --verify ----------------------------------------------------------------------


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "parsed"
    folder.mkdir()
    for sid, text in TEXTS.items():
        _entry(folder, sid, text, CURRENT)
    images = tmp_path / "images.json"
    doc: dict[str, Any] = {
        "dataset": cord.DATASET,
        "revision": cord.REVISION,
        "images": IMAGES,
    }
    images.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setenv(adapters.ENV_IMAGE_HASHES, str(images))
    return folder


def _report_args(source: Path, cache: Path, out: Path) -> list[str]:
    return ["grounding-report", str(source), "--parse-cache", str(cache), "--out-dir", str(out)]


def _verify_args(report: Path, source: Path, cache: Path) -> list[str]:
    return ["grounding-report", "--verify", str(report), str(source), "--parse-cache", str(cache)]


def test_cli_writes_a_report_and_verify_reproduces_it(
    tmp_path: Path, cache: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _write(tmp_path / "eval-fixture.json", record())
    out = tmp_path / "out"
    assert main(_report_args(source, cache, out)) == 0
    [written] = out.glob("grounding-report-*.json")
    report = json.loads(written.read_text(encoding="utf-8"))
    assert report["record_format"] == grounding.RECORD_FORMAT
    assert report["complete"] is True
    assert report["source"]["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert report["source"]["path"] is None  # outside the repo: no local path recorded
    assert report["versions"]["rules_version"] == rules.RULES_VERSION
    assert report["versions"]["classes_version"] == grounding.CLASSES_VERSION
    assert report["text"]["all_match_checkout"]
    assert "labels unaudited" in capsys.readouterr().out
    verify = _verify_args(written, source, cache)
    assert main(verify) == 0
    assert main([*verify, "--parser-version", CURRENT]) == 2
    report["summary"]["tolerant"]["accepted"]["per_repeat"] = [0, 0, 0]
    _write(written, report)
    assert main(verify) == 1


def _as_v1(report: Mapping[str, Any]) -> dict[str, Any]:
    """The report as `grounding-report-v1` wrote it: no v2 keys anywhere."""
    added = ("other_rule_by_rule", "line_amount_items")

    def strip(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: strip(v) for k, v in value.items() if k not in added}
        if isinstance(value, list):
            return [strip(v) for v in value]
        return value

    return {**strip(report), "record_format": "grounding-report-v1"}


def test_a_v1_report_still_reads_but_never_verifies(
    tmp_path: Path, cache: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _write(tmp_path / "eval-fixture.json", record())
    report = grounding.build_report(
        source, grounding.texts_for(record(), cache, None), now=NOW, git=lambda: GIT
    )
    assert report["record_format"] == grounding.RECORD_FORMAT == "grounding-report-v2"
    assert "other_rule_by_rule" in report["summary"]
    lines = grounding.summary_lines(report)
    assert any("other-rule fields by rule" in line for line in lines)
    assert any("line items failing line_amount" in line for line in lines)
    old = _as_v1(report)
    assert "line_amount_items" not in old["repeats"][0]["documents"][0]["exact"]
    old_lines = grounding.summary_lines(old)
    assert old_lines[0].startswith(report["run_id"])
    assert not any("by rule" in line or "line_amount" in line for line in old_lines)
    # Its versions even match this tree's here, yet it is refused: v1 was made by other source.
    path = _write(tmp_path / "old.json", old)
    assert main(_verify_args(path, source, cache)) == 2
    assert "grounding-report-v1 report" in capsys.readouterr().err
    _write(path, {**old, "record_format": "grounding-report-v0"})
    assert main(_verify_args(path, source, cache)) == 2
    assert "not a grounding-report-v2 report" in capsys.readouterr().err


def test_the_committed_v1_reports_still_read() -> None:
    found = sorted(harness.RUNS_DIR.glob("grounding-report-*.json"))
    assert found
    for path in found:
        report = json.loads(path.read_text(encoding="utf-8"))
        if report["record_format"] != "grounding-report-v1":
            continue
        assert grounding.summary_lines(report)[0].startswith(report["run_id"])
        # Made under an earlier rules source (this module is part of it): refused, not a crash.
        with pytest.raises(GroundingRefused, match="not reproducible"):
            grounding.verify(report, path, texts())


def test_cli_refuses_a_partial_report_unless_allowed(
    tmp_path: Path, cache: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    next(cache.glob(f"{OCR}.*.json")).unlink()
    source = _write(tmp_path / "eval-fixture.json", record())
    out = tmp_path / "out"
    assert main(_report_args(source, cache, out)) == 2
    assert "--allow-missing" in capsys.readouterr().err
    assert main([*_report_args(source, cache, out), "--allow-missing"]) == 0
    [written] = out.glob("grounding-report-*.json")
    report = json.loads(written.read_text(encoding="utf-8"))
    assert (report["complete"], report["samples_left_out"]) == (False, [OCR])


def test_verify_refuses_a_changed_source_or_changed_texts(
    tmp_path: Path, cache: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _write(tmp_path / "eval-fixture.json", record())
    report = grounding.build_report(
        source, grounding.texts_for(record(), cache, None), now=NOW, git=lambda: GIT
    )
    path = _write(tmp_path / "report.json", report)
    _write(source, record(run_id="eval-fixture-other"))
    assert main(_verify_args(path, source, cache)) == 2
    assert "source record differs" in capsys.readouterr().err
    _write(source, record())
    report["source"]["sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
    report["text"]["samples"][OCR]["sha256"] = "0" * 64
    _write(path, report)
    assert main(_verify_args(path, source, cache)) == 2
    assert "texts differ" in capsys.readouterr().err


def test_verify_refuses_a_report_of_other_rules(
    tmp_path: Path, cache: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _write(tmp_path / "eval-fixture.json", record())
    report = grounding.build_report(
        source, grounding.texts_for(record(), cache, None), now=NOW, git=lambda: GIT
    )
    report["versions"]["rules_source_sha256"] = "0" * 64
    path = _write(tmp_path / "report.json", report)
    assert main(_verify_args(path, source, cache)) == 2
    assert "not reproducible" in capsys.readouterr().err


def test_cli_refuses_a_text_mode_record(
    tmp_path: Path, cache: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _write(tmp_path / "eval-fixture.json", record(input_mode="text-first"))
    assert main(_report_args(source, cache, tmp_path)) == 2
    assert "refused" in capsys.readouterr().err
    assert not list(tmp_path.glob("grounding-report-*.json"))
