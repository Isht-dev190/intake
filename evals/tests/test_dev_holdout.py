"""The dev holdout (docs/evals/dev-holdout.md) and the paired comparison made on it. Every record
here is built from scripted predictions on hand-written truth, in a temporary folder. None is a
result."""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, replace
from datetime import timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from gate_fixtures import CONFIG, NOW, scripted, ticking

from intake_evals import adapters, paired, winners
from intake_evals.__main__ import main
from intake_evals.cord import (
    DEV_SPLIT_SIZE,
    REVISION,
    dev_holdout_ids,
    dev_sample_ids,
    sample_id,
    split_dir,
    write_split,
)
from intake_evals.gate import GateRefused, compare, run_ci
from intake_evals.harness import (
    DEV_HOLDOUT,
    PURPOSE_FOR_SPLIT,
    RUNS_DIR,
    RunConfig,
    check_comparable,
    check_run_config,
    check_same_sample,
    run_eval,
)
from intake_evals.publish import PublishRefused, published_row
from intake_evals.types import ModelCall, Sample
from intake_schemas.receipt import Receipt

CONFIGS = Path(__file__).resolve().parents[1] / "configs"
DEV_IDS = [sample_id("dev", i) for i in range(DEV_SPLIT_SIZE)]
HOLDOUT = dev_holdout_ids(DEV_IDS)
LIVE = (ModelCall("first", False, "2026-12-31"),)
# holdout config -> the dev config it copies and that config's receipt-v3 record.
HOLDOUT_CONFIGS = {
    "dev-holdout-ollama-hybrid.json": (
        "eval0-dev-ollama-hybrid.json",
        "eval-20261231-135027-894-b5b3",
    ),
    "dev-holdout-ollama27b-hybrid.json": (
        "eval0-dev-ollama27b-hybrid.json",
        "eval-20261231-141407-634-ae58",
    ),
}


def _config(name: str) -> RunConfig:
    return RunConfig.from_json(json.loads((CONFIGS / name).read_text(encoding="utf-8")))


def _samples(ids: tuple[str, ...]) -> list[Sample]:
    return [
        Sample(i, "dev", Path("unused"), Receipt(subtotal="9.000", tax="1.000", total="10.000"))
        for i in ids
    ]


def _record(
    run_id: str,
    ids: tuple[str, ...],
    wrong: Mapping[str, Mapping[str, str]] | None = None,
    *,
    hours: int = 0,
    calls: tuple[ModelCall, ...] = LIVE,
    **config: Any,
) -> dict[str, Any]:
    """A dev record of `ids`; `wrong`: sample id -> field -> value, in every repeat."""
    run_config = RunConfig(
        **{
            **asdict(CONFIG),
            "purpose": PURPOSE_FOR_SPLIT["dev"],
            "dataset": "cord-v2",
            "dataset_revision": REVISION,
            **config,
        }
    )
    record = run_eval(
        run_config,
        _samples(ids),
        scripted({r: wrong or {} for r in (1, 2, 3)}, calls),
        now=NOW + timedelta(hours=hours),
        git=lambda: ("fixture", False),
        clock=ticking(),
    )
    record["run_id"] = run_id
    return record


def _holdout(
    run_id: str, name: str = "m/dev-holdout", wrong: Any = None, **kw: Any
) -> dict[str, Any]:
    return _record(run_id, HOLDOUT, wrong, name=name, sample_set=DEV_HOLDOUT, **kw)


# --- the sample -------------------------------------------------------------------------------


def test_the_sample_and_the_holdout_are_disjoint_and_total_100() -> None:
    seeded = dev_sample_ids(DEV_IDS)
    assert (len(seeded), len(HOLDOUT)) == (30, 70)
    assert not set(seeded) & set(HOLDOUT)
    assert set(seeded) | set(HOLDOUT) == set(DEV_IDS) and len(DEV_IDS) == 100
    assert dev_holdout_ids(list(reversed(DEV_IDS))) == HOLDOUT == tuple(sorted(HOLDOUT))


def test_the_adapter_loads_the_holdout_and_marks_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        (
            b"\x89PNG\r\n\x1a\n" + bytes([i]),
            json.dumps({"gt_parse": {"total": {"total_price": "1"}}, "meta": {"image_id": i}}),
        )
        for i in range(DEV_SPLIT_SIZE)
    ]
    write_split(rows, "dev", split_dir("dev", tmp_path / "raw"))
    monkeypatch.setenv(adapters.ENV_CORD_DIR, str(tmp_path / "raw" / REVISION))
    found, seeded = adapters.dev_holdout(), adapters.dev_sample()
    assert tuple(sorted(s.id for s in found)) == HOLDOUT
    assert not {s.id for s in found} & {s.id for s in seeded}
    assert found.run_fields["sample_set"] == DEV_HOLDOUT
    assert "sample_set" not in seeded.run_fields
    assert found.run_fields["sample_seed"] == seeded.run_fields["sample_seed"]


@pytest.mark.parametrize("file_name", HOLDOUT_CONFIGS)
def test_a_holdout_config_is_its_dev_config_pinned_to_the_dev_record(file_name: str) -> None:
    dev_file, run_id = HOLDOUT_CONFIGS[file_name]
    config, dev = _config(file_name), _config(dev_file)
    recorded = json.loads((RUNS_DIR / f"{run_id}.json").read_text(encoding="utf-8"))[
        "configuration"
    ]
    pinned = ("model_source", "model_digest_requested", "prompt_sha256", "parser_version")
    assert config.name == f"{dev.name}/dev-holdout" and config.sample_set == DEV_HOLDOUT
    assert all(getattr(config, k) == recorded[k] is not None for k in pinned)
    same = {**dict.fromkeys(pinned), "name": "", "sample_set": None, "notes": ""}
    assert replace(config, **same) == replace(dev, **same)
    check_run_config(replace(config, gpu="Test GPU"))


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "m", "sample_set": DEV_HOLDOUT},  # would share the dev sample's gate key
        {"name": "m/dev-holdout", "sample_set": None},
        {"name": "m/dev-holdout", "sample_set": "other"},
        {"name": "m/dev-holdout", "sample_set": DEV_HOLDOUT, "split": "train"},
    ],
)
def test_the_name_the_sample_set_and_the_split_go_together(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="all three or none"):
        check_run_config(replace(CONFIG, **changes))


def test_a_holdout_run_refuses_a_document_of_the_selection_sample() -> None:
    with pytest.raises(ValueError, match=r"1 document\(s\) of the seeded selection sample"):
        _record(
            "eval-x",
            (*HOLDOUT, dev_sample_ids(DEV_IDS)[0]),
            name="m/dev-holdout",
            sample_set=DEV_HOLDOUT,
        )


# --- never paired with the selection sample ---------------------------------------------------


def _ci(tmp_path: Path, *records: Mapping[str, Any]) -> int:
    runs = tmp_path / "runs"
    runs.mkdir()
    for r in records:
        (runs / f"{r['run_id']}.json").write_text(json.dumps(r), encoding="utf-8")
    config = tmp_path / "gate.json"
    config.write_text(json.dumps({"tolerance": "0", "baselines": [records[0]["run_id"]]}), "utf-8")
    return run_ci(config, runs, dataset_root=lambda: None)


def test_a_holdout_record_is_never_a_dev_baselines_candidate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Negative: even one edited to carry the dev configuration's own name is not picked."""
    from intake_evals.gate import current_prompt_sha256

    prompt = current_prompt_sha256({"input_mode": CONFIG.input_mode})
    base = _record("eval-base", dev_sample_ids(DEV_IDS), name="m", prompt_sha256=prompt)
    bad = {i: {"total": "0"} for i in HOLDOUT}
    later = _holdout("eval-holdout", wrong=bad, hours=1, prompt_sha256=prompt)
    same_name = _holdout("eval-renamed", wrong=bad, hours=2, prompt_sha256=prompt)
    same_name["configuration"]["name"] = "m"
    assert _ci(tmp_path, base, later, same_name) == 0
    out = capsys.readouterr().out
    assert "no later run of this configuration" in out and "candidate:" not in out


def test_comparisons_across_the_two_sets_are_refused() -> None:
    dev = _record("eval-dev", dev_sample_ids(DEV_IDS), name="m")
    holdout = _holdout("eval-holdout")
    with pytest.raises(ValueError, match="differ in sample_set, sample ids"):
        check_same_sample([dev, holdout])
    with pytest.raises(GateRefused, match="sample_set"):
        compare(dev, holdout)


def test_the_winner_rule_the_winners_file_and_publish_refuse_a_holdout_record(
    tmp_path: Path,
) -> None:
    holdout = _holdout("eval-20261231-120000-000-abcd")
    with pytest.raises(ValueError, match="winner rule applies to the seeded selection sample"):
        check_comparable([holdout])
    with pytest.raises(PublishRefused, match="sample set 'dev-holdout'"):
        published_row(holdout, "0" * 64, historical=False)
    (tmp_path / f"{holdout['run_id']}.json").write_text(json.dumps(holdout), encoding="utf-8")
    entry = {
        "provider": "fake",
        "model_requested": "fake-model",
        "winner": "m/dev-holdout",
        "reference": "ref",
        "decided_on": "2026-12-31",
        "winner_runs": [holdout["run_id"]],
        "other_runs": [],
    }
    path = tmp_path / "winners.json"
    path.write_text(json.dumps({"format": winners.WINNERS_FORMAT, "winners": [entry]}), "utf-8")
    config = {**holdout["configuration"], "winner_decision": "ref"}
    problem = winners.winner_problem(config, winners_file=path, runs_dir=tmp_path)
    assert problem is not None and "is not a dev screening" in problem


# --- the paired comparison --------------------------------------------------------------------


def _plan(**changes: Any) -> paired.Plan:
    data = json.loads(paired.DEFAULT_PLAN.read_text(encoding="utf-8"))
    names = {"baseline": "a/dev-holdout", "candidate": "b/dev-holdout", "resamples": 1000}
    return paired.Plan.from_json({**data, **names, **changes})


def _pair(record: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
    return record, json.dumps(record).encode()


def _wrong(n: int) -> dict[str, dict[str, str]]:
    return {i: {"total": "0"} for i in HOLDOUT[:n]}


def test_the_committed_plan_names_the_two_configs_and_holdout_documents() -> None:
    plan = paired.Plan.from_json(json.loads(paired.DEFAULT_PLAN.read_text(encoding="utf-8")))
    assert [plan.baseline, plan.candidate] == [_config(f).name for f in HOLDOUT_CONFIGS]
    assert (plan.resamples, plan.seed, plan.confidence) == (10_000, 20261231, Fraction(19, 20))
    named, wider = plan.exclusion_sets
    assert named.ids < wider.ids <= set(HOLDOUT)
    assert (named.labelled_add_ons, wider.labelled_add_ons) == (False, True)


def test_bootstrap_by_hand() -> None:
    kw = {"resamples": 1000, "seed": 1, "confidence": Fraction(19, 20)}
    # One field per document: the candidate gets all 4, the baseline 2 of them.
    base, cand = [([1, 1, 0, 0], [1, 1, 1, 1])], [([1, 1, 1, 1], [1, 1, 1, 1])]
    difference, lower, upper = paired.bootstrap(base, cand, **kw)  # type: ignore[arg-type]
    assert difference == Fraction(1, 2) and lower == 0 and upper == 1
    assert paired.bootstrap(base, cand, **kw) == (difference, lower, upper)  # type: ignore[arg-type]
    # Pairing: equal records differ by exactly 0 in every draw, however bad they are.
    assert paired.bootstrap(base, base, **kw) == (0, 0, 0)  # type: ignore[arg-type]
    # Micro, not a mean of documents: 1 of 1 and 0 of 3 is 1/4.
    flat = paired.bootstrap([([0, 0], [1, 3])], [([1, 0], [1, 3])], **kw)  # type: ignore[arg-type]
    assert flat[0] == Fraction(1, 4)


def test_the_candidate_needs_a_lower_end_above_zero() -> None:
    base = _pair(_holdout("eval-a", "a/dev-holdout", _wrong(40)))
    clear = paired.compare(_plan(), base, _pair(_holdout("eval-b", "b/dev-holdout")))
    assert clear["comparisons"][0]["interval"]["lower"]["value"] > 0
    assert clear["verdict"]["recommended"] == "b/dev-holdout"
    # One document better: ahead on the point estimate, not on the interval.
    slight = paired.compare(_plan(), base, _pair(_holdout("eval-b", "b/dev-holdout", _wrong(39))))
    everything = slight["comparisons"][0]
    assert everything["difference"]["value"] > 0 and everything["interval"]["lower"]["num"] == 0
    assert slight["verdict"]["recommended"] == "a/dev-holdout"
    assert everything["documents_by_field_errors"] == {
        "candidate_better": 1,
        "baseline_better": 0,
        "tied": 69,
    }
    assert [c["documents"] for c in slight["comparisons"]] == [70, 63, 58]


def test_records_off_the_plan_are_refused() -> None:
    a, b = _holdout("eval-a", "a/dev-holdout"), _holdout("eval-b", "b/dev-holdout")
    with pytest.raises(paired.PairedRefused, match="the plan's baseline is 'a/dev-holdout'"):
        paired.compare(_plan(), _pair(b), _pair(a))
    dev = _record("eval-dev", dev_sample_ids(DEV_IDS), name="b")
    with pytest.raises(paired.PairedRefused, match="sample_set"):
        paired.compare(_plan(), _pair(a), _pair(dev))
    other_prompt = _holdout("eval-b", "b/dev-holdout", prompt_sha256="1" * 64)
    with pytest.raises(paired.PairedRefused, match="differ in prompt_sha256"):
        paired.compare(_plan(), _pair(a), _pair(other_prompt))
    replayed = _holdout("eval-b", "b/dev-holdout", calls=(ModelCall("first", True, "2026-12-30"),))
    with pytest.raises(paired.PairedRefused, match="not every model call"):
        paired.compare(_plan(), _pair(a), _pair(replayed))
    with pytest.raises(paired.PairedRefused, match="names no sample"):
        stray = [{"name": "x", "reason": "x", "ids": ["cord-v2-dev-0002"]}]
        paired.compare(_plan(exclusion_sets=stray), _pair(a), _pair(b))


def test_cli_writes_a_record_that_verifies(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = []
    for run_id, name, wrong in (("eval-a", "a", _wrong(5)), ("eval-b", "b", _wrong(2))):
        path = tmp_path / f"{run_id}.json"
        path.write_text(json.dumps(_holdout(run_id, f"{name}/dev-holdout", wrong)), "utf-8")
        files.append(str(path))
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(_plan().data), encoding="utf-8")
    args = ["paired", "--plan", str(plan), "--baseline", files[0], "--candidate", files[1]]
    assert main([*args, "--out-dir", str(tmp_path)]) == 0
    assert "labels unaudited" in capsys.readouterr().out
    (written,) = tmp_path.glob("paired-comparison-*.json")
    assert main(["paired", "--verify", str(written)]) == 0
    data = json.loads(written.read_text(encoding="utf-8"))
    data["verdict"]["recommended"] = "b/dev-holdout"
    written.write_text(json.dumps(data), encoding="utf-8")
    assert main(["paired", "--verify", str(written)]) == 1
    assert main(["paired", "--baseline", files[0]]) == 2


# -- which plan a comparison used (pre-push review of 2027-01-01, L3) ---------------------------

COMPARISONS = {  # the two records made before `plan_source` existed
    "paired-comparison-20261231-200204-997-ff73": "is the pre-registered one",
    "paired-comparison-20261231-200252-911-f7c5": "is NOT the pre-registered one",
}


def _paired_records(tmp_path: Path) -> tuple[Path, Path]:
    found = []
    for run_id, name in (("eval-a", "a/dev-holdout"), ("eval-b", "b/dev-holdout")):
        path = tmp_path / f"{run_id}.json"
        path.write_text(json.dumps(_holdout(run_id, name)), encoding="utf-8")
        found.append(path)
    return found[0], found[1]


def _plan_file(path: Path) -> Path:
    path.write_text(json.dumps(dict(_plan().data)), encoding="utf-8")
    return path


def test_the_committed_plan_is_the_pre_registered_one() -> None:
    """An edit of the committed plan fails here: it would be another plan."""
    found = paired.PlanFile.read(paired.DEFAULT_PLAN)
    assert found.source() == {
        "path": "evals/configs/dev-holdout-comparison.json",
        "sha256": paired.PRE_REGISTERED_PLAN_SHA256,
        "pre_registered": True,
    }


def test_a_comparison_by_another_plan_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Negative: the record names the file and its hash, never marks it, prints no local path, and
    verifies; the same record claiming to be pre-registered does not."""
    base, cand = _paired_records(tmp_path)
    plan = _plan_file(tmp_path / "post-hoc.json")
    args = ["paired", "--plan", str(plan), "--baseline", str(base), "--candidate", str(cand)]
    assert main([*args, "--out-dir", str(tmp_path)]) == 0
    assert "plan: post-hoc.json (sha256 " in capsys.readouterr().out
    (path,) = tmp_path.glob("paired-comparison-*.json")
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["plan_source"] == {
        "path": "post-hoc.json",
        "sha256": hashlib.sha256(plan.read_bytes()).hexdigest(),
        "pre_registered": False,
    }
    assert main(["paired", "--verify", str(path)]) == 0
    assert "NOT the pre-registered plan" in capsys.readouterr().out

    for claim in (
        {"pre_registered": True},
        {"pre_registered": True, "sha256": paired.PRE_REGISTERED_PLAN_SHA256},
    ):
        false = {**record, "plan_source": {**record["plan_source"], **claim}}
        path.write_text(json.dumps(false), encoding="utf-8")
        assert main(["paired", "--verify", str(path)]) == 1
        assert "DIFFERS in plan_source" in capsys.readouterr().out


@pytest.mark.parametrize("run_id", COMPARISONS)
def test_the_committed_comparisons_still_verify(
    run_id: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["paired", "--verify", str(RUNS_DIR / f"{run_id}.json")]) == 0
    out = capsys.readouterr().out
    assert "re-run gives the same" in out
    assert f"plan: file not recorded; the plan it holds {COMPARISONS[run_id]}" in out
