"""Follow-up 87's remainder: a run record says which model calls were replayed from the local
call cache and which were made in the run (per call, and counted per record), `--no-cache` turns
the cache off, and records written before the marker read as unknown, never as live. Scripted
Gemini transport and synthetic images only (no network, no key)."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_gemini_adapter import (
    CONFIG_FILE,
    RECEIPT,
    FakeClock,
    Gemini,
    _day,
    _extractor,
    _fixture_config,
    _reply,
    _sample,
    _snapshot,
)

from intake_evals import adapters, harness
from intake_evals.__main__ import main
from intake_evals.harness import (
    call_provenance,
    fill_config,
    load_record,
    provenance_line,
    rescore,
    run_eval,
    summary_lines,
    write_record,
)

RUNS = Path(__file__).resolve().parents[2] / "docs" / "runs"
GIT = ("abc1234", False)


def _git() -> tuple[str, bool]:
    return GIT


def _samples(tmp_path: Path) -> list[Any]:
    return [
        _sample(tmp_path, f"cord-v2-dev-000{i}", b"\x89PNG\r\n\x1a\n" + bytes([i])) for i in (1, 2)
    ]


def _run(tmp_path: Path, calls_dir: Path, day: int, script: Any) -> tuple[dict[str, Any], Gemini]:
    clock = FakeClock()
    gemini = Gemini(script, clock)
    extractor = _extractor(gemini, clock, cache=adapters.CallCache(calls_dir, now=_day(day)))
    samples = _samples(tmp_path)
    config = fill_config(_fixture_config(), extractor.prepare(samples))
    return run_eval(config, samples, extractor, git=_git), gemini


def test_a_replayed_run_says_so_per_call_and_in_its_counts(tmp_path: Path) -> None:
    """Day 1 makes every call; day 2, the same configuration, replays every one from the cache
    and makes none. Both records re-score equal; only the provenance tells them apart."""
    calls_dir = tmp_path / "calls"
    answer = lambda _r: _reply(json.dumps(RECEIPT))  # noqa: E731
    live, gemini = _run(tmp_path, calls_dir, 26, answer)
    assert len(gemini.requests) == 6
    for rep in live["repeats"]:
        for p in rep["predictions"]:
            assert p["cached"] is False
            assert p["calls"] == [{"kind": "first", "cached": False, "called_on": "2026-12-26"}]
    assert live["call_provenance"] == {
        "predictions": 6,
        "predictions_unknown": 0,
        "predictions_no_call": 0,
        "predictions_live": 6,
        "predictions_replayed": 0,
        "calls_live": 6,
        "calls_replayed": 0,
        "replayed_call_dates": [],
        "replayed_call_gpus": [],
    }

    replay, gemini = _run(tmp_path, calls_dir, 27, [])
    assert gemini.requests == []
    for rep in replay["repeats"]:
        for p in rep["predictions"]:
            assert p["cached"] is True
            assert p["calls"] == [{"kind": "first", "cached": True, "called_on": "2026-12-26"}]
    found = replay["call_provenance"]
    assert (found["calls_live"], found["calls_replayed"], found["predictions_replayed"]) == (
        0,
        6,
        6,
    )
    assert found["replayed_call_dates"] == ["2026-12-26"]
    assert found["replayed_call_gpus"] == ["unknown"]  # a Gemini call states no GPU
    line = next(x for x in summary_lines(replay) if x.startswith("model calls:"))
    assert line.startswith("model calls: 0 made in this run, 6 replayed from the local call cache")
    assert "2026-12-26" in line
    # The accuracy is the same, so nothing but the marker would have told them apart.
    assert replay["results"]["summary"] == live["results"]["summary"]
    assert rescore(replay)[1] and rescore(live)[1]


def test_a_live_repair_after_a_replayed_first_call_is_live(tmp_path: Path) -> None:
    """Mixed: the first output comes from the cache and is now invalid, so the repair is called
    in this run; the prediction is not 'replayed', and each call says where it came from."""
    calls_dir = tmp_path / "calls"
    sample = _sample(tmp_path)
    clock = FakeClock()
    first = Gemini([_reply("not json"), _reply("still not json")], clock)
    extractor = _extractor(first, clock, cache=adapters.CallCache(calls_dir, now=_day(26)))
    made = extractor(sample)
    assert made.calls is not None and [c.cached for c in made.calls] == [False, False]
    # Drop the stored repair: the next run replays the first call and repairs live.
    (path,) = calls_dir.glob("*.json")
    entry = json.loads(path.read_text(encoding="utf-8"))
    entry["outputs"] = entry["outputs"][:1]
    path.write_text(json.dumps(entry), encoding="utf-8")
    clock2 = FakeClock()
    second = Gemini([_reply(json.dumps(RECEIPT))], clock2)
    again = _extractor(second, clock2, cache=adapters.CallCache(calls_dir, now=_day(27)))(sample)
    assert again.calls is not None
    assert [(c.kind, c.cached, c.called_on) for c in again.calls] == [
        ("first", True, "2026-12-26"),
        ("repair", False, "2026-12-27"),
    ]
    assert len(second.requests) == 1


def test_a_failure_after_retries_still_counts_the_live_call(tmp_path: Path) -> None:
    """Negative: a transient error left after the retries is a failed prediction, not cached;
    its call was made in the run and the record says so (never 'no call')."""
    sample = _sample(tmp_path)
    clock = FakeClock()
    unavailable = lambda _r: httpx.Response(503, json={})  # noqa: E731
    gemini = Gemini(unavailable, clock)
    extractor = _extractor(gemini, clock, cache=adapters.CallCache(tmp_path / "c", now=_day(26)))
    prediction = extractor(sample)
    assert prediction.receipt is None and prediction.calls is not None
    assert [(c.kind, c.cached) for c in prediction.calls] == [("first", False)]


def test_a_sample_refused_before_any_call_has_no_call() -> None:
    """Rules-style predictions report `calls=()`: no model call, neither live nor replayed."""
    record = {
        "repeats": [
            {"repeat": 1, "predictions": [{"calls": [], "cached": False}, {"calls": None}]},
        ]
    }
    found = call_provenance(record)
    assert (found["predictions_no_call"], found["predictions_unknown"]) == (1, 1)
    assert (found["calls_live"], found["calls_replayed"]) == (0, 0)
    assert "1 not reported (unknown, not counted as live)" in provenance_line(record)


def test_an_unreported_provenance_says_the_extractor_did_not_report_its_calls() -> None:
    """Follow-up 710: the line names what is known (the predictions don't report their calls),
    true of an older record and of a future extractor that returns `calls=None` alike; it no
    longer claims the record was written before the marker."""
    record = {"repeats": [{"repeat": 1, "predictions": [{"calls": None}, {}]}]}
    line = provenance_line(record)
    assert line.startswith("model calls: provenance not recorded")
    assert "the extractor did not report its calls" in line
    assert "(written before the call-cache marker" not in line
    # Negative: a record whose predictions report their calls never gets this line
    reported = {"repeats": [{"repeat": 1, "predictions": [{"calls": []}]}]}
    assert "did not report" not in provenance_line(reported)


def test_score_does_not_flag_a_key_a_later_harness_wrote(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Follow-up 690: a stored block with a key this harness doesn't know is compared on the
    known keys only, so `score` passes it and says so, not "DIFFERS"."""
    calls_dir = tmp_path / "calls"
    record, _ = _run(tmp_path, calls_dir, 26, lambda _r: _reply(json.dumps(RECEIPT)))
    future = dict(record)
    future["call_provenance"] = {**record["call_provenance"], "calls_retried_later": 2}
    path = write_record(future, tmp_path / "out")
    assert main(["score", str(path)]) == 0
    printed = capsys.readouterr().out
    assert "DIFFERS" not in printed
    assert "agrees with its predictions' calls on the keys this harness knows" in printed


def test_a_record_without_the_marker_is_unknown_never_live() -> None:
    """Every committed eval record predates the marker: each re-scores equal, and its provenance
    is unknown (no call counted live or replayed)."""
    paths = sorted(RUNS.glob("eval-*.json"))
    assert paths
    for path in paths:
        record = load_record(path)
        found = call_provenance(record)
        if "call_provenance" in record:  # written after the marker
            stored = record["call_provenance"]  # older blocks lack later keys (row 690)
            assert {k: found[k] for k in stored} == stored
            continue
        assert found["predictions_unknown"] == found["predictions"] > 0, path.name
        assert (found["calls_live"], found["calls_replayed"]) == (None, None)
        assert provenance_line(record).startswith("model calls: provenance not recorded")
        if not harness.version_differences(record):  # a retired version is not re-scored
            assert rescore(record)[1], path.name


def test_score_flags_a_provenance_edited_after_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Negative: a record whose stored counts claim live calls its predictions replayed fails
    `score` (exit 1), though its results re-score equal."""
    calls_dir = tmp_path / "calls"
    _run(tmp_path, calls_dir, 26, lambda _r: _reply(json.dumps(RECEIPT)))
    replay, _ = _run(tmp_path, calls_dir, 27, [])
    edited = dict(replay)
    edited["call_provenance"] = {**replay["call_provenance"], "calls_live": 6, "calls_replayed": 0}
    out = tmp_path / "out"
    path = write_record(edited, out)
    assert main(["score", str(path)]) == 1
    printed = capsys.readouterr().out
    assert "call_provenance DIFFERS" in printed
    assert "re-scored results equal the recorded results" in printed
    clean = write_record({**replay, "run_id": replay["run_id"] + "-b"}, out)
    assert main(["score", str(clean)]) == 0


def test_cli_no_cache_makes_every_call_in_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`run --no-cache` sets INTAKE_EVALS_NO_CALL_CACHE=1 before the extractor factory reads it:
    a configuration cached in full is called again, and the record counts every call live."""
    monkeypatch.setenv(adapters.ENV_CORD_DIR, str(_snapshot(tmp_path / "raw")))
    # Recorded by monkeypatch, so the "1" that `--no-cache` sets is undone after the test.
    monkeypatch.setenv(adapters.ENV_NO_CALL_CACHE, "0")
    calls_dir = tmp_path / "calls"
    clock = FakeClock()
    gemini = Gemini(lambda _r: _reply(json.dumps(RECEIPT)), clock)

    def factory() -> adapters.ModelExtractor:
        off = adapters.os.environ.get(adapters.ENV_NO_CALL_CACHE, "") not in ("", "0")
        cache = None if off else adapters.CallCache(calls_dir, now=_day(26))
        return _extractor(gemini, clock, cache=cache)

    module = types.ModuleType("stub_provenance_adapters")
    module.gemini = factory  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module.__name__, module)
    out = tmp_path / "runs"
    args = ["run", "--config", str(CONFIG_FILE), "--samples", "intake_evals.adapters:dev_sample"]
    args += ["--extractor", f"{module.__name__}:gemini", "--out-dir", str(out)]
    assert main(args) == 0
    assert len(gemini.requests) == 90
    assert main(args) == 0  # wholly cached: no call
    assert len(gemini.requests) == 90
    assert main([*args, "--no-cache"]) == 0
    assert len(gemini.requests) == 180
    records = sorted((load_record(p) for p in out.glob("eval-*.json")), key=lambda r: r["date"])
    counts = sorted(
        (r["call_provenance"]["calls_live"], r["call_provenance"]["calls_replayed"])
        for r in records
    )
    assert counts == [(0, 90), (90, 0), (90, 0)]
    assert sum("call cache off" in r["configuration"]["notes"] for r in records) == 1
    assert all(r["record_format"] == harness.RECORD_FORMAT == "eval-run-v1" for r in records)
