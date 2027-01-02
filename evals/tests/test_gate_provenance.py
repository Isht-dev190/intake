"""Follow-up 611: the gate says where each gated record's model calls came from (made in its run,
replayed from the local call cache, or unknown), and warns, never fails, when a baseline was
wholly or partly replayed or predates the marker. Synthetic records in tmp_path only; none is a
result."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from gate_fixtures import BASELINE, PASS
from test_gate import _config, _no_dataset, _real, _write

from intake_evals.__main__ import main
from intake_evals.gate import compare, provenance, run_ci
from intake_evals.harness import call_provenance
from intake_evals.types import ModelCall

LIVE = (ModelCall("first", False, "2026-12-25"),)
REPLAYED = (ModelCall("first", True, "2026-12-24"),)
WARNING = "eval gate: warning: baseline"


def _without_marker(record: dict[str, Any]) -> dict[str, Any]:
    """As a record written before follow-up 87: no `calls`, no `call_provenance`."""
    for rep in record["repeats"]:
        for p in rep["predictions"]:
            p.pop("calls", None)
            p.pop("cached", None)
    record.pop("call_provenance", None)
    return record


def test_a_live_baseline_prints_its_counts_and_no_warning() -> None:
    base = _real("eval-base", BASELINE, model_calls=LIVE)
    cand = _real("eval-cand", PASS, hours=1, model_calls=REPLAYED)
    result = compare(base, cand)
    assert result.passed and result.warnings == ()
    assert "baseline eval-base: calls replayed 0, made in the run 9" in result.lines
    # A replayed candidate is counted, not warned about: it is the baseline that is pinned.
    assert "candidate eval-cand: calls replayed 9, made in the run 0" in result.lines
    assert not any(line.startswith(WARNING) for line in result.lines)
    assert result.lines[-1] == "eval gate: PASS (labels unaudited)"


def test_a_wholly_replayed_baseline_warns_but_passes() -> None:
    base = _real("eval-base", BASELINE, model_calls=REPLAYED)
    result = compare(base, _real("eval-cand", PASS, hours=1, model_calls=LIVE))
    assert result.passed
    (warning,) = result.warnings
    assert warning.startswith(f"{WARNING} eval-base was wholly replayed (9 call(s)")
    assert warning in result.lines
    assert result.lines[-1] == "eval gate: PASS (labels unaudited)"


def test_a_partly_replayed_baseline_warns() -> None:
    base = _real("eval-base", BASELINE, model_calls=LIVE)
    first = base["repeats"][0]["predictions"][0]
    first["calls"] = [{"kind": "first", "cached": True, "called_on": "2026-12-24"}]
    first["cached"] = True
    base["call_provenance"] = call_provenance(base)
    (warning,) = compare(base, _real("eval-cand", PASS, hours=1, model_calls=LIVE)).warnings
    assert "was partly replayed (1 of 9 call(s) from the cache)" in warning


def test_an_old_baseline_without_provenance_is_unknown_not_live() -> None:
    """Negative: no marker reads as unknown, with a warning; never as calls made in the run."""
    base = _without_marker(_real("eval-base", BASELINE))
    line, warning = provenance("baseline", base)
    assert line == (
        "baseline eval-base: calls replayed unknown: provenance not recorded (the extractor "
        "did not report its calls, as no record before the call-cache marker does; not "
        "counted as made in the run)"
    )
    assert warning is not None and "has unknown call provenance for all 9 prediction(s)" in warning
    result = compare(base, _real("eval-cand", PASS, hours=1, model_calls=LIVE))
    assert result.passed and result.warnings == (warning,)


def test_a_partly_reported_baseline_is_partly_unknown() -> None:
    base = _real("eval-base", BASELINE, model_calls=LIVE)
    base["repeats"][0]["predictions"][0]["calls"] = None
    line, warning = provenance("baseline", base)
    assert line.endswith(
        "calls replayed 0, made in the run 8; 1 prediction(s) not reported (unknown)"
    )
    assert warning is not None and "has unknown call provenance for 1 of 9 prediction(s)" in warning


def test_gate_ci_prints_counts_and_raises_a_workflow_warning_for_a_replayed_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    runs = tmp_path / "runs"
    _write(
        runs,
        _real("eval-base", BASELINE, model_calls=REPLAYED),
        _real("eval-new", PASS, hours=1, model_calls=LIVE),
    )
    assert run_ci(_config(tmp_path, "eval-base"), runs, dataset_root=_no_dataset) == 0
    out = capsys.readouterr().out
    assert "baseline eval-base: calls replayed 9, made in the run 0" in out
    assert "candidate eval-new: calls replayed 0, made in the run 9" in out
    assert "::warning title=eval gate::eval gate: warning: baseline eval-base was wholly" in out
    assert "eval gate: PASS" in out


def test_gate_ci_warns_for_a_pinned_baseline_with_no_later_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = tmp_path / "runs"
    _write(runs, _without_marker(_real("eval-base", BASELINE)))
    assert run_ci(_config(tmp_path, "eval-base"), runs, dataset_root=_no_dataset) == 0
    out = capsys.readouterr().out
    assert "no later run of this configuration; re-scored only" in out
    assert "baseline eval-base: calls replayed unknown" in out
    assert f"{WARNING} eval-base has unknown call provenance" in out


def test_score_prints_the_provenance_of_each_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`score` prints where the calls came from, and that a record without the marker is unknown."""
    runs = tmp_path / "runs"
    _write(
        runs,
        _real("eval-replayed", BASELINE, model_calls=REPLAYED),
        _without_marker(_real("eval-old", BASELINE)),
    )
    assert main(["score", str(runs / "eval-replayed.json"), str(runs / "eval-old.json")]) == 0
    out = capsys.readouterr().out
    assert "model calls: 0 made in this run, 9 replayed from the local call cache" in out
    assert "eval-replayed: stored call_provenance equals its predictions' calls" in out
    assert "model calls: provenance not recorded" in out
    assert "eval-old: no stored call_provenance (unknown, not counted as live)" in out
