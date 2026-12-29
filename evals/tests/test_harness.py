import copy
import json
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from intake_evals import harness
from intake_evals.__main__ import main
from intake_evals.harness import (
    NotRescorable,
    RunConfig,
    UnknownVersion,
    check_comparable,
    compute_results,
    load_record,
    mode_result,
    rescore,
    run_eval,
    summary_lines,
    write_record,
)
from intake_evals.types import Prediction, Sample
from intake_schemas.receipt import LineItem, Receipt

NOW = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)

SAMPLES = [
    Sample(
        "dev-0001",
        "dev",
        Path("unused-1.png"),
        Receipt(line_items=[LineItem(name="Tea", price="5.000")], total="5.000"),
    ),
    Sample("dev-0002", "dev", Path("unused-2.png"), Receipt(subtotal="10.000", total="11.000")),
]

CONFIG = RunConfig(
    name="fake/text-first",
    purpose="test fixture (not a result)",
    provider="fake",
    input_mode="text-first",
    thinking=False,
    split="dev",
    model_requested="fake-model",
    sample_seed=7,
    repeats=3,
)


def ticking_clock() -> Callable[[], float]:
    ticks: Iterator[float] = iter(float(i) for i in range(1000))
    return lambda: next(ticks)


def scripted_extractor() -> Callable[[Sample], Prediction]:
    """Correct on dev-0001 always; on dev-0002 right in repeat 1 only; raises once."""
    calls: dict[str, int] = {}

    def extract(sample: Sample) -> Prediction:
        n = calls[sample.id] = calls.get(sample.id, 0) + 1
        if sample.id == "dev-0001":
            return Prediction(
                sample.id, sample.truth, 0.5, Decimal(0), None, 100, 20, "fake@sha256:x"
            )
        if n == 3:
            raise RuntimeError("document text that must not reach the record")
        total = "11.000" if n == 1 else "12.000"
        receipt = Receipt(subtotal="10,000", total=total)
        return Prediction(sample.id, receipt, 1.5, Decimal("0.001"), None, 120, 30, "fake@sha256:x")

    return extract


def record() -> dict[str, object]:
    return run_eval(
        CONFIG,
        SAMPLES,
        scripted_extractor(),
        now=NOW,
        git=lambda: ("abc1234", False),
        clock=ticking_clock(),
    )


def test_record_has_provenance_and_computed_results() -> None:
    rec = record()
    assert re.fullmatch(r"eval-20261224-120000-000-[0-9a-f]{4}", rec["run_id"])
    assert rec["pipeline_sha"] == "abc1234" and rec["working_tree_dirty"] is False
    assert rec["configuration"]["model_requested"] == "fake-model"  # type: ignore[index]
    assert rec["schema"]["version"] == "receipt-v2"  # type: ignore[index]
    assert len(rec["schema"]["sha256"]) == 64  # type: ignore[index]
    s = rec["results"]["summary"]  # type: ignore[index]
    # 3 scored fields per repeat. Repeat 1: 3/3; 2: 2/3 (wrong total); 3: 1/3 (failed call).
    per_repeat = [r["field_accuracy"]["value"] for r in rec["results"]["per_repeat"]]  # type: ignore[index]
    assert per_repeat == [1.0, 2 / 3, 1 / 3]
    assert s["field_accuracy"]["mean"] == {"num": 2, "den": 3, "value": 2 / 3}
    assert s["field_accuracy"]["spread"]["value"] == 2 / 3
    assert s["failed_calls"] == 1
    assert s["model_served"] == ["fake@sha256:x"]
    assert s["cost_usd"]["total"] == "0.002"
    assert s["input_tokens"]["reported_for"] == 5


def test_tokens_and_cost_carry_a_spread_across_repeats() -> None:
    """Follow-up 10: tokens and cost per doc vary across repeats, so the record keeps each
    repeat's value and the spread (best minus worst), as it does for accuracy."""
    rec = record()
    per_repeat = rec["results"]["per_repeat"]  # type: ignore[index]
    # dev-0001 reports 100/20 every repeat; dev-0002 120/30 in repeats 1 and 2, nothing in 3.
    assert [r["input_tokens_mean_per_doc"] for r in per_repeat] == [110, 110, 100]
    assert [r["output_tokens_mean_per_doc"] for r in per_repeat] == [25, 25, 20]
    assert [r["cost_usd_per_doc"] for r in per_repeat] == ["0.0005", "0.0005", "0"]
    s = rec["results"]["summary"]  # type: ignore[index]
    assert s["input_tokens"]["per_repeat_mean_spread"] == 10
    assert s["output_tokens"]["per_repeat_mean_spread"] == 5
    assert s["cost_usd"]["per_repeat_per_doc_spread"] == "0.0005"
    lines = summary_lines(rec)
    assert "per-repeat spread $0.0005" in lines[-3]
    assert "input_tokens: mean 108.0 per doc over 5 calls (per-repeat spread 10.0)" in lines[-2]


def test_a_repeat_with_no_token_counts_leaves_the_token_spread_undefined() -> None:
    """Negative: averaging only the repeats that reported tokens would hide a repeat with none."""
    calls: dict[str, int] = {}

    def extract(sample: Sample) -> Prediction:
        n = calls[sample.id] = calls.get(sample.id, 0) + 1
        tokens = (None, None) if n == 2 else (50, 5)
        return Prediction(sample.id, sample.truth, 0.1, Decimal(0), None, *tokens)

    rec = run_eval(CONFIG, SAMPLES, extract, now=NOW, git=lambda: ("abc1234", False))
    s = rec["results"]["summary"]
    assert s["input_tokens"]["per_repeat_mean_spread"] is None
    assert [r["input_tokens_mean_per_doc"] for r in rec["results"]["per_repeat"]] == [50, None, 50]
    assert "per-repeat spread undefined in a repeat" in summary_lines(rec)[-2]


def _versioned(version: str | None) -> Callable[[Sample], Prediction]:
    def extract(sample: Sample) -> Prediction:
        return Prediction(sample.id, sample.truth, 0.1, Decimal(0), None, pipeline_version=version)

    return extract


@pytest.mark.parametrize("version", [None, "abc1234", "abc1234def0"])
def test_a_prediction_from_the_runs_commit_is_recorded(version: str | None) -> None:
    rec = run_eval(CONFIG, SAMPLES, _versioned(version), now=NOW, git=lambda: ("abc1234", False))
    versions = {p["pipeline_version"] for r in rec["repeats"] for p in r["predictions"]}
    assert versions == {version}
    assert rescore(json.loads(json.dumps(rec)))[1]


@pytest.mark.parametrize("version", ["dev", "fff0000", "abc"])
def test_an_extraction_from_an_unpinned_or_other_pipeline_stops_the_run(version: str) -> None:
    """Follow-up 41: an extraction recorded with pipeline_version "dev" (the settings default)
    or another commit's SHA stops the run at its first call; no record comes out."""
    with pytest.raises(ValueError, match="pipeline_version"):
        run_eval(CONFIG, SAMPLES, _versioned(version), now=NOW, git=lambda: ("abc1234", False))


def test_a_result_run_without_a_git_sha_is_refused_before_any_call() -> None:
    """Negative: a non-fixture run that can't name its commit makes no call (follow-up 41)."""
    config = RunConfig(**{**CONFIG.__dict__, **SCREENING, "purpose": "selection only (dev)"})
    called: list[str] = []

    def extract(sample: Sample) -> Prediction:
        called.append(sample.id)
        return Prediction(sample.id, sample.truth, 0.1, Decimal(0), None)

    with pytest.raises(ValueError, match="pipeline SHA"):
        run_eval(config, SAMPLES, extract, now=NOW, git=lambda: ("unknown", True))
    assert called == []
    # A test fixture still runs without git (CI checkouts, the gate fixtures).
    assert run_eval(CONFIG, SAMPLES, extract, now=NOW, git=lambda: ("unknown", True))


def test_extractor_exception_is_recorded_without_its_message() -> None:
    text = json.dumps(record())
    assert "extractor raised RuntimeError" in text
    assert "must not reach the record" not in text


def test_round_trip_and_rescore_equals_original(tmp_path: Path) -> None:
    rec = record()
    path = write_record(rec, tmp_path)
    loaded = load_record(path)
    assert loaded == json.loads(json.dumps(rec))
    results, same = rescore(loaded)
    assert same
    assert results == rec["results"]


def test_rescore_detects_a_tampered_record(tmp_path: Path) -> None:
    loaded = load_record(write_record(record(), tmp_path))
    loaded["repeats"][1]["predictions"][1]["receipt"]["total"] = "11.000"
    _, same = rescore(loaded)
    assert not same


def test_never_overwrites_a_record(tmp_path: Path) -> None:
    rec = record()
    write_record(rec, tmp_path)
    with pytest.raises(FileExistsError):
        write_record(rec, tmp_path)


def test_runs_started_in_the_same_millisecond_both_write(tmp_path: Path) -> None:
    first, second = record(), record()  # both started at NOW exactly
    assert first["run_id"] != second["run_id"]
    assert write_record(first, tmp_path) != write_record(second, tmp_path)
    assert len(list(tmp_path.glob("eval-*.json"))) == 2


def test_record_carries_the_cord_attribution() -> None:
    config = RunConfig(**{**CONFIG.__dict__, **SCREENING})
    text = run_eval(config, SAMPLES, scripted_extractor(), git=lambda: ("x", False))["attribution"]
    assert "CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/)" in text
    assert "revision `7f0115a`" in text and "overlay `v0`" in text
    assert "Recorded model outputs derived from CORD carry the same attribution" in text


@pytest.mark.parametrize(
    ("audited", "marker"),
    [(False, "labels unaudited"), (None, "labels unaudited"), (True, "labels audited")],
)
def test_summary_says_whether_labels_are_audited(audited: bool | None, marker: str) -> None:
    rec = record()
    rec["configuration"]["labels_audited"] = audited  # type: ignore[index]
    header = summary_lines(rec)[0]
    assert marker in header
    if audited is not True:
        assert "labels audited" not in header


def test_score_cli_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = write_record(record(), tmp_path)
    assert main(["score", str(path)]) == 0
    assert "equal the recorded results" in capsys.readouterr().out
    tampered = json.loads(path.read_text(encoding="utf-8"))
    tampered["results"]["summary"]["field_accuracy"]["mean"]["value"] = 0.99
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(tampered), encoding="utf-8")
    assert main(["score", str(bad)]) == 1


def test_mode_result_feeds_the_winner_rule() -> None:
    m = mode_result(record())
    assert m.name == "fake/text-first"
    assert m.mean == Fraction(2, 3) and m.spread == Fraction(2, 3)


# What the dev adapter fills in for a screening run (values are fixtures, not results).
SCREENING = {
    "dataset_revision": "7f0115a4b758a71d6473b8d085751692da2fef98",
    "overlay_version": "v0",
    "overlay_sha256": "a" * 64,
    "labels_audited": False,
}


def screening(name: str, provider: str, model: str, **config: object) -> dict[str, Any]:
    run_config = RunConfig(
        **{
            **CONFIG.__dict__,
            **SCREENING,
            "name": name,
            "provider": provider,
            "model_requested": model,
            **config,
        }
    )
    return run_eval(
        run_config, SAMPLES, scripted_extractor(), now=NOW, git=lambda: ("abc1234", False)
    )


def screening_set() -> list[dict[str, Any]]:
    return [
        screening("rules", "rules", "rules-baseline-v1"),
        screening("fake/text-first", "fake", "fake-model"),
        screening("fake/text-first-thinking", "fake", "fake-model", thinking=True),
    ]


def test_comparable_screening_records_pass() -> None:
    check_comparable(screening_set())


def _set(path: tuple[str, ...], value: object) -> Callable[[dict[str, Any]], None]:
    def change(rec: dict[str, Any]) -> None:
        holder = rec
        for key in path[:-1]:
            holder = holder[key]
        holder[path[-1]] = value

    return change


def _drop_sample(rec: dict[str, Any]) -> None:
    rec["samples"].pop()


def _change_truth(rec: dict[str, Any]) -> None:
    rec["samples"][0]["truth"]["total"] = "6.000"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (_set(("configuration", "split"), "test"), "split 'test'"),
        (_set(("configuration", "overlay_sha256"), None), "does not state overlay_sha256"),
        (_set(("configuration", "sample_seed"), None), "does not state sample_seed"),
        (_set(("configuration", "overlay_version"), "v1"), "differ in overlay_version"),
        (_set(("configuration", "overlay_sha256"), "b" * 64), "differ in overlay_sha256"),
        (_set(("configuration", "dataset_revision"), "0" * 40), "differ in dataset_revision"),
        (_set(("configuration", "sample_seed"), 8), "differ in sample_seed"),
        (_set(("metric_version",), "metric-v0"), "differ in metric_version"),
        (_set(("normalisation_version",), "norm-v0"), "differ in normalisation_version"),
        (_set(("schema", "sha256"), "c" * 64), "differ in schema sha256"),
        (_drop_sample, "differ in sample ids"),
        (_change_truth, "differ in truth labels"),
    ],
)
def test_incomparable_records_are_refused(
    change: Callable[[dict[str, Any]], None], message: str
) -> None:
    records = screening_set()
    change(records[1])
    with pytest.raises(ValueError, match=re.escape(message)):
        check_comparable(records)


def test_more_than_one_llm_model_is_refused() -> None:
    records = [*screening_set(), screening("other/text-first", "fake", "other-model")]
    with pytest.raises(ValueError, match="more than one model"):
        check_comparable(records)
    digest = copy.deepcopy(records[1])
    digest["configuration"].update(name="fake/other-digest", model_digest_requested="sha256:d")
    with pytest.raises(ValueError, match="more than one model"):
        check_comparable([records[0], records[1], digest])


def test_winner_cli_refuses_incomparable_records(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rules, model, _ = screening_set()
    paths = [str(write_record(r, tmp_path)) for r in (rules, model)]
    assert main(["winner", *paths]) == 0
    assert "winner:" in capsys.readouterr().out
    model["configuration"]["overlay_version"] = "v1"
    model["run_id"] += "-changed"
    changed = str(write_record(model, tmp_path))
    assert main(["winner", paths[0], changed]) == 2
    captured = capsys.readouterr()
    assert "refused" in captured.err and "differ in overlay_version" in captured.err
    assert "winner:" not in captured.out


def test_split_mismatch_and_wrong_sample_id_are_refused() -> None:
    with pytest.raises(ValueError, match="split"):
        run_eval(RunConfig(**{**CONFIG.__dict__, "split": "test"}), SAMPLES, scripted_extractor())

    def liar(sample: Sample) -> Prediction:
        return Prediction("other", None, 0.0, Decimal(0), "x")

    with pytest.raises(ValueError, match="answered"):
        run_eval(CONFIG, SAMPLES, liar, git=lambda: ("x", True))


def test_compute_results_rejects_incomplete_repeat() -> None:
    rec = record()
    rec["repeats"][0]["predictions"].pop()  # type: ignore[index]
    with pytest.raises(ValueError, match="cover"):
        compute_results(rec)


def test_winner_cli_marks_unaudited_labels_and_refuses_a_name_given_twice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rules, model, _ = screening_set()
    paths = [str(write_record(r, tmp_path)) for r in (rules, model)]
    assert main(["winner", *paths]) == 0
    out = capsys.readouterr().out
    assert all("(labels unaudited)" in line for line in out.splitlines() if "mean" in line)
    model["configuration"]["name"] = rules["configuration"]["name"]
    model["run_id"] += "-same-name"
    twice = str(write_record(model, tmp_path))
    assert main(["winner", paths[0], twice]) == 2
    captured = capsys.readouterr()
    assert "refused" in captured.err and "winner:" not in captured.out


# --- re-scoring is version-aware (review of 2026-12-26, Medium) -------------------------------


def _bump(monkeypatch: pytest.MonkeyPatch, what: str) -> None:
    """The code moves to a new version of `what`, as a legitimate metric.md change would, and
    lists the old one as retired in the same change."""
    if what == "metric":
        monkeypatch.setattr(harness, "RETIRED_METRIC_VERSIONS", {harness.METRIC_VERSION: "abc"})
        monkeypatch.setattr(harness, "METRIC_VERSION", "metric-v999")
    elif what == "normalisation":
        old = harness.NORMALISATION_VERSION
        monkeypatch.setattr(harness, "RETIRED_NORMALISATION_VERSIONS", {old: "abc"})
        monkeypatch.setattr(harness, "NORMALISATION_VERSION", "norm-v999")
    elif what == "schema version":
        # The validator changed and the JSON schema did not (receipt-v1 to receipt-v2).
        monkeypatch.setattr(harness, "RETIRED_SCHEMA_VERSIONS", {harness.SCHEMA_VERSION: "abc"})
        monkeypatch.setattr(harness, "SCHEMA_VERSION", "receipt-v999")
    else:
        monkeypatch.setattr(harness, "RETIRED_SCHEMA_SHA256S", {harness.schema_sha256(): "abc"})
        monkeypatch.setattr(harness, "schema_sha256", lambda: "d" * 64)


@pytest.mark.parametrize("what", ["metric", "normalisation", "schema", "schema version"])
def test_a_record_of_another_version_is_not_rescored_with_the_new_code(
    monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """Negative: a record says which metric, normaliser and schema scored it; newer code must not
    score it by rules it was not recorded under (metric.md: a new version, never a silent edit)."""
    rec = record()
    _bump(monkeypatch, what)
    for score in (rescore, compute_results, mode_result):
        with pytest.raises(NotRescorable, match=f"recorded under {what}.*not re-scored"):
            score(rec)


@pytest.mark.parametrize("what", ["metric", "normalisation", "schema", "schema version"])
def test_a_bump_without_retiring_the_old_version_is_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    """Negative (review of 2026-12-26, Medium): a version the code neither uses nor lists as
    retired is an error, not a skip, so a bump (or a cosmetic schema edit) that forgets the
    retired list cannot quietly stop re-scoring every existing record."""
    rec = record()
    _bump(monkeypatch, what)
    for name in ("RETIRED_METRIC_VERSIONS", "RETIRED_NORMALISATION_VERSIONS"):
        monkeypatch.setattr(harness, name, {})
    monkeypatch.setattr(harness, "RETIRED_SCHEMA_SHA256S", {})
    monkeypatch.setattr(harness, "RETIRED_SCHEMA_VERSIONS", {})
    for score in (rescore, compute_results, mode_result):
        with pytest.raises(UnknownVersion, match="neither the code's"):
            score(rec)
    path = write_record(rec, tmp_path)
    assert main(["score", str(path)]) == 2
    assert "neither the code's" in capsys.readouterr().out


@pytest.mark.parametrize("what", ["metric", "normalisation", "schema"])
def test_winner_refuses_records_of_another_version(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    what: str,
) -> None:
    """Negative: records that agree with each other but not with the code get no decision: the
    printed decision would carry their version while being computed with the code's."""
    rules, model, _ = screening_set()
    paths = [str(write_record(r, tmp_path)) for r in (rules, model)]
    _bump(monkeypatch, what)
    with pytest.raises(ValueError, match=f"recorded under {what}"):
        check_comparable([rules, model])
    assert main(["winner", *paths]) == 2
    captured = capsys.readouterr()
    assert "refused" in captured.err and "winner:" not in captured.out
    # `score` says it did not re-score the record, rather than crashing or comparing.
    assert main(["score", paths[1]]) == 2
    assert "not re-scored" in capsys.readouterr().out


@pytest.mark.parametrize("repeats", [1, 2])
def test_winner_refuses_fewer_than_three_repeats(repeats: int) -> None:
    """Negative (CLAUDE.md §4, ADR 0014): with 1 repeat the spread is 0 and any lead wins."""
    records = screening_set()
    few = screening("fake/one-shot", "fake", "fake-model", repeats=repeats)
    with pytest.raises(ValueError, match="at least 3"):
        check_comparable([records[0], few])


def _counting() -> tuple[list[str], Callable[[Sample], Prediction]]:
    called: list[str] = []

    def extract(sample: Sample) -> Prediction:
        called.append(sample.id)
        return Prediction(sample.id, sample.truth, 0.1, Decimal(0), None)

    return called, extract


RESULT_RUN = {**CONFIG.__dict__, **SCREENING, "purpose": "selection only (dev)"}


@pytest.mark.parametrize("repeats", [1, 2])
def test_a_result_run_with_fewer_than_three_repeats_is_refused_before_any_call(
    repeats: int,
) -> None:
    called, extract = _counting()
    config = RunConfig(**{**RESULT_RUN, "repeats": repeats})
    with pytest.raises(ValueError, match="at least 3"):
        run_eval(config, SAMPLES, extract, now=NOW, git=lambda: ("abc1234", False))
    assert called == []
    # Test fixtures may use fewer (the gate's own refusal is tested with one).
    fixture = RunConfig(**{**CONFIG.__dict__, "repeats": 1})
    assert run_eval(fixture, SAMPLES, extract, now=NOW, git=lambda: ("abc1234", False))


@pytest.mark.parametrize(
    ("split", "purpose"),
    [
        ("dev", "published (test)"),  # a 30-document selection run labelled quotable
        ("test", "selection only (dev)"),
        ("dev", "smoke run"),
        ("train", "published (test)"),
    ],
)
def test_a_purpose_its_split_does_not_allow_is_refused_before_any_call(
    split: str, purpose: str
) -> None:
    """Negative (PROJECT.md §12, ADR 0014): only a test-split run is labelled published."""
    called, extract = _counting()
    config = RunConfig(**{**RESULT_RUN, "split": split, "purpose": purpose})
    samples = [Sample(s.id, split, s.image_path, s.truth) for s in SAMPLES]
    with pytest.raises(ValueError, match="purpose"):
        run_eval(config, samples, extract, now=NOW, git=lambda: ("abc1234", False))
    assert called == []


@pytest.mark.parametrize(("split", "purpose"), sorted(harness.PURPOSE_FOR_SPLIT.items()))
def test_each_split_runs_with_its_own_purpose(split: str, purpose: str, tmp_path: Path) -> None:
    from test_gpu_and_test_split import DECISION, write_winner

    _, extract = _counting()
    # A test-split run is a recorded winner's, names its decision and takes no seed
    # (`check_run_config`, intake_evals.winners).
    published = {"winner_decision": DECISION, "sample_seed": None}
    extra = published if split == "test" else {}
    config = RunConfig(**{**RESULT_RUN, "split": split, "purpose": purpose, **extra})
    winners_file, runs = write_winner(tmp_path, config.name, "fake", "fake-model")
    samples = [Sample(s.id, split, s.image_path, s.truth) for s in SAMPLES]
    rec = run_eval(
        config,
        samples,
        extract,
        now=NOW,
        git=lambda: ("abc1234", False),
        winners_file=winners_file,
        runs_dir=runs,
        out_dir=tmp_path / "out",
    )
    assert rec["purpose"] == purpose
