"""Failure records of stopped runs (follow-up 175): what they hold, and that nothing scores, gates
or compares one. Every record here is synthetic (gate_fixtures); none is a result."""

from __future__ import annotations

import json
import sys
import types
from collections.abc import Mapping
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from gate_fixtures import CONFIG, NOW, SAMPLES, scripted_record, ticking

from intake_evals import harness
from intake_evals.__main__ import main
from intake_evals.cord import REVISION
from intake_evals.gate import SKIP_NO_BASELINE, GateRefused, compare
from intake_evals.harness import (
    RUNS_DIR,
    StoppedRunRecord,
    StopRun,
    run_eval,
    stopped_record,
    write_record,
)
from intake_evals.types import Prediction, Sample

# A stand-in for a recorded run's config: not a fixture by its fields, so only ever in tmp_path.
REAL: Mapping[str, Any] = {
    "purpose": "selection only (dev)",
    "dataset": "cord-v2",
    "dataset_revision": REVISION,
}
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "gate"


class Stopper:
    """Answers `answers` samples (the second one as a failure), then stops the run."""

    def __init__(self, answers: int, details: Mapping[str, Any] | None = None) -> None:
        self.left = answers
        self.details = details
        self.seen = 0

    def __call__(self, sample: Sample) -> Prediction:
        if self.left == 0:
            raise StopRun("provider said: 'ES TEH 5.000'", details=self.details)
        self.left -= 1
        self.seen += 1
        if self.seen == 2:
            return Prediction(sample.id, None, 0.25, Decimal(0), "SchemaValidation")
        return Prediction(sample.id, sample.truth, 0.25, Decimal(0), None, model_served="fake-1")


def _stopped(answers: int = 4, details: Mapping[str, Any] | None = None, **config: Any) -> Any:
    run_config = replace(CONFIG, **{**REAL, **config})
    with pytest.raises(StopRun) as raised:
        run_eval(
            run_config,
            SAMPLES,
            Stopper(answers, details),
            now=NOW,
            git=lambda: ("abc1234", False),
            clock=ticking(),
        )
    record = raised.value.stopped_record
    assert record is not None
    return record


def test_a_stopped_run_carries_a_failure_record_of_counts_and_classes() -> None:
    details = {
        "quota_ids": ["PerDayQuota-FreeTier", "not an id: quoted text"],
        "retry_delay_s": 30,
        "http_status": 429,
        "message": "a reply's text",  # not a recorded key: dropped
    }
    record = _stopped(4, details)
    assert record["record_format"] == harness.STOPPED_FORMAT
    assert (record["status"], record["purpose"]) == ("stopped", "failed: StopRun")
    assert record["run_id"].startswith("stopped-eval-20261225-090000-000-")
    assert (record["pipeline_sha"], record["working_tree_dirty"]) == ("abc1234", False)
    assert record["configuration"]["purpose"] == "selection only (dev)"
    assert record["stop"] == {
        "reason_class": "StopRun",
        "during": "repeats",
        "sample_id": "fx-0002",
        "repeat": 2,
        "quota_ids": ["PerDayQuota-FreeTier"],
        "retry_delay_s": 30.0,
        "http_status": 429,
    }
    # This extractor has no `stop_details`: the counts it would report are null, not invented.
    assert (record["calls_attempted"], record["cache_hits"]) == (None, None)
    progress = record["progress"]
    assert (progress["samples"], progress["repeats_configured"]) == (3, 3)
    assert progress["predictions_made"] == 4
    assert progress["outcome_counts"] == {"SchemaValidation": 1, "extracted": 3}
    assert [len(r["predictions"]) for r in progress["per_repeat"]] == [3, 1]
    assert record["models_served"] == ["fake-1"]
    text = json.dumps(record)
    assert "ES TEH" not in text and "reply's text" not in text and "quoted text" not in text
    assert "results" not in record and "repeats" not in record and "samples" not in record


def test_a_stop_in_prepare_is_recorded_as_such() -> None:
    record = stopped_record(replace(CONFIG, **REAL), StopRun("x"), git=("abc1234", True))
    assert record["stop"] == {
        "reason_class": "StopRun",
        "during": "prepare",
        "sample_id": None,
        "repeat": None,
    }
    assert record["progress"]["predictions_made"] == 0


def test_a_failure_record_is_never_scored_gated_or_compared(tmp_path: Path) -> None:
    stopped = _stopped()
    good = scripted_record("eval-good", {}, **REAL)
    for check in (
        harness.compute_results,
        harness.rescore,
        harness.version_differences,
        harness.check_current_versions,
        harness.mode_result,
    ):
        with pytest.raises(StoppedRunRecord):
            check(stopped)
    for records in ([stopped], [good, stopped]):
        with pytest.raises(StoppedRunRecord):
            harness.check_same_sample(records)
        with pytest.raises(StoppedRunRecord):
            harness.check_comparable(records)
    with pytest.raises(GateRefused, match="failure record"):
        compare(good, stopped)
    with pytest.raises(GateRefused, match="failure record"):
        compare(stopped, good)
    # A status of "stopped" on a run-record format is refused the same way.
    with pytest.raises(StoppedRunRecord):
        harness.compute_results({**good, "status": "stopped"})

    path = write_record(stopped, tmp_path)
    assert path.name == f"{stopped['run_id']}.json"
    with pytest.raises(StoppedRunRecord):
        harness.load_record(path)
    assert harness.load_stopped_record(path) == stopped


def test_a_fixture_failure_record_never_goes_in_docs_runs() -> None:
    record = stopped_record(CONFIG, StopRun("x"), git=("abc1234", False))
    with pytest.raises(ValueError, match="test fixture"):
        write_record(record, RUNS_DIR)


def test_cli_score_winner_and_gate_refuse_a_failure_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_record(_stopped(), tmp_path)
    good = write_record(scripted_record("eval-good", {}, **REAL), tmp_path)
    assert main(["score", str(path)]) == 2
    assert "failure record of a stopped run" in capsys.readouterr().out
    assert main(["winner", str(good), str(path)]) == 2
    assert "failure record" in capsys.readouterr().err
    assert main(["gate", "--baseline", str(good), "--candidate", str(path)]) == 2
    assert "failure record" in capsys.readouterr().err


def _gate_config(tmp_path: Path) -> Path:
    path = tmp_path / "gate.json"
    path.write_text(json.dumps({"tolerance": "0", "baselines": []}), encoding="utf-8")
    return path


def test_gate_ci_skips_failure_records_and_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = tmp_path / "runs"
    stopped = _stopped()
    write_record(stopped, runs)
    write_record(scripted_record("eval-good", {}, **REAL), runs)
    assert main(["gate-ci", "--config", str(_gate_config(tmp_path)), "--runs-dir", str(runs)]) == 0
    out = capsys.readouterr().out
    assert (
        f"eval gate: skipped 1 failure record(s) of stopped runs in runs/ (not results; never "
        f"scored or gated): {stopped['run_id']}"
    ) in out
    assert "eval gate: re-scored 1 eval record(s) in runs/" in out
    assert SKIP_NO_BASELINE in out


@pytest.mark.parametrize("case", ["under-a-run-record-name", "fixture", "malformed"])
def test_gate_ci_refuses_a_misplaced_fixture_or_malformed_failure_record(
    tmp_path: Path, case: str, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = tmp_path / "runs"
    runs.mkdir()
    if case == "under-a-run-record-name":
        (runs / "eval-renamed.json").write_text(json.dumps(_stopped()), encoding="utf-8")
    elif case == "fixture":
        write_record(stopped_record(CONFIG, StopRun("x"), git=("abc1234", False)), runs)
    else:
        (runs / "stopped-eval-broken.json").write_text('{"record_format": "x"}', "utf-8")
    assert main(["gate-ci", "--config", str(_gate_config(tmp_path)), "--runs-dir", str(runs)]) == 2
    assert "eval gate: refused" in capsys.readouterr().out


def test_cli_writes_a_failure_record_for_a_stop_in_prepare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class StopsInPrepare:
        def prepare(self, _samples: Any) -> dict[str, Any]:
            raise StopRun("the cache does not read back")

        def __call__(self, _sample: Sample) -> Prediction:
            raise AssertionError("never called")

    module = types.ModuleType("stub_stops_in_prepare")
    module.extractor = StopsInPrepare  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module.__name__, module)
    out = tmp_path / "runs"
    args = [
        "run",
        "--config",
        str(FIXTURES / "rules-synthetic.json"),
        "--samples",
        "intake_evals.synthetic:samples",
        "--extractor",
        f"{module.__name__}:extractor",
        "--out-dir",
        str(out),
    ]
    assert main(args) == 3
    (line,) = capsys.readouterr().err.splitlines()
    (path,) = out.glob("stopped-eval-*.json")
    assert line == (
        f"run stopped, no run record: the cache does not read back; failure record {path} "
        "(not a result)"
    )
    record = harness.load_stopped_record(path)
    assert record["stop"]["during"] == "prepare"
    assert list(out.glob("eval-*.json")) == []
