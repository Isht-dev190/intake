"""Label audit (3.1, `intake_evals.audit`) and opt-in label exclusions (`label_exclusions`).

Every label here is synthetic, hand-written in CORD v2's `gt_parse` shape; none is copied from
CORD and none is a result.
"""

from __future__ import annotations

import json
import sys
import types
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from gate_fixtures import scripted_record

from intake_evals import audit, harness, label_exclusions
from intake_evals.__main__ import main
from intake_evals.cord import (
    REVISION,
    Overlay,
    load_overlay,
    load_split,
    split_dir,
    write_split,
)
from intake_evals.gate import SKIP_NO_BASELINE, unrecorded_extraction_changes
from intake_evals.harness import write_record
from intake_evals.types import Prediction, Sample
from intake_schemas.receipt import Receipt

NOW = datetime(2026, 12, 27, 9, 0, 0, tzinfo=UTC)
GIT = ("abc1234", True)
CONSISTENT: Mapping[str, Any] = {
    "menu": [
        {"nm": "KOPI TEST", "cnt": "2", "unitprice": "12.500", "price": "25.000"},
        {"nm": "ROTI TEST", "cnt": "1", "price": "1.500,00"},
    ],
    "sub_total": {"subtotal_price": "26.500", "tax_price": "2.650", "service_price": "1.325"},
    "total": {"total_price": "30.475", "cashprice": "50.000", "changeprice": "19.525"},
}
# One label per outcome the record must count: inconsistent, ambiguous, parse_ours, consistent.
INCONSISTENT_GT: Mapping[str, Any] = {
    "menu": [{"nm": "A TEST", "price": "10.000"}, {"nm": "B TEST", "price": "5.000"}],
    "sub_total": {"subtotal_price": "16.000"},
    "total": {"total_price": "16.000"},
}
TAX_INCLUSIVE_GT: Mapping[str, Any] = {
    "menu": {"nm": "C TEST", "cnt": "1", "price": "11.000"},
    "sub_total": {"subtotal_price": "10.000", "tax_price": "1.000"},
    "total": {"total_price": "11.000"},
}
UNIT_GT: Mapping[str, Any] = {
    "menu": {"nm": "D TEST", "cnt": "1Pcs", "price": "8.000"},
    "total": {"total_price": "8.000"},
}


def _ground_truth(gt_parse: Mapping[str, Any], image_id: int = 1) -> str:
    return json.dumps(
        {"gt_parse": gt_parse, "meta": {"version": "synthetic", "image_id": image_id}},
        ensure_ascii=False,
    )


def _doc(gt_parse: Mapping[str, Any]) -> dict[str, Any]:
    return audit.audit_document(audit.LabelRow("cord-v2-dev-0001", "dev", _ground_truth(gt_parse)))


def _found(doc: Mapping[str, Any], check: str) -> list[tuple[str, list[str]]]:
    return [(f["class"], f["explanations"]) for f in doc["findings"] if f["check"] == check]


def _snapshot(root: Path, rows: Mapping[str, list[Mapping[str, Any]]] | None = None) -> Path:
    """A synthetic unpacked snapshot named after the pinned revision."""
    rows = rows or {
        "dev": [CONSISTENT, INCONSISTENT_GT, TAX_INCLUSIVE_GT],
        "test": [UNIT_GT, CONSISTENT],
    }
    for split, labels in rows.items():
        write_split(
            ((b"\x89PNG\r\n\x1a\nx", _ground_truth(gt, i)) for i, gt in enumerate(labels)),
            split,  # type: ignore[arg-type]
            split_dir(split, root),  # type: ignore[arg-type]
        )
    return root / REVISION


def _record(snapshot: Path) -> dict[str, Any]:
    return audit.run_audit(snapshot, now=NOW, git=lambda: GIT)


# --- checks -----------------------------------------------------------------------------------


def test_a_consistent_label_has_no_finding_and_every_check_runs() -> None:
    doc = _doc(CONSISTENT)
    assert doc["findings"] == [] and doc["skipped"] == []
    assert doc["label_sha256"] == audit.label_sha256(_ground_truth(CONSISTENT))


@pytest.mark.parametrize(
    ("section", "key", "value", "cls", "why", "scored_as"),
    [
        ("total", "cashprice", "*50.000", audit.PARSE_OURS, "printed_symbol", "text"),
        ("total", "changeprice", ":19.525", audit.PARSE_OURS, "printed_symbol", "text"),
        ("sub_total", "tax_price", ["2.650", "2.650"], audit.PARSE_OURS, "joined_equal_amounts",
         "text"),
        # Two boxes joined by mapping rule 3 read as one wrong amount (norm-v1 drops whitespace).
        ("sub_total", "tax_price", ["2.650", "0"], audit.AMBIGUOUS, "joined_different_amounts",
         "amount"),
        ("sub_total", "tax_price", "-", audit.AMBIGUOUS, "no_digits", "text"),
        ("sub_total", "discount_price", "Diskon(0%)", audit.PARSE_LABEL, "text_in_amount", "text"),
    ],
)  # fmt: skip
def test_amounts_norm_v1_cannot_read_are_classified(
    section: str, key: str, value: object, cls: str, why: str, scored_as: str
) -> None:
    gt = json.loads(json.dumps(CONSISTENT))
    gt[section][key] = value
    doc = _doc(gt)
    (finding,) = [f for f in doc["findings"] if f["check"] == "amount_format"]
    assert (finding["class"], finding["explanations"]) == (cls, [why])
    assert finding["scored_as"]["as"] == scored_as
    # The arithmetic never reads a misread or unreadable amount: its check is skipped instead.
    if key == "tax_price" and why != "joined_equal_amounts":
        assert {"check": "total_arithmetic", "reason": "tax_unreadable"} in doc["skipped"]
    if why == "joined_equal_amounts":
        assert _found(doc, "total_arithmetic") == []


def test_a_quantity_with_a_unit_is_our_normaliser_not_the_label() -> None:
    doc = _doc(UNIT_GT)
    assert _found(doc, "amount_format") == [(audit.PARSE_OURS, ["quantity_with_unit"])]
    assert doc["findings"][0]["fields"] == {"line_items[0].quantity": "1Pcs"}


def test_items_that_do_not_sum_to_the_subtotal_are_inconsistent() -> None:
    doc = _doc(INCONSISTENT_GT)
    (finding,) = doc["findings"]
    assert finding["check"] == "items_vs_subtotal" and finding["class"] == audit.INCONSISTENT
    assert (finding["expected"], finding["labelled"], finding["difference"]) == (
        "15000",
        "16000",
        "1000",
    )
    assert finding["fields"]["subtotal"] == "16.000"


def test_tax_inclusive_prices_are_ambiguous_not_inconsistent() -> None:
    assert _found(_doc(TAX_INCLUSIVE_GT), "items_vs_subtotal") == [
        (audit.AMBIGUOUS, ["tax_inclusive"])
    ]


def test_sub_item_prices_the_mapping_drops_can_reconcile_the_subtotal() -> None:
    gt = {
        "menu": {
            "nm": "E TEST",
            "cnt": "1",
            "price": "19.000",
            "sub": {"nm": "X", "price": "1.000"},
        },
        "sub_total": {"subtotal_price": "20.000"},
        "total": {"total_price": "20.000"},
    }
    assert _found(_doc(gt), "items_vs_subtotal") == [(audit.AMBIGUOUS, ["with_sub_item_prices"])]


@pytest.mark.parametrize(
    ("total", "expected"),
    [
        ("30.000", [(audit.AMBIGUOUS, ["rounding:100"])]),  # 29.972 rounded up to 100
        ("29.973", [(audit.AMBIGUOUS, ["rounding:1"])]),
        ("30.700", [(audit.INCONSISTENT, [])]),  # negative: no rounding explains 728
    ],
)
def test_total_arithmetic_allows_documented_rounding_only(
    total: str, expected: list[tuple[str, list[str]]]
) -> None:
    gt = {
        "menu": {"nm": "F TEST", "cnt": "1", "price": "27.272"},
        "sub_total": {"subtotal_price": "27.272", "tax_price": "2.700"},
        "total": {"total_price": total},
    }
    assert _found(_doc(gt), "total_arithmetic") == expected


@pytest.mark.parametrize(
    ("total", "extra", "expected"),
    [
        ("45.500", {"changeprice": "-4.500"}, [(audit.AMBIGUOUS, ["change_sign"])]),
        ("57.500", {"cashprice": "7.500", "changeprice": "0", "total_etc": "50.000"},
         [(audit.AMBIGUOUS, ["with_total_etc"])]),
        ("45.500", {"changeprice": "5.000"}, [(audit.INCONSISTENT, [])]),
    ],
)  # fmt: skip
def test_payment_arithmetic(
    total: str, extra: Mapping[str, str], expected: list[tuple[str, list[str]]]
) -> None:
    gt = {
        "menu": {"nm": "G TEST", "cnt": "1", "price": total},
        "total": {"total_price": total, "cashprice": "50.000", **extra},
    }
    assert _found(_doc(gt), "payment_arithmetic") == expected


@pytest.mark.parametrize(
    ("price", "expected"),
    [
        ("12.000", [(audit.INCONSISTENT, [])]),
        ("5.000", [(audit.AMBIGUOUS, ["price_is_unit_price"])]),
        ("10.000", []),
    ],
)
def test_line_arithmetic(price: str, expected: list[tuple[str, list[str]]]) -> None:
    gt = {"menu": {"nm": "H TEST", "cnt": "2", "unitprice": "5.000", "price": price}}
    assert _found(_doc(gt), "line_arithmetic") == expected


def test_a_repeated_item_is_ambiguous_and_can_explain_the_subtotal() -> None:
    gt = {
        "menu": [{"nm": "I TEST", "price": "5.000"}, {"nm": "i test.", "price": "5.000"}],
        "sub_total": {"subtotal_price": "5.000"},
        "total": {"total_price": "5.000"},
    }
    doc = _doc(gt)
    assert _found(doc, "duplicate_items") == [(audit.AMBIGUOUS, ["repeated_item:2"])]
    assert _found(doc, "items_vs_subtotal") == [(audit.AMBIGUOUS, ["without_duplicate_items"])]


def test_a_missing_total_is_ambiguous_and_skips_the_total_check() -> None:
    doc = _doc({"menu": {"nm": "J TEST", "price": "5.000"}, "sub_total": {"subtotal_price": "5"}})
    assert (audit.AMBIGUOUS, ["no_total"]) in _found(doc, "missing_fields")
    assert {"check": "total_arithmetic", "reason": "no_total"} in doc["skipped"]


def test_a_key_labelled_twice_with_different_values_is_the_labels_and_stops_the_checks() -> None:
    gt = {"total": [{"total_price": "5.000"}, {"total_price": "6.000"}]}
    doc = _doc(gt)
    assert doc["findings"] == [
        {
            "check": "mapping",
            "class": audit.PARSE_LABEL,
            "fields": {},
            "explanations": ["conflicting_duplicate_key"],
        }
    ]
    assert {s["check"] for s in doc["skipped"]} == set(audit.CHECKS[1:])


# --- the record -------------------------------------------------------------------------------


def test_record_states_provenance_inputs_and_counts_from_its_documents(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    record = _record(snapshot)
    assert record["record_format"] == audit.RECORD_FORMAT
    assert record["run_id"].startswith("label-audit-20261227-090000-000-")
    assert (record["pipeline_sha"], record["working_tree_dirty"]) == GIT
    assert record["check_version"] == audit.CHECK_VERSION
    assert record["dataset_revision"] == REVISION
    overlay = load_overlay()
    assert record["overlay"] == {
        "version": overlay.version,
        "sha256": overlay.sha256(),
        "audited": overlay.audited,
        "applied": False,
    }
    labels = snapshot / "dev" / "labels.jsonl"
    assert record["inputs"]["dev"]["labels_sha256"] == audit._sha256_file(labels)
    assert record["inputs"]["dev"]["rows"] == 3
    # No parquet in a synthetic snapshot: recorded as not hashed, never as the manifest's value.
    assert all(p["sha256"] is None for p in record["inputs"]["dev"]["parquet"])
    assert "CC BY 4.0" in record["attribution"]
    summary = record["summary"]
    assert summary["documents"] == {"dev": 3, "test": 2}
    assert summary["documents_with_findings"]["dev"] == {
        "inconsistent": 1,
        "ambiguous": 1,
        "parse_ours": 0,
        "parse_label": 0,
        "any": 2,
    }
    assert summary["documents_with_findings"]["test"]["parse_ours"] == 1
    assert summary["exclusion_candidates"] == {"dev": 1, "test": 0}
    (candidate,) = record["exclusion_candidates"]
    assert candidate["id"] == "cord-v2-dev-0001"
    assert candidate["checks"] == ["items_vs_subtotal"]
    assert candidate["label_sha256"] == audit.label_sha256(_ground_truth(INCONSISTENT_GT, 1))
    assert summary["checks_run"]["dev"]["mapping"] == 3


def test_the_audit_is_deterministic_and_verify_catches_an_edit(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    first, second = _record(snapshot), _record(snapshot)
    for key in ("documents", "summary", "exclusion_candidates", "inputs"):
        assert first[key] == second[key]
    assert audit.verify(first, snapshot) == []
    edited = json.loads(json.dumps(first))
    edited["documents"][1]["findings"] = []
    assert audit.verify(edited, snapshot) == ["documents"]


def test_verify_refuses_another_check_version_or_other_labels(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    record = _record(snapshot)
    with pytest.raises(audit.AuditRefused, match="check version"):
        audit.verify({**record, "check_version": "label-audit-v0"}, snapshot)
    labels = snapshot / "dev" / "labels.jsonl"
    labels.write_text(labels.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(audit.AuditRefused, match="labels differ"):
        audit.verify(record, snapshot)


def test_audit_refuses_without_a_sha_or_on_another_snapshot(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    with pytest.raises(audit.AuditRefused, match="git"):
        audit.run_audit(snapshot, git=lambda: ("unknown", True))
    other = tmp_path / "elsewhere"
    other.mkdir()
    with pytest.raises(audit.AuditRefused, match="named"):
        audit.run_audit(other, git=lambda: GIT)


# --- after the overlay (follow-up 191) ---------------------------------------------------------


def _overlay(**changes: Any) -> Overlay:
    base = load_overlay().model_dump(mode="json")
    return Overlay.model_validate(
        {
            **base,
            "version": "v-test",
            "corrections": [
                {
                    "id": "cord-v2-dev-0001",
                    "path": "subtotal",
                    "was": "16.000",
                    "value": "15.000",
                    "reason": "synthetic (test)",
                },
                {
                    "id": "cord-v2-dev-0001",
                    "path": "total",
                    "was": "16.000",
                    "value": "15.000",
                    "reason": "synthetic (test)",
                },
            ],
            "exclusions": [{"id": "cord-v2-test-0000", "reason": "synthetic (test)"}],
            **changes,
        }
    )


def test_the_audit_after_the_overlay_reads_corrected_labels_and_leaves_exclusions_out(
    tmp_path: Path,
) -> None:
    snapshot = _snapshot(tmp_path)
    overlay = _overlay()
    record = audit.run_audit(
        snapshot, now=NOW, git=lambda: GIT, apply_overlay=True, overlay=overlay
    )
    assert record["overlay"] == {
        "version": "v-test",
        "sha256": overlay.sha256(),
        "audited": overlay.audited,
        "applied": True,
        "excluded": ["cord-v2-test-0000"],
    }
    assert "overlay v-test applied" in record["attribution"]
    # The corrected label is consistent now; the excluded one is not audited at all.
    corrected = next(d for d in record["documents"] if d["id"] == "cord-v2-dev-0001")
    assert corrected["findings"] == [] and corrected["overlay_corrections"] == ["subtotal", "total"]
    assert record["exclusion_candidates"] == []
    assert record["summary"]["documents"] == {"dev": 3, "test": 1}
    assert any(
        "labels after overlay v-test (1 excluded)" in line for line in audit.summary_lines(record)
    )
    # The same labels as released still show the finding (the default mode is unchanged).
    released = _record(snapshot)
    assert released["overlay"]["applied"] is False
    assert [c["id"] for c in released["exclusion_candidates"]] == ["cord-v2-dev-0001"]
    # Verify re-runs each the way it was made.
    assert audit.verify(record, snapshot, overlay) == []
    assert audit.verify(released, snapshot) == []


def test_verify_refuses_an_overlay_record_when_the_overlay_changed(tmp_path: Path) -> None:
    """Negative: a record made after one overlay is not re-run after another."""
    snapshot = _snapshot(tmp_path)
    record = audit.run_audit(
        snapshot, now=NOW, git=lambda: GIT, apply_overlay=True, overlay=_overlay()
    )
    with pytest.raises(audit.AuditRefused, match="not reproducible here"):
        audit.verify(record, snapshot, _overlay(exclusions=[]))


def test_a_correction_that_does_not_apply_refuses_the_audit(tmp_path: Path) -> None:
    """Negative: an overlay whose `was` no longer matches is the overlay's error, not a finding."""
    snapshot = _snapshot(tmp_path)
    stale = _overlay(
        corrections=[
            {
                "id": "cord-v2-dev-0001",
                "path": "total",
                "was": "99.000",
                "value": "1",
                "reason": "synthetic (test)",
            }
        ]
    )
    with pytest.raises(audit.AuditRefused, match="correction does not apply"):
        audit.run_audit(snapshot, now=NOW, git=lambda: GIT, apply_overlay=True, overlay=stale)


@pytest.mark.parametrize(
    ("changes", "named"),
    [
        ({"exclusions": [{"id": "cord-v2-dev-0099", "reason": "synthetic (test)"}]}, "exclusion"),
        (
            {
                "corrections": [
                    {
                        "id": "cord-v2-test-0042",
                        "path": "total",
                        "was": "1",
                        "value": "2",
                        "reason": "synthetic (test)",
                    }
                ]
            },
            "correction of total",
        ),
    ],
)
def test_an_overlay_entry_that_matches_no_audited_document_refuses_the_audit(
    tmp_path: Path, changes: dict[str, Any], named: str
) -> None:
    """Negative (follow-up 191): a typo'd or stale id would correct or exclude nothing, unseen."""
    snapshot = _snapshot(tmp_path)
    overlay = _overlay(**changes)
    with pytest.raises(audit.AuditRefused, match=f"match no audited document.*{named}"):
        audit.run_audit(snapshot, now=NOW, git=lambda: GIT, apply_overlay=True, overlay=overlay)
    # An entry of a split this audit does not read is outside it, not refused.
    if "exclusions" in changes:
        test_only = audit.run_audit(
            snapshot, ["test"], now=NOW, git=lambda: GIT, apply_overlay=True, overlay=overlay
        )
        assert test_only["overlay"]["excluded"] == []


def test_cli_overlay_mode_writes_its_record_and_refuses_an_exclusion_list(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshot = _snapshot(tmp_path)
    runs = tmp_path / "runs"
    base = ["audit-labels", "--snapshot", str(snapshot), "--out-dir", str(runs), "--overlay"]
    assert main(base) == 0
    (path,) = runs.glob("label-audit-*.json")
    record = audit.load_record(path)
    assert record["overlay"]["applied"] is True  # the committed overlay v0: nothing changes
    assert record["overlay"]["excluded"] == []
    assert main(["audit-labels", "--snapshot", str(snapshot), "--verify", str(path)]) == 0
    out = tmp_path / "list.json"
    assert main([*base, "--exclusions-out", str(out), "--exclusions-version", "v9"]) == 2
    assert "not with --overlay" in capsys.readouterr().err
    assert not out.exists()


def test_a_record_is_never_overwritten(tmp_path: Path) -> None:
    record = _record(_snapshot(tmp_path))
    audit.write_record(record, tmp_path / "runs")
    with pytest.raises(FileExistsError):
        audit.write_record(record, tmp_path / "runs")


def test_cli_writes_the_record_and_the_list_then_verifies(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshot = _snapshot(tmp_path)
    runs, configs = tmp_path / "runs", tmp_path / "configs"
    out = configs / "label-exclusions-v1.json"
    args = ["audit-labels", "--snapshot", str(snapshot), "--out-dir", str(runs)]
    assert main([*args, "--exclusions-out", str(out), "--exclusions-version", "v1"]) == 0
    printed = capsys.readouterr().out
    (path,) = runs.glob(audit.RECORD_GLOB)
    assert "dev: 3 documents; with a finding: 2" in printed
    assert "labels unaudited" in printed
    exclusions = label_exclusions.load("v1", configs)
    record = audit.load_record(path)
    assert exclusions.source_run_id == record["run_id"]
    assert [e.id for e in exclusions.entries] == ["cord-v2-dev-0001"]
    assert main(["audit-labels", "--snapshot", str(snapshot), "--verify", str(path)]) == 0
    edited = {**record, "summary": {**record["summary"], "documents": {"dev": 0, "test": 0}}}
    path.write_text(json.dumps(edited), encoding="utf-8")
    assert main(["audit-labels", "--snapshot", str(snapshot), "--verify", str(path)]) == 1
    assert "DIFFER (summary)" in capsys.readouterr().out
    # Negative: one of the two exclusion flags alone is refused, and nothing is written.
    assert main([*args, "--exclusions-version", "v2"]) == 2
    assert len(list(runs.glob(audit.RECORD_GLOB))) == 1


# --- exclusions -------------------------------------------------------------------------------


def _list(snapshot: Path, directory: Path, version: str = "v9") -> label_exclusions.LabelExclusions:
    exclusions = label_exclusions.from_record(_record(snapshot), version)
    label_exclusions.write(exclusions, label_exclusions.path_for(version, directory))
    return exclusions


def test_loaded_samples_carry_the_label_sha256_the_list_keys_on(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    exclusions = _list(snapshot, tmp_path / "configs")
    dev = load_split("dev", root=tmp_path)
    rows = {r.id: r for r in audit.read_rows("dev", snapshot)}
    assert all(s.label_sha256 == rows[s.id].label_sha256 for s in dev.samples)
    kept, excluded = label_exclusions.apply(dev.samples, exclusions)
    assert excluded == ["cord-v2-dev-0001"]
    assert [s.id for s in kept] == ["cord-v2-dev-0000", "cord-v2-dev-0002"]


def test_an_entry_never_applies_to_another_label(tmp_path: Path) -> None:
    exclusions = _list(_snapshot(tmp_path), tmp_path / "configs")
    changed = Sample("cord-v2-dev-0001", "dev", Path("x"), Receipt(), "0" * 64)
    unknown = Sample("cord-v2-dev-0001", "dev", Path("x"), Receipt())
    for sample in (changed, unknown):
        with pytest.raises(label_exclusions.LabelExclusionError, match="not the one"):
            label_exclusions.apply([sample], exclusions)


def test_exclusions_are_off_by_default(tmp_path: Path) -> None:
    samples = [Sample("cord-v2-dev-0001", "dev", Path("x"), Receipt(), "0" * 64)]
    assert label_exclusions.exclusion_fields(None, None, samples) == (samples, {})
    assert harness.RunConfig("n", "p", "rules", "rules", False, "dev").label_exclusions is None
    with pytest.raises(label_exclusions.LabelExclusionError, match="without"):
        label_exclusions.exclusion_fields(None, "a" * 64, samples)
    with pytest.raises(label_exclusions.LabelExclusionError, match="v<number>"):
        label_exclusions.exclusion_fields("../gate", None, samples)


def test_exclusions_are_refused_on_the_test_split(tmp_path: Path) -> None:
    """Negative (review of 2026-12-27): until follow-up 188 is decided, an automated list never
    curates the test split, so a published result can't be improved by dropping documents."""
    samples = [Sample("cord-v2-test-0071", "test", Path("x"), Receipt(), "0" * 64)]
    with pytest.raises(label_exclusions.LabelExclusionError, match="test split"):
        label_exclusions.exclusion_fields("v1", None, samples, tmp_path)


def test_a_list_for_another_revision_or_with_a_repeated_id_is_refused(tmp_path: Path) -> None:
    exclusions = _list(_snapshot(tmp_path), tmp_path / "a")
    with pytest.raises(label_exclusions.LabelExclusionError, match="are for"):
        label_exclusions.check(exclusions.model_copy(update={"revision": "0" * 40}))
    entries = exclusions.entries * 2
    with pytest.raises(label_exclusions.LabelExclusionError, match="twice"):
        label_exclusions.check(exclusions.model_copy(update={"entries": entries}))


def test_a_run_with_label_exclusions_drops_and_records_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshot = _snapshot(tmp_path)
    configs = tmp_path / "configs"
    exclusions = _list(snapshot, configs)
    monkeypatch.setattr(label_exclusions, "CONFIG_DIR", configs)
    dev = load_split("dev", root=tmp_path)

    def extractor() -> Any:
        return lambda s: Prediction(s.id, s.truth, 0.25, Decimal(0), None, model_served="x")

    module = types.ModuleType("stub_label_exclusions")
    module.samples = lambda: list(dev.samples)  # type: ignore[attr-defined]
    module.extractor = extractor  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module.__name__, module)
    fixture = Path(__file__).parent / "fixtures" / "gate" / "rules-synthetic.json"
    config = {**json.loads(fixture.read_text(encoding="utf-8")), "label_exclusions": "v9"}
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    out = tmp_path / "runs"
    args = ["run", "--config", str(config_path), "--samples", f"{module.__name__}:samples"]
    args += ["--extractor", f"{module.__name__}:extractor", "--out-dir", str(out)]
    assert main(args) == 0
    (path,) = out.glob("eval-*.json")
    record = json.loads(path.read_text(encoding="utf-8"))
    assert [s["id"] for s in record["samples"]] == ["cord-v2-dev-0000", "cord-v2-dev-0002"]
    configuration = record["configuration"]
    assert configuration["label_exclusions"] == "v9"
    assert configuration["label_exclusions_sha256"] == exclusions.sha256()
    assert "1 of 3 samples excluded (cord-v2-dev-0001)" in configuration["notes"]
    # Negative: a recorded sha256 that is not the list's stops the run before any call.
    config_path.write_text(json.dumps({**config, "label_exclusions_sha256": "f" * 64}), "utf-8")
    with pytest.raises(SystemExit, match="label_exclusions_sha256"):
        main(args)
    capsys.readouterr()


# --- gate-ci and gate-changes ignore audit records ------------------------------------------


def test_gate_ci_and_gate_changes_ignore_label_audit_records(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = tmp_path / "runs"
    audit.write_record(_record(_snapshot(tmp_path)), runs)
    real = {"purpose": "selection only (dev)", "dataset": "cord-v2", "dataset_revision": REVISION}
    write_record(scripted_record("eval-good", {}, **real), runs)
    gate = tmp_path / "gate.json"
    gate.write_text(json.dumps({"tolerance": "0", "baselines": []}), encoding="utf-8")
    assert main(["gate-ci", "--config", str(gate), "--runs-dir", str(runs)]) == 0
    out = capsys.readouterr().out
    assert "eval gate: re-scored 1 eval record(s) in runs/" in out
    assert SKIP_NO_BASELINE in out and "label-audit" not in out
    assert harness.stopped_records(runs) == []
    (path,) = runs.glob(audit.RECORD_GLOB)
    with pytest.raises(ValueError, match="not an eval-run-v1 record"):
        harness.load_record(path)
    added = ("A", f"docs/runs/{path.name}")
    prompt = "apps/api/src/intake_api/extract.py"
    assert unrecorded_extraction_changes([("M", prompt), added]) == [prompt]


def test_committed_audit_records_and_lists_agree() -> None:
    """Every committed list names a committed audit record and holds exactly its candidates."""
    records = {
        r["run_id"]: r for r in map(audit.load_record, harness.RUNS_DIR.glob(audit.RECORD_GLOB))
    }
    for record in records.values():
        assert record["check_version"] == audit.CHECK_VERSION
        assert record["dataset_revision"] == REVISION
    for path in label_exclusions.CONFIG_DIR.glob("label-exclusions-*.json"):
        version = path.stem.removeprefix("label-exclusions-")
        exclusions = label_exclusions.load(version)
        assert exclusions.source_run_id in records, f"{path.name} cites no committed record"
        expected = label_exclusions.from_record(records[exclusions.source_run_id], version)
        assert exclusions == expected
