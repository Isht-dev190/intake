"""The CI eval gate (3.4, docs/evals/gate.md). Every record here is a synthetic test fixture:
hand-written truth and scripted predictions, in a temporary folder or evals/tests/fixtures/gate/.
None is a result."""

import copy
import json
import re
from collections.abc import Mapping
from dataclasses import asdict
from datetime import timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from gate_fixtures import (
    BASELINE,
    CONFIG,
    FIXTURES,
    NOW,
    SAMPLES,
    Schedule,
    rules_synthetic_record,
    scripted,
    scripted_record,
    ticking,
)

from intake_evals import harness
from intake_evals.__main__ import main
from intake_evals.cord import REVISION, load_split, split_dir, write_split
from intake_evals.gate import (
    GATE_CONFIG,
    SKIP_NO_BASELINE,
    SKIP_NO_DATASET,
    Comparison,
    GateConfig,
    GateRefused,
    compare,
    current_prompt_sha256,
    parse_tolerance,
    run_ci,
)
from intake_evals.harness import RUNS_DIR, RunConfig, rescore, run_eval, write_record

CORD_FIXTURE = Path(__file__).with_name("fixtures") / "cord_synthetic.json"
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic"


def _errors(per_repeat: tuple[int, int, int], field: str = "total") -> Schedule:
    """Wrong `field` on the first n samples of each repeat (n per repeat as given)."""
    return {
        r: {s.id: {field: "0"} for s in SAMPLES[:n]}
        for r, n in zip((1, 2, 3), per_repeat, strict=True)
    }


def _gate(*args: str) -> int:
    return main(["gate", *args])


# --- committed fixtures through the CLI (what the CI job runs) ---------------------------------


def test_committed_fixtures_rescore_to_their_stored_results() -> None:
    for path in sorted(FIXTURES.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("record_format") is None:
            continue  # the config and the synthetic samples
        assert rescore(data)[1], f"{path.name} is stale: regenerate with gate_fixtures.py"


def test_cli_passes_within_the_spread(capsys: pytest.CaptureFixture[str]) -> None:
    code = _gate(
        "--baseline",
        str(FIXTURES / "baseline.json"),
        "--candidate",
        str(FIXTURES / "candidate-pass.json"),
    )
    out = capsys.readouterr().out
    assert code == 0
    assert out.splitlines()[-1] == "eval gate: PASS (labels unaudited)"
    assert "field_accuracy: " in out and ": ok" in out


def test_cli_fails_on_a_drop(capsys: pytest.CaptureFixture[str]) -> None:
    code = _gate(
        "--baseline",
        str(FIXTURES / "baseline.json"),
        "--candidate",
        str(FIXTURES / "candidate-drop.json"),
    )
    out = capsys.readouterr().out
    assert code == 1
    assert "eval gate: FAIL (regression in field_accuracy, total) (labels unaudited)" in out
    assert re.search(r"^total: .*: REGRESSION$", out, re.MULTILINE)


def test_cli_refuses_incomparable_records(capsys: pytest.CaptureFixture[str]) -> None:
    code = _gate(
        "--baseline",
        str(FIXTURES / "baseline.json"),
        "--candidate",
        str(FIXTURES / "candidate-incomparable.json"),
    )
    captured = capsys.readouterr()
    assert code == 2
    assert "refused" in captured.err and "differ in dataset_revision" in captured.err
    assert "PASS" not in captured.out and "FAIL" not in captured.out


@pytest.mark.parametrize(
    "args",
    [
        ("--candidate", "missing.json"),
        ("--candidate", "candidate-pass.json", "--tolerance", "-0.1"),
        ("--candidate", "candidate-pass.json", "--tolerance", "1"),
        ("--candidate", "candidate-pass.json", "--tolerance", "lots"),
        ("--candidate", "baseline.json"),
    ],
)
def test_cli_refuses_bad_input(args: tuple[str, ...], capsys: pytest.CaptureFixture[str]) -> None:
    flag, name, *rest = args
    code = _gate("--baseline", str(FIXTURES / "baseline.json"), flag, str(FIXTURES / name), *rest)
    assert code == 2
    assert "eval gate: refused" in capsys.readouterr().err


def test_rules_baseline_on_synthetic_text_matches_the_committed_baseline(tmp_path: Path) -> None:
    """The CI rules step: a fresh run of the rules on the synthetic texts does not regress."""
    out = tmp_path / "rules"
    code = main(
        [
            "run",
            "--config",
            str(FIXTURES / "rules-synthetic.json"),
            "--samples",
            "intake_evals.synthetic:samples",
            "--extractor",
            "intake_evals.synthetic:rules_extractor",
            "--out-dir",
            str(out),
        ]
    )
    assert code == 0
    (fresh,) = out.glob("eval-*.json")
    record = json.loads(fresh.read_text(encoding="utf-8"))
    assert record["configuration"]["dataset"] == "synthetic"
    assert record["attribution"].startswith("Synthetic test fixture")
    assert (
        _gate(
            "--baseline", str(FIXTURES / "rules-synthetic-baseline.json"), "--candidate", str(fresh)
        )
        == 0
    )


def test_fixtures_never_go_in_docs_runs() -> None:
    with pytest.raises(ValueError, match="test fixture"):
        write_record(rules_synthetic_record("fixture-x"), RUNS_DIR)
    assert not list(RUNS_DIR.glob("fixture-*"))


# --- the rule ------------------------------------------------------------------------------


F = Fraction


def test_a_drop_equal_to_the_allowance_passes_and_one_more_error_fails() -> None:
    base = (F(9, 9), F(8, 9), F(9, 9))  # mean 26/27, spread 3/27
    equal = Comparison("m", base, (F(8, 9), F(8, 9), F(7, 9)), F(0))  # drop 3/27
    assert equal.drop == equal.allowed == F(3, 27) and not equal.regression
    beyond = Comparison("m", base, (F(8, 9), F(7, 9), F(7, 9)), F(0))  # drop 4/27
    assert beyond.regression and beyond.line().endswith(": REGRESSION")
    improved = Comparison("m", base, (F(1), F(1), F(1)), F(0))
    assert improved.drop < 0 and not improved.regression


def test_tolerance_widens_the_allowance() -> None:
    base = (F(9, 9), F(8, 9), F(9, 9))
    cand = (F(8, 9), F(7, 9), F(7, 9))  # one twenty-seventh beyond the spread
    assert Comparison("m", base, cand, F(1, 28)).regression
    assert not Comparison("m", base, cand, F(1, 27)).regression
    assert not Comparison("m", base, cand, parse_tolerance("0.04")).regression
    assert parse_tolerance("1/100") == F(1, 100)


def test_a_drop_beyond_the_spread_fails_on_records() -> None:
    base = scripted_record("b", BASELINE)  # one wrong tax in repeat 2
    result = compare(base, scripted_record("c", _errors((1, 2, 2))))
    assert not result.passed
    assert "regression in field_accuracy, total" in result.lines[-1]


def test_one_field_regressing_fails_even_when_the_micro_accuracy_holds() -> None:
    base = scripted_record("b", BASELINE)
    cash = scripted_record("c", {r: {"fx-0002": {"cash": "0"}} for r in (1, 2, 3)})
    result = compare(base, cash)
    assert not result.passed
    assert any(
        line.startswith("field_accuracy: ") and line.endswith(": ok") for line in result.lines
    )
    assert result.lines[-1] == "eval gate: FAIL (regression in cash) (labels unaudited)"


def test_a_field_without_scored_pairs_is_reported_not_compared() -> None:
    result = compare(scripted_record("b", BASELINE), scripted_record("c", {}))
    assert result.passed
    assert any(line.startswith("discount: not compared") for line in result.lines)


def test_stored_results_that_differ_from_the_rescore_fail() -> None:
    base = scripted_record("b", BASELINE)
    edited = scripted_record("c", {})
    edited["results"]["summary"]["field_accuracy"]["mean"]["value"] = 1.0
    edited["results"]["per_repeat"][0]["field_accuracy"]["num"] = 0  # a stored number edited
    result = compare(base, edited)
    assert not result.passed
    assert "stored results differ for c" in result.lines[-1]


def test_labels_audited_only_when_both_records_say_so() -> None:
    base = scripted_record("b", BASELINE, labels_audited=True)
    cand = scripted_record("c", {}, labels_audited=True)
    assert compare(base, cand).lines[-1] == "eval gate: PASS (labels audited)"
    cand["configuration"]["labels_audited"] = None
    assert compare(base, cand).lines[-1] == "eval gate: PASS (labels unaudited)"


def _change(path: tuple[str, ...], value: object) -> Any:
    def apply(rec: dict[str, Any]) -> None:
        holder = rec
        for key in path[:-1]:
            holder = holder[key]
        holder[path[-1]] = value

    return apply


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (_change(("configuration", "split"), "test"), "differ in split"),
        (_change(("configuration", "overlay_sha256"), "b" * 64), "differ in overlay_sha256"),
        (_change(("configuration", "overlay_version"), None), "does not state overlay_version"),
        (_change(("metric_version",), "metric-v0"), "differ in metric_version"),
        (_change(("schema", "sha256"), "c" * 64), "differ in schema sha256"),
        (_change(("run_id",), "b"), "same run"),
    ],
)
def test_incomparable_or_identical_runs_are_refused(change: Any, message: str) -> None:
    base = scripted_record("b", BASELINE)
    cand = scripted_record("c", {})
    change(cand)
    with pytest.raises(GateRefused, match=re.escape(message)):
        compare(base, cand)


def test_changed_truth_is_refused() -> None:
    base = scripted_record("b", BASELINE)
    cand = copy.deepcopy(scripted_record("c", {}))
    cand["samples"][0]["truth"]["total"] = "12.000"
    with pytest.raises(GateRefused, match="differ in truth labels"):
        compare(base, cand)


def test_fewer_than_three_repeats_is_refused() -> None:
    one = RunConfig(**{**asdict(CONFIG), "repeats": 1})
    a = run_eval(one, SAMPLES, scripted({}), now=NOW, git=lambda: ("x", False), clock=ticking())
    b = {**copy.deepcopy(a), "run_id": "other"}
    with pytest.raises(GateRefused, match="at least 3"):
        compare(a, b)


# --- gate-ci over a runs folder --------------------------------------------------------------


def _real(run_id: str, schedule: Schedule, hours: int = 0, **config: Any) -> dict[str, Any]:
    """A stand-in for a recorded run: not a fixture by its fields, so only ever in tmp_path. Its
    prompt hash is the checked-out code's for its input mode unless `prompt_sha256` is given."""
    mode = config.get("input_mode", CONFIG.input_mode)
    config.setdefault("prompt_sha256", current_prompt_sha256({"input_mode": mode}))
    record = scripted_record(
        run_id,
        schedule,
        purpose="selection only (dev)",
        dataset="cord-v2",
        dataset_revision=REVISION,
        **config,
    )
    record["date"] = (NOW + timedelta(hours=hours)).isoformat()
    return record


def _write(runs: Path, *records: Mapping[str, Any]) -> None:
    runs.mkdir(exist_ok=True)
    for r in records:
        (runs / f"{r['run_id']}.json").write_text(json.dumps(r), encoding="utf-8", newline="\n")


def _config(tmp_path: Path, *baselines: str, tolerance: str = "0") -> Path:
    path = tmp_path / "gate.json"
    path.write_text(json.dumps({"tolerance": tolerance, "baselines": list(baselines)}), "utf-8")
    return path


def _no_dataset() -> None:
    return None


def test_ci_skip_is_printed_not_silent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    runs = tmp_path / "runs"
    runs.mkdir()
    assert run_ci(_config(tmp_path), runs, dataset_root=_no_dataset) == 0
    out = capsys.readouterr().out
    assert SKIP_NO_BASELINE in out
    assert "::notice title=eval gate::" + SKIP_NO_BASELINE in out


def test_the_repository_passes_its_own_gate(capsys: pytest.CaptureFixture[str]) -> None:
    """The committed gate config and docs/runs/ pass; with no baseline pinned, the skip line."""
    assert main(["gate-ci"]) == 0
    if not GateConfig.load(GATE_CONFIG).baselines:
        assert SKIP_NO_BASELINE in capsys.readouterr().out


def test_ci_gates_the_newest_later_run_of_each_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = tmp_path / "runs"
    base = _real("eval-base", BASELINE)
    older_bad = _real("eval-old", _errors((3, 3, 3)), hours=-1)
    newer_ok = _real("eval-new", {}, hours=2)
    _write(runs, base, older_bad, newer_ok)
    assert run_ci(_config(tmp_path, "eval-base"), runs, dataset_root=_no_dataset) == 0
    out = capsys.readouterr().out
    assert "candidate: eval-new" in out and "eval gate: PASS" in out
    assert "re-scored 3 eval record(s)" in out
    _write(runs, _real("eval-newest", _errors((3, 3, 3)), hours=3))
    assert run_ci(_config(tmp_path, "eval-base"), runs, dataset_root=_no_dataset) == 1
    assert "candidate: eval-newest" in capsys.readouterr().out


OTHER_PROMPT = "0" * 64


def test_ci_never_gates_a_newer_run_under_another_prompt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review of 2026-12-31 (M1): a control run of an older prompt, recorded after the run of the
    current prompt, was taken as the candidate. It is not the code as checked out."""
    runs = tmp_path / "runs"
    base = _real("eval-base", BASELINE, prompt_sha256=OTHER_PROMPT)
    current = _real("eval-current", {}, hours=1)
    control = _real("eval-control", _errors((3, 3, 3)), hours=2, prompt_sha256=OTHER_PROMPT)
    _write(runs, base, current, control)
    assert run_ci(_config(tmp_path, "eval-base"), runs, dataset_root=_no_dataset) == 0
    out = capsys.readouterr().out
    assert "candidate: eval-current" in out and "eval gate: PASS" in out
    assert "candidate: eval-control" not in out


def test_ci_says_so_when_no_later_run_is_under_the_current_prompt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    runs = tmp_path / "runs"
    base = _real("eval-base", BASELINE)
    control = _real("eval-control", _errors((3, 3, 3)), hours=2, prompt_sha256=OTHER_PROMPT)
    _write(runs, base, control)
    # A regression in a run of another prompt neither fails nor passes this commit's gate.
    assert run_ci(_config(tmp_path, "eval-base"), runs, dataset_root=_no_dataset) == 0
    out = capsys.readouterr().out
    assert "no later run under the current prompt" in out
    assert "1 later run(s) under another prompt not gated (eval-control)" in out
    assert "::notice title=eval gate::" in out and "candidate:" not in out


def test_current_prompt_hash_follows_the_input_mode() -> None:
    from intake_api import baseline
    from intake_api.extract import prompt_hash

    assert current_prompt_sha256({"input_mode": "rules"}) == baseline.config_hash()
    assert current_prompt_sha256({"input_mode": "hybrid"}) == prompt_hash("hybrid")
    assert current_prompt_sha256({"input_mode": "text-first"}) == prompt_hash("text")
    assert current_prompt_sha256({"input_mode": "image-first"}) == prompt_hash("image")
    assert current_prompt_sha256({"input_mode": "unknown"}) is None


def test_ci_baseline_without_a_later_run_is_rescored_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = tmp_path / "runs"
    _write(runs, _real("eval-base", BASELINE), _real("eval-other", {}, hours=1, name="other"))
    assert run_ci(_config(tmp_path, "eval-base"), runs, dataset_root=_no_dataset) == 0
    assert "no later run of this configuration; re-scored only" in capsys.readouterr().out


def test_ci_fails_when_any_record_no_longer_rescores(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    edited = _real("eval-edited", {})
    edited["results"]["summary"]["failed_calls"] = 7
    _write(runs, edited)
    assert run_ci(_config(tmp_path), runs, dataset_root=_no_dataset) == 1


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        ("missing-baseline", "baseline(s) not in"),
        ("fixture-in-runs", "test fixtures in"),
        ("bad-config", "not a gate config"),
        ("incomparable", "differ in overlay_sha256"),
    ],
)
def test_ci_refusals_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], setup: str, message: str
) -> None:
    runs = tmp_path / "runs"
    base = _real("eval-base", BASELINE)
    config = _config(tmp_path, "eval-base")
    if setup == "missing-baseline":
        _write(runs, _real("eval-new", {}, hours=1))
    elif setup == "fixture-in-runs":
        _write(runs, base, scripted_record("eval-fixture", {}))
    elif setup == "bad-config":
        _write(runs, base)
        config.write_text('{"baselines": "eval-base"}', encoding="utf-8")
    else:
        _write(runs, base, _real("eval-new", {}, hours=1, overlay_sha256="b" * 64))
    assert run_ci(config, runs, dataset_root=_no_dataset) == 2
    assert message in capsys.readouterr().out


def test_ci_require_dataset_skips_with_a_printed_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = tmp_path / "runs"
    _write(runs, _real("eval-base", BASELINE), _real("eval-new", _errors((3, 3, 3)), hours=1))
    config = _config(tmp_path, "eval-base")
    assert run_ci(config, runs, require_dataset=True, dataset_root=_no_dataset) == 0
    assert SKIP_NO_DATASET in capsys.readouterr().out
    # Without --require-dataset the same records are gated on their stored truth, and fail.
    assert run_ci(config, runs, dataset_root=_no_dataset) == 1


def test_ci_checks_stored_truth_against_the_snapshot(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = json.loads(CORD_FIXTURE.read_text(encoding="utf-8"))["rows"]
    snapshot = tmp_path / "raw"
    write_split(((PNG, json.dumps(r)) for r in rows), "dev", split_dir("dev", snapshot))
    cord = load_split("dev", root=snapshot)
    config = RunConfig(
        **{
            **asdict(CONFIG),
            "purpose": "selection only (dev)",
            "dataset": "cord-v2",
            "dataset_revision": cord.revision,
            "overlay_version": cord.overlay_version,
            "overlay_sha256": cord.overlay_sha256,
            "prompt_sha256": current_prompt_sha256({"input_mode": CONFIG.input_mode}),
        }
    )

    def record(run_id: str, hours: int) -> dict[str, Any]:
        r = run_eval(
            config, cord.samples, scripted({}), now=NOW + timedelta(hours=hours), clock=ticking()
        )
        r["run_id"] = run_id
        return r

    runs = tmp_path / "runs"
    base, cand = record("eval-base", 0), record("eval-new", 1)
    _write(runs, base, cand)
    gate_config = _config(tmp_path, "eval-base")
    root = snapshot / REVISION
    assert run_ci(gate_config, runs, dataset_root=lambda: root) == 0
    assert "eval-new: stored truth equals the snapshot's" in capsys.readouterr().out
    for r in (base, cand):  # both edited alike, so they still agree with each other
        r["samples"][0]["truth"]["total"] = "1"
        r["results"] = run_eval_results(r)
    _write(runs, base, cand)
    assert run_ci(gate_config, runs, dataset_root=lambda: root) == 1
    assert "stored truth differs from the snapshot" in capsys.readouterr().out


def run_eval_results(record: Mapping[str, Any]) -> dict[str, Any]:
    results, _ = rescore(record)
    return results


# --- a version bump never fails old records (review of 2026-12-26, Medium) --------------------


@pytest.fixture
def retired(monkeypatch: pytest.MonkeyPatch) -> None:
    """The versions `_recorded_under_an_old_metric` writes, listed as retired by a bump."""
    monkeypatch.setattr(harness, "RETIRED_METRIC_VERSIONS", {"metric-v0": "abc1234"})
    monkeypatch.setattr(harness, "RETIRED_NORMALISATION_VERSIONS", {"norm-v0": "abc1234"})
    monkeypatch.setattr(harness, "RETIRED_SCHEMA_SHA256S", {"c" * 64: "abc1234"})


def _recorded_under_an_old_metric(record: dict[str, Any], change: str) -> dict[str, Any]:
    """The record as an older metric, normaliser or schema wrote it: other versions, and stored
    results (or truth) that today's code would score or read differently."""
    old = copy.deepcopy(record)
    if change == "metric":
        old["metric_version"] = "metric-v0"
        old["results"]["summary"]["failed_calls"] = 7  # the old metric's numbers
    elif change == "normalisation":
        old["normalisation_version"] = "norm-v0"
        old["results"]["per_repeat"][0]["field_accuracy"]["value"] = 0.5
    else:  # an old schema: its truth has a field the current Receipt no longer accepts
        old["schema"]["sha256"] = "c" * 64
        old["samples"][0]["truth"]["retired_field"] = "1"
    return old


@pytest.mark.parametrize("change", ["metric", "normalisation", "schema"])
@pytest.mark.usefixtures("retired")
def test_ci_skips_a_record_of_another_version_instead_of_failing_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    """Negative: before this, every later PR failed (or was refused) once a version moved, and
    the only way out was editing recorded runs, which docs/runs/README.md forbids."""
    runs = tmp_path / "runs"
    old = _recorded_under_an_old_metric(_real("eval-old", BASELINE), change)
    _write(runs, old, _real("eval-current", {}, hours=1))
    assert run_ci(_config(tmp_path), runs, dataset_root=_no_dataset) == 0
    out = capsys.readouterr().out
    assert f"eval-old: recorded under {change}" in out and "not re-scored" in out
    assert "re-scored 1 eval record(s) in runs/; 1 of another version not re-scored" in out
    assert "DIFFER" not in out


@pytest.mark.usefixtures("retired")
def test_ci_warns_on_a_skipped_record_in_a_workflow(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A skipped record is a workflow warning annotation, not only a plain line in the log."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    runs = tmp_path / "runs"
    _write(runs, _recorded_under_an_old_metric(_real("eval-old", BASELINE), "metric"))
    assert run_ci(_config(tmp_path), runs, dataset_root=_no_dataset) == 0
    assert "::warning title=eval gate::eval-old: recorded under metric" in capsys.readouterr().out


def _unknown_version(record: dict[str, Any], change: str) -> dict[str, Any]:
    """An edited record: results changed, and a version field removed or set to one that never
    existed, so that a skip would hide the edit."""
    edited = copy.deepcopy(record)
    edited["results"]["summary"]["failed_calls"] = 7
    if change == "no metric_version":
        del edited["metric_version"]
    elif change == "metric-v9":
        edited["metric_version"] = "metric-v9"
    elif change == "no normalisation_version":
        edited["normalisation_version"] = None
    elif change == "random schema sha256":
        edited["schema"]["sha256"] = "9f" * 32
    else:  # a malformed schema block
        edited["schema"] = "receipt"
    return edited


@pytest.mark.usefixtures("retired")
@pytest.mark.parametrize(
    "change",
    [
        "no metric_version",
        "metric-v9",
        "no normalisation_version",
        "random schema sha256",
        "malformed schema",
    ],
)
def test_ci_refuses_a_record_of_a_missing_or_unknown_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    """Negative (review of 2026-12-26, Medium): only a retired version is skipped. Before, any
    version that differed from the code's was skipped with exit 0, so editing the results and the
    version field turned CI green, and a cosmetic schema edit stopped re-scoring every record."""
    runs = tmp_path / "runs"
    _write(runs, _unknown_version(_real("eval-edited", {}), change))
    assert run_ci(_config(tmp_path), runs, dataset_root=_no_dataset) == 2
    out = capsys.readouterr().out
    assert "eval gate: FAIL: refused: eval-edited:" in out
    assert "neither the code's" in out and "not re-scored" not in out


def test_compare_refuses_a_record_of_an_unknown_version() -> None:
    """Negative: the gate's own comparison refuses (exit 2), it does not raise past the CLI."""
    base = scripted_record("b", BASELINE)
    cand = scripted_record("c", {})
    for r in (base, cand):
        r["metric_version"] = "metric-v9"
    with pytest.raises(GateRefused, match="neither the code's"):
        compare(base, cand)


@pytest.mark.usefixtures("retired")
def test_ci_still_fails_a_current_version_record_that_no_longer_rescores(tmp_path: Path) -> None:
    """Negative: the skip is for another version only; an edit under the same version fails."""
    runs = tmp_path / "runs"
    edited = _real("eval-edited", {})
    edited["results"]["summary"]["failed_calls"] = 7
    _write(runs, _recorded_under_an_old_metric(_real("eval-old", BASELINE), "metric"), edited)
    assert run_ci(_config(tmp_path), runs, dataset_root=_no_dataset) == 1


@pytest.mark.usefixtures("retired")
def test_ci_refuses_an_old_version_baseline_with_a_later_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """gate.md: a new metric version makes old baselines incomparable (exit 2): re-pin."""
    runs = tmp_path / "runs"
    base = _recorded_under_an_old_metric(_real("eval-base", BASELINE), "metric")
    _write(runs, base, _real("eval-new", {}, hours=1))
    assert run_ci(_config(tmp_path, "eval-base"), runs, dataset_root=_no_dataset) == 2
    assert "record a new baseline" in capsys.readouterr().out
    # With no later run the old baseline is only listed, and says it was not re-scored.
    (runs / "eval-new.json").unlink()
    assert run_ci(_config(tmp_path, "eval-base"), runs, dataset_root=_no_dataset) == 0
    assert "no later run of this configuration; not re-scored" in capsys.readouterr().out


@pytest.mark.usefixtures("retired")
def test_compare_refuses_two_records_of_another_version() -> None:
    """Negative: two old records agree with each other, but not with the code that scores them."""
    base = _recorded_under_an_old_metric(scripted_record("b", BASELINE), "metric")
    cand = _recorded_under_an_old_metric(scripted_record("c", {}), "metric")
    with pytest.raises(GateRefused, match="recorded under metric metric-v0"):
        compare(base, cand)
