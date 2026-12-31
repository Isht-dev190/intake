"""`python -m intake_evals publish` (S4.6, follow-up 97): what may reach the eval_results table.

No database here (apps/api/tests/test_eval_results.py covers the write and the read). Records
are built in tmp_path by the harness with scripted predictions; the ones shaped like results
(`dataset` "cord-v2", a result purpose) exist only to test acceptance and are never written to
docs/runs/, which the publish CLI requires, so none of them can be published.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from gate_fixtures import BASELINE, scripted_record

from intake_evals.__main__ import main
from intake_evals.harness import (
    PURPOSE_FOR_SPLIT,
    RUNS_DIR,
    RunConfig,
    StopRun,
    call_provenance,
    stopped_record,
)
from intake_evals.publish import (
    NO_PROVENANCE_COLUMN,
    PublishRefused,
    check_traceable,
    git_unchanged,
    in_registry,
    load_for_publish,
    published_row,
    record_sha256,
    replayed_problem,
    stored_provenance_agrees,
)
from intake_evals.types import ModelCall

RUN_ID = "eval-20261225-090000-000-abcd"
SHA = "0" * 64
# The one real record (docs/runs/): receipt-v1, a retired schema version.
REAL = RUNS_DIR / "eval-20261226-081234-447-91ec.json"
# Every model call made in the run (follow-up 611: the only provenance publish accepts).
LIVE = (ModelCall("first", False, "2026-12-25"),)
REPLAYED = (ModelCall("first", True, "2026-12-24"),)


def _shaped_like_a_result(
    model_calls: tuple[ModelCall, ...] | None = LIVE, **config: Any
) -> dict[str, Any]:
    """A record whose configuration is not a fixture's: dev split, its purpose, CORD v2."""
    purpose = PURPOSE_FOR_SPLIT["dev"]
    record = scripted_record(
        RUN_ID, BASELINE, model_calls=model_calls, dataset="cord-v2", purpose=purpose, **config
    )
    record["purpose"] = purpose
    return record


def _write(directory: Path, record: dict[str, Any], name: str | None = None) -> Path:
    path = directory / (name or f"{record['run_id']}.json")
    path.write_text(json.dumps(record, indent=2), encoding="utf-8", newline="\n")
    return path


def _yes(_: object) -> bool:
    return True


def test_a_current_record_becomes_a_row_of_its_own_values() -> None:
    record = _shaped_like_a_result()
    row = published_row(record, SHA, historical=False)
    summary = record["results"]["summary"]
    assert row["run_id"] == RUN_ID and row["record_sha256"] == SHA
    assert row["field_accuracy"] == summary["field_accuracy"]
    assert row["fully_correct"] == summary["fully_correct"]
    assert row["field_accuracy_per_repeat"] == [
        {"repeat": r["repeat"], "field_accuracy": r["field_accuracy"]}
        for r in record["results"]["per_repeat"]
    ]
    assert (row["sample_count"], row["repeats"]) == (summary["docs"], summary["repeats"])
    assert row["models_served"] == summary["model_served"]
    assert row["pipeline_sha"] == record["pipeline_sha"]
    assert row["working_tree_dirty"] is False
    assert row["labels_audited"] is False  # the config states none: unaudited
    assert row["historical"] is False
    assert row["schema_version"] == record["schema"]["version"]
    assert row["prompt_sha256"] == record["configuration"]["prompt_sha256"]


def test_only_an_explicit_true_counts_as_audited() -> None:
    assert published_row(_shaped_like_a_result(labels_audited=True), SHA, historical=False)[
        "labels_audited"
    ]


def test_a_stopped_runs_failure_record_is_refused() -> None:
    config = RunConfig(
        name="x",
        purpose=PURPOSE_FOR_SPLIT["dev"],
        provider="fake",
        input_mode="text-first",
        thinking=False,
        split="dev",
    )
    failure = stopped_record(config, StopRun("quota"), git=("abc1234", False))
    with pytest.raises(PublishRefused, match="stopped run"):
        published_row(failure, SHA, historical=False)
    with pytest.raises(PublishRefused, match="stopped run"):
        published_row(failure, SHA, historical=True)


def test_a_test_fixture_is_refused() -> None:
    fixture = scripted_record(RUN_ID, BASELINE)  # dataset "synthetic", the fixture purpose
    with pytest.raises(PublishRefused, match="test fixture"):
        published_row(fixture, SHA, historical=False)


def test_a_record_whose_results_were_edited_is_refused() -> None:
    record = _shaped_like_a_result()
    record["results"]["summary"]["field_accuracy"]["mean"]["num"] += 1
    with pytest.raises(PublishRefused, match="re-scored results differ"):
        published_row(record, SHA, historical=False)


def test_a_retired_version_needs_the_historical_flag_and_is_marked() -> None:
    record = _shaped_like_a_result()
    record["schema"]["version"] = "receipt-v1"  # harness.RETIRED_SCHEMA_VERSIONS
    with pytest.raises(PublishRefused, match="--historical"):
        published_row(record, SHA, historical=False)
    row = published_row(record, SHA, historical=True)
    assert row["historical"] is True and row["schema_version"] == "receipt-v1"


def test_the_historical_flag_on_a_current_record_is_refused() -> None:
    with pytest.raises(PublishRefused, match="retired version"):
        published_row(_shaped_like_a_result(), SHA, historical=True)


def test_an_unknown_version_is_refused_even_as_historical() -> None:
    record = _shaped_like_a_result()
    record["metric_version"] = "metric-v9"
    for historical in (False, True):
        with pytest.raises(PublishRefused, match="neither the code's"):
            published_row(record, SHA, historical=historical)


def test_fewer_than_three_repeats_are_refused() -> None:
    # A fixture may have 2 repeats; relabelled as a result, its re-score still matches.
    record = scripted_record(RUN_ID, BASELINE, model_calls=LIVE, repeats=2)
    purpose = PURPOSE_FOR_SPLIT["dev"]
    record["configuration"] |= {"dataset": "cord-v2", "purpose": purpose}
    record["purpose"] = purpose
    with pytest.raises(PublishRefused, match="at least 3"):
        published_row(record, SHA, historical=False)


def test_a_purpose_the_split_does_not_allow_is_refused() -> None:
    record = _shaped_like_a_result()
    record["purpose"] = record["configuration"]["purpose"] = PURPOSE_FOR_SPLIT["test"]
    with pytest.raises(PublishRefused, match="purpose"):
        published_row(record, SHA, historical=False)


def test_a_run_with_label_exclusions_is_refused() -> None:
    """Negative (review of 2026-12-27): eval_results can't show that documents were dropped, so a
    run that excluded some would be published as if it ran on the full sample."""
    record = _shaped_like_a_result()
    record["configuration"]["label_exclusions"] = "v1"
    record["configuration"]["label_exclusions_sha256"] = "a" * 64
    with pytest.raises(PublishRefused, match="label exclusions"):
        published_row(record, SHA, historical=False)
    only_hash = _shaped_like_a_result()
    only_hash["configuration"]["label_exclusions_sha256"] = "a" * 64
    with pytest.raises(PublishRefused, match="label exclusions"):
        published_row(only_hash, SHA, historical=True)


def test_a_run_with_its_own_call_timeout_is_refused() -> None:
    """Negative (follow-up 1001): the published row can't say the run waited longer for a call
    than the extract worker does."""
    record = _shaped_like_a_result()
    record["configuration"]["call_timeout_s"] = 300
    with pytest.raises(PublishRefused, match="per-call timeout"):
        published_row(record, SHA, historical=False)
    record["configuration"]["call_timeout_s"] = None  # as every new record without one states it
    assert published_row(record, SHA, historical=False)


def test_a_malformed_record_is_refused_not_crashed() -> None:
    record = _shaped_like_a_result()
    del record["results"]
    with pytest.raises(PublishRefused, match="malformed"):
        published_row(record, SHA, historical=False)


def test_traceability_checks(tmp_path: Path) -> None:
    record = _shaped_like_a_result()
    path = _write(tmp_path, record)
    check_traceable(path, RUN_ID, runs_dir=tmp_path, registered=_yes, committed=_yes)
    cases: list[tuple[Path, Path, Callable[[Any], bool], Callable[[Any], bool], str]] = [
        (path, RUNS_DIR, _yes, _yes, "docs"),  # not in docs/runs/
        (_write(tmp_path, record, "other.json"), tmp_path, _yes, _yes, "<run_id>.json"),
        (path, tmp_path, _yes, lambda _: False, "not committed"),
        (path, tmp_path, lambda _: False, _yes, "results registry"),
    ]
    for where, runs_dir, registered, committed, match in cases:
        with pytest.raises(PublishRefused, match=match):
            check_traceable(
                where, RUN_ID, runs_dir=runs_dir, registered=registered, committed=committed
            )


def test_load_hashes_the_file_bytes_and_refuses_what_is_not_json(tmp_path: Path) -> None:
    path = _write(tmp_path, _shaped_like_a_result())
    row = load_for_publish(path, runs_dir=tmp_path, registered=_yes, committed=_yes)
    assert row["record_sha256"] == record_sha256(path.read_bytes())
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(PublishRefused, match="JSON"):
        load_for_publish(path, runs_dir=tmp_path, registered=_yes, committed=_yes)


def test_the_registry_check_reads_table_rows(tmp_path: Path) -> None:
    registry = tmp_path / "PROJECT.md"
    registry.write_text(f"intro {RUN_ID}\n| {RUN_ID} | 2026-12-25 | ... |\n", encoding="utf-8")
    assert in_registry(RUN_ID, registry)
    assert not in_registry("eval-20261225-090000-000-ffff", registry)


def test_git_unchanged_refuses_a_file_outside_the_repository(tmp_path: Path) -> None:
    path = _write(tmp_path, _shaped_like_a_result())
    assert git_unchanged(path) is False


def test_the_real_record_is_refused_even_as_historical_for_unknown_provenance() -> None:
    """The first recorded eval run is of receipt-v1 (retired): it can't be re-scored, so it
    needs --historical; and it predates the call-cache marker, so its provenance is unknown and
    it is refused with the flag too (follow-up 611), as is every committed record so far."""
    with pytest.raises(PublishRefused, match="--historical"):
        load_for_publish(REAL, committed=_yes)
    with pytest.raises(PublishRefused, match="unknown, not counted as made in the run"):
        load_for_publish(REAL, historical=True, committed=_yes)


# -- call provenance (follow-up 611) ----------------------------------------------------------


def test_a_record_whose_calls_were_all_made_in_its_run_is_published() -> None:
    record = _shaped_like_a_result()
    assert record["call_provenance"]["calls_live"] == 9  # 3 docs x 3 repeats, one call each
    assert replayed_problem(record) is None
    assert published_row(record, SHA, historical=False)["run_id"] == RUN_ID


def test_a_record_with_no_model_call_is_not_refused_as_replayed() -> None:
    """The rules baseline reports `calls: []`: nothing was replayed, so it is not refused."""
    record = _shaped_like_a_result(model_calls=())
    assert record["call_provenance"]["predictions_no_call"] == 9
    assert published_row(record, SHA, historical=False)["run_id"] == RUN_ID


def test_a_replayed_record_is_refused() -> None:
    """Negative: outputs replayed from the local call cache are not the run's own calls."""
    record = _shaped_like_a_result(model_calls=REPLAYED)
    with pytest.raises(PublishRefused, match="9 of 9 model call\\(s\\) were replayed") as refused:
        published_row(record, SHA, historical=False)
    assert "2026-12-24" in str(refused.value) and "--no-cache" in str(refused.value)


def test_a_partly_replayed_record_is_refused() -> None:
    record = _shaped_like_a_result()
    first = record["repeats"][0]["predictions"][0]
    first["calls"] = [{"kind": "first", "cached": True, "called_on": "2026-12-24"}]
    first["cached"] = True
    record["call_provenance"] = call_provenance(record)
    with pytest.raises(PublishRefused, match="1 of 9 model call"):
        published_row(record, SHA, historical=False)


def test_an_old_record_without_provenance_is_unknown_not_live() -> None:
    """Negative: a record written before the marker (`calls` absent, no `call_provenance`) is
    refused as unknown, never published as live."""
    record = _shaped_like_a_result(model_calls=None)
    for rep in record["repeats"]:
        for p in rep["predictions"]:
            del p["calls"], p["cached"]
    del record["call_provenance"]
    with pytest.raises(PublishRefused, match="9 of 9 prediction\\(s\\) don't say"):
        published_row(record, SHA, historical=False)


def test_a_stored_provenance_edited_to_live_is_refused() -> None:
    """Negative: a stored `call_provenance` claiming live calls the predictions replayed."""
    record = _shaped_like_a_result(model_calls=REPLAYED)
    record["call_provenance"] = {
        **record["call_provenance"],
        "calls_live": 9,
        "calls_replayed": 0,
    }
    with pytest.raises(PublishRefused, match="stored call_provenance differs"):
        published_row(record, SHA, historical=False)


def test_a_stored_provenance_is_compared_on_the_known_keys() -> None:
    """A key the harness gains later doesn't make an older block differ (review of wave 18), and
    a key a later harness wrote that this one doesn't know is not compared (follow-up 690); a
    block that is not a mapping, or holds no known key, still differs."""
    from intake_api.eval_results import PUBLISHED_COLUMNS

    record = _shaped_like_a_result()
    found = call_provenance(record)
    record["call_provenance"] = {k: v for k, v in found.items() if k != "replayed_call_dates"}
    assert replayed_problem(record) is None
    assert stored_provenance_agrees(record["call_provenance"], found)
    future = {**found, "calls_from_the_future": 1}
    assert stored_provenance_agrees(future, found)
    record["call_provenance"] = future
    assert replayed_problem(record) is None
    assert set(published_row(record, SHA, historical=False)) == PUBLISHED_COLUMNS
    # Negative
    assert not stored_provenance_agrees([], found)
    assert not stored_provenance_agrees({}, found)
    assert not stored_provenance_agrees({"calls_from_the_future": 1}, found)
    assert not stored_provenance_agrees({**future, "calls_live": found["calls_live"] + 1}, found)
    record["call_provenance"] = {"calls_from_the_future": 1}
    with pytest.raises(PublishRefused, match="stored call_provenance differs"):
        published_row(record, SHA, historical=False)


def test_a_future_key_does_not_hide_a_replayed_record() -> None:
    """Negative: an unknown stored key is not compared, but publish still decides from the
    recomputed calls, so a replayed record stays refused whatever the block adds."""
    record = _shaped_like_a_result(model_calls=REPLAYED)
    record["call_provenance"] = {**call_provenance(record), "calls_from_the_future": 0}
    with pytest.raises(PublishRefused, match="were replayed from the local call cache"):
        published_row(record, SHA, historical=False)


@pytest.mark.parametrize("cached", [None, "missing", "false", 0])
def test_a_call_whose_cached_is_not_a_bool_is_a_malformed_record(cached: Any) -> None:
    """Negative: `harness.call_provenance` counts any call not marked `cached: true` as made in
    the run, so a missing or non-bool mark (only an edited record has one) is refused, not
    read as live."""
    record = _shaped_like_a_result()
    call = record["repeats"][0]["predictions"][0]["calls"][0]
    if cached == "missing":
        del call["cached"]
    else:
        call["cached"] = cached
    del record["call_provenance"]
    with pytest.raises(PublishRefused, match="malformed record"):
        published_row(record, SHA, historical=False)


def test_the_synthetic_rules_extractor_reports_no_model_call() -> None:
    """Its records say "no model call", not "provenance not recorded" (review of wave 18)."""
    from intake_evals import synthetic

    extractor = synthetic.rules_extractor()
    sample = next(iter(synthetic.samples()))
    assert extractor(sample).calls == ()


def test_allow_replayed_is_refused_while_no_column_can_carry_it() -> None:
    """--allow-replayed: eval_results (0024, 0025) has no column for provenance, so the row
    could not say its outputs were replayed: refused with that reason, nothing published."""
    from intake_api.eval_results import PUBLISHED_COLUMNS

    # When a migration adds one, this fails: then publish should write it (follow-up 690).
    assert not {c for c in PUBLISHED_COLUMNS if any(w in c for w in ("replay", "cache", "proven"))}
    for calls in (REPLAYED, None):
        record = _shaped_like_a_result(model_calls=calls)
        with pytest.raises(PublishRefused, match="no column") as refused:
            published_row(record, SHA, historical=False, allow_replayed=True)
        assert NO_PROVENANCE_COLUMN in str(refused.value)
    # The flag changes nothing for a live record.
    live = published_row(_shaped_like_a_result(), SHA, historical=False, allow_replayed=True)
    assert set(live) == PUBLISHED_COLUMNS


def test_cli_refuses_a_replayed_record_with_and_without_the_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import intake_evals.publish as publish

    async def no_database(_: object) -> str:
        raise AssertionError("connected for a refused record")

    monkeypatch.setattr(publish, "_publish", no_database)
    runs = tmp_path / "runs"
    runs.mkdir()
    path = _write(runs, _shaped_like_a_result(model_calls=REPLAYED))
    real_load = publish.load_for_publish

    def load(p: Path, historical: bool, allow_replayed: bool) -> dict[str, Any]:
        return real_load(
            p,
            historical=historical,
            allow_replayed=allow_replayed,
            runs_dir=runs,
            registered=_yes,
            committed=_yes,
        )

    monkeypatch.setattr(publish, "load_for_publish", load)
    assert main(["publish", str(path)]) == 2
    assert "were replayed from the local call cache" in capsys.readouterr().err
    assert main(["publish", str(path), "--allow-replayed"]) == 2
    assert "no column that can carry call provenance" in capsys.readouterr().err


def test_cli_refuses_a_record_outside_docs_runs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, _shaped_like_a_result())
    assert main(["publish", str(path)]) == 2
    assert "publish: refused" in capsys.readouterr().err


def test_cli_refuses_a_stopped_record(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = RunConfig(
        name="x",
        purpose=PURPOSE_FOR_SPLIT["dev"],
        provider="fake",
        input_mode="text-first",
        thinking=False,
        split="dev",
    )
    failure = stopped_record(config, StopRun("quota"), git=("abc1234", False))
    path = _write(tmp_path, failure)
    assert main(["publish", str(path)]) == 2
    assert "stopped run" in capsys.readouterr().err


@pytest.mark.parametrize("reason", ["", " padded", "x" * 501, "two\nlines", "bidi \u202e"])
def test_cli_unpublish_refuses_a_reason_that_is_not_plain_text_before_connecting(
    reason: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow-up 204: the reason is checked before any database connection (the write and the
    table's own CHECK are tested in apps/api/tests/test_eval_results.py)."""
    import intake_evals.publish as publish

    def no_database(*_: object) -> str:
        raise AssertionError("connected for a reason that is refused")

    monkeypatch.setattr(publish, "_unpublish", no_database)
    assert main(["unpublish", RUN_ID, "--reason", reason]) == 2
    assert "unpublish: refused" in capsys.readouterr().err


def test_cli_publish_of_a_withdrawn_result_says_so_and_exits_2(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fixer review of 2026-12-27: re-publishing a withdrawn result's record writes nothing
    and must not look like success ("unchanged", exit 0), or an operator who withdrew by
    mistake believes the result is back on the page."""
    import intake_evals.publish as publish

    row = {"run_id": RUN_ID}
    monkeypatch.setattr(publish, "load_for_publish", lambda path, historical, allow_replayed: row)

    async def withdrawn(_: object) -> str:
        return f"{publish.WITHDRAWN_PREFIX} 2026-12-27: found wrong; not shown)"

    monkeypatch.setattr(publish, "_publish", withdrawn)
    assert main(["publish", f"docs/runs/{RUN_ID}.json"]) == 2
    err = capsys.readouterr().err
    assert "withdrawn 2026-12-27: found wrong; not shown" in err


def test_cli_unpublish_needs_a_reason(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        main(["unpublish", RUN_ID])
    assert exited.value.code == 2
    assert "--reason" in capsys.readouterr().err


# -- the test split: a recorded winner's run only (ADR 0014, intake_evals.winners) -------------


def _as_test_split(**config: Any) -> dict[str, Any]:
    record = _shaped_like_a_result(model_calls=())
    purpose = PURPOSE_FOR_SPLIT["test"]
    record["purpose"] = purpose
    record["configuration"] = {
        **record["configuration"],
        "split": "test",
        "purpose": purpose,
        "sample_seed": None,
        **config,
    }
    return record


def test_a_test_split_row_needs_the_recorded_winner_and_its_decision() -> None:
    reference = "ADR 0014 note: Eval 0 winner for Ollama (2026-12-29, the maintainer)"
    rules = {"name": "rules", "provider": "rules", "model_requested": "rules-baseline-v1"}
    row = published_row(_as_test_split(**rules, winner_decision=reference), SHA, historical=False)
    assert row["run_id"] == RUN_ID
    # Negative: no decision, another decision, or a configuration that is not the winner.
    for changes in (
        {**rules},
        {**rules, "winner_decision": "another decision"},
        {**rules, "name": "rules-2", "winner_decision": reference},
        {"winner_decision": reference},
    ):
        with pytest.raises(PublishRefused, match="not a recorded winner's test-split run"):
            published_row(_as_test_split(**changes), SHA, historical=False)
