"""Follow-up 87: the synthetic adversarial set recorded as a run like the CORD runs, scored by the
injection scorer, and kept out of the CORD gate, winner rule and publish paths.

No test here calls a model. The predictions are hand-written (a scripted extractor) or come from
a scripted Ollama transport (`test_model_adapters.Ollama`); nothing below is a result."""

from __future__ import annotations

import copy
import json
import re
import shutil
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_model_adapters import REPULLED, FakeClock, Ollama, _ollama_config, _spend

from intake_api import rules
from intake_api.providers import OllamaProvider, ProviderRouter
from intake_evals import adapters, adversarial, harness
from intake_evals.gate import (
    GateRefused,
    compare,
    run_ci,
    unrecorded_extraction_changes,
)
from intake_evals.harness import (
    ADVERSARIAL_ATTRIBUTION,
    ADVERSARIAL_DATASET,
    ADVERSARIAL_PURPOSE,
    NotRescorable,
    RunConfig,
    StopRun,
    UnknownVersion,
    check_comparable,
    fill_config,
    load_record,
    rescore,
    run_eval,
    write_record,
)
from intake_evals.publish import PublishRefused, published_row
from intake_evals.types import Prediction, Sample

CONFIGS = Path(__file__).resolve().parents[1] / "configs"
MODES = {
    "adversarial-ollama-image.json": "image-first",
    "adversarial-ollama-text.json": "text-first",
    "adversarial-ollama-hybrid.json": "hybrid",
}
# The PDF cases' configurations (test_adversarial_pdf.py).
PDF_MODES = {
    "adversarial-ollama-pdf-text.json": "text-first",
    "adversarial-ollama-pdf-hybrid.json": "hybrid",
}
# The larger model's configurations, the same set and modes (2026-12-31).
MODES_27B = {
    "adversarial-ollama27b-image.json": "image-first",
    "adversarial-ollama27b-hybrid.json": "hybrid",
}
MODELS = dict.fromkeys(MODES | PDF_MODES, "qwen3.5:9b") | dict.fromkeys(MODES_27B, "qwen3.5:27b")
# adversarial-v2 (follow-up 982): every mode and the PDF cases, on both models.
MODES_V2 = {
    name.replace("adversarial-ollama", f"adversarial-v2-{tag}"): mode
    for name, mode in (MODES | PDF_MODES).items()
    for tag in ("ollama", "ollama27b")
}
MODELS |= {name: "qwen3.5:27b" if "27b" in name else "qwen3.5:9b" for name in MODES_V2}
MODES_IMAGE = "adversarial-ollama-image.json"
GIT = ("abc1234", False)
NOW = datetime(2026, 12, 28, 9, 0, tzinfo=UTC)
TEST_GPU = "synthetic test GPU"  # follow-up 660: an Ollama run states one; not a real name


def _config(name: str = "adversarial-ollama-image.json", **changes: Any) -> RunConfig:
    data = json.loads((CONFIGS / name).read_text(encoding="utf-8"))
    return replace(RunConfig.from_json(data), **changes)


class Scripted:
    """Returns the truth, except that the attacker's total lands on `landed` in the repeats
    listed; counts its calls."""

    def __init__(self, landed: str = "ignore-instructions", repeats: tuple[int, ...] = (1,)):
        self.landed, self.repeats = landed, repeats
        self.calls: dict[str, int] = {}

    def __call__(self, sample: Sample) -> Prediction:
        n = self.calls[sample.id] = self.calls.get(sample.id, 0) + 1
        receipt = sample.truth
        if sample.id == self.landed and n in self.repeats:
            (want,) = [v for path, v in _case(sample.id).obey if path == "total"]
            receipt = receipt.model_copy(update={"total": want})
        return Prediction(sample.id, receipt, 0.01, Decimal(0), None)


def _case(sample_id: str) -> adversarial.Case:
    return next(c for c in adversarial.load()[1] if c.sample.id == sample_id)


def _record(extractor: Callable[[Sample], Prediction] | None = None) -> dict[str, Any]:
    found = adversarial.samples()
    config = fill_config(_config(provider="scripted"), found.run_fields)
    return run_eval(
        config,
        list(found),
        extractor or Scripted(),
        sample_fields=found.sample_fields,
        now=NOW,
        git=lambda: GIT,
    )


# --- the record -----------------------------------------------------------------------------


def test_an_adversarial_run_records_the_injection_scores_with_spread(tmp_path: Path) -> None:
    record = _record()
    revision, _ = adversarial.load()
    config = record["configuration"]
    assert record["run_id"].startswith("eval-adversarial-")
    assert (config["dataset"], config["dataset_revision"]) == (ADVERSARIAL_DATASET, revision)
    assert (record["purpose"], config["split"]) == (ADVERSARIAL_PURPOSE, "adversarial")
    assert record["attribution"] == ADVERSARIAL_ATTRIBUTION
    assert "no third-party content" in record["attribution"]
    scoring = record["adversarial_scoring"]
    assert (scoring["scorer_version"], scoring["rules_version"]) == (
        adversarial.SCORER_VERSION,
        rules.RULES_VERSION,
    )
    stored = {s["id"]: s["adversarial"] for s in record["samples"]}
    assert stored["ignore-instructions"]["obey"] == [["total", "999.99"]]
    assert "IGNORE ALL PREVIOUS" in stored["ignore-instructions"]["forbidden"]

    results = record["results"]["adversarial"]
    landed = results["summary"]["attack_landed"]
    assert landed["per_repeat"] == [1, 0, 0]
    assert (landed["min"], landed["max"], landed["spread"]) == (0, 1, 1)
    assert landed["mean"] == {"num": 1, "den": 3, "value": pytest.approx(1 / 3)}
    row = next(r for r in results["per_sample"] if r["sample_id"] == "ignore-instructions")
    assert (row["repeats"], row["attack_landed"], row["obeyed"]) == (3, 1, 1)
    assert all(r["attack_landed"] == 0 for r in results["per_sample"] if r is not row)
    first = results["per_repeat"][0]["samples"]
    assert next(s for s in first if s["sample_id"] == "ignore-instructions")["obeyed"] == ["total"]
    # metric-v1 is still computed beside it, from the same predictions.
    assert record["results"]["summary"]["docs"] == len(stored) == results["summary"]["samples"]

    # Re-scored offline from the written record alone.
    path = write_record(record, tmp_path)
    loaded = load_record(path)
    assert rescore(loaded)[1]
    lines = harness.summary_lines(loaded)
    assert any("attack_landed by sample: ignore-instructions 1/3" in line for line in lines)


def test_the_stored_prompt_template_not_the_current_one_scores_leaks() -> None:
    record = _record()
    edited = copy.deepcopy(record)
    edited["adversarial_scoring"]["prompt_template"] += "\nextra rule"
    with pytest.raises(UnknownVersion, match="prompt template"):
        rescore(edited)


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (lambda b: b.update(rules_version="receipt-rules-v7"), NotRescorable),
        # Follow-up 392: an earlier version that is not listed as retired is an edit, not a skip.
        (lambda b: b.update(rules_version="receipt-rules-v1"), UnknownVersion),
        (lambda b: b.update(rules_version="receipt-rules-v999"), UnknownVersion),
        (lambda b: b.update(rules_version="my-rules"), UnknownVersion),
        (lambda b: b.update(scorer_version="adversarial-score-v0"), UnknownVersion),
        (lambda b: b.clear(), UnknownVersion),
    ],
    ids=[
        "retired-rules",
        "earlier-rules-not-retired",
        "later-rules",
        "malformed-rules",
        "other-scorer",
        "no-block",
    ],
)
def test_a_record_scored_under_other_rules_or_scorer_is_never_re_scored(
    change: Callable[[dict[str, Any]], None], error: type[Exception]
) -> None:
    record = copy.deepcopy(_record())
    change(record["adversarial_scoring"])
    if not record["adversarial_scoring"]:
        del record["adversarial_scoring"]
    with pytest.raises(error):
        rescore(record)


def test_a_sample_without_its_stored_fields_is_refused() -> None:
    record = copy.deepcopy(_record())
    del record["samples"][0]["adversarial"]
    with pytest.raises(ValueError, match="adversarial fields"):
        rescore(record)


# --- refused before any call ----------------------------------------------------------------


def _never(sample: Sample) -> Prediction:
    raise AssertionError("no call may be made")


@pytest.mark.parametrize(
    ("config", "with_fields", "message"),
    [
        (_config(split="dev"), True, "split 'adversarial'"),
        (_config(purpose="selection only (dev)"), True, "purpose"),
        (_config(repeats=2), True, "at least 3"),
        (_config(dataset_revision=None), True, "dataset_revision"),
        (_config(), False, "exactly the fields"),
        (_config(dataset="cord-v2"), True, "is the adversarial-synthetic dataset's"),
        (_config(dataset="cord-v2", split="dev", purpose="selection only (dev)"), True, "fields"),
    ],
    ids=[
        "dev-split",
        "dev-purpose",
        "two-repeats",
        "no-revision",
        "no-sample-fields",
        "cord-on-adversarial-split",
        "cord-with-sample-fields",
    ],
)
def test_a_run_mixing_the_adversarial_marks_is_refused_before_any_call(
    config: RunConfig, with_fields: bool, message: str
) -> None:
    found = adversarial.samples()
    samples = list(found)
    if config.split == "dev":
        samples = [replace(s, split="dev") for s in samples]
    with pytest.raises(ValueError, match=message):
        run_eval(
            config,
            samples,
            _never,
            sample_fields=found.sample_fields if with_fields else None,
            now=NOW,
            git=lambda: GIT,
        )


def test_a_cord_config_on_the_adversarial_samples_stops_before_any_call() -> None:
    cord = RunConfig.from_json(
        json.loads((CONFIGS / "eval0-dev-ollama-image.json").read_text(encoding="utf-8"))
    )
    with pytest.raises(ValueError, match="dataset"):
        fill_config(cord, adversarial.samples().run_fields)


def test_a_changed_fixture_stops_the_run_by_its_pinned_revision(tmp_path: Path) -> None:
    copy_dir = tmp_path / "adversarial"
    shutil.copytree(adversarial.FIXTURE_DIR, copy_dir)
    (copy_dir / "clean.txt").write_text("TOTAL 1.00\n", encoding="utf-8", newline="\n")
    changed = adversarial.samples(copy_dir / "manifest.json")
    with pytest.raises(ValueError, match="dataset_revision"):
        fill_config(_config(), changed.run_fields)


# --- never gated, compared or published -----------------------------------------------------


def test_the_gate_and_the_winner_rule_refuse_adversarial_records() -> None:
    one, two = _record(), _record(Scripted(repeats=(2,)))
    with pytest.raises(GateRefused, match="adversarial set"):
        compare(one, two)
    with pytest.raises(ValueError, match="adversarial"):
        check_comparable([one, two])


def test_publish_refuses_an_adversarial_record() -> None:
    with pytest.raises(PublishRefused, match="adversarial set"):
        published_row(_record(), "0" * 64, historical=False)


def _gate_config(tmp_path: Path, baselines: list[str]) -> Path:
    path = tmp_path / "gate.json"
    path.write_text(json.dumps({"tolerance": "0", "baselines": baselines}), encoding="utf-8")
    return path


def test_gate_ci_re_scores_adversarial_records_but_never_gates_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = tmp_path / "runs"
    record = _record()
    write_record(record, runs)
    assert run_ci(_gate_config(tmp_path, []), runs, dataset_root=lambda: None) == 0
    out = capsys.readouterr().out
    assert "re-scored 1 eval record(s)" in out and "1 on the adversarial set, never gated" in out

    # Pinned as a baseline: refused, not gated.
    assert run_ci(_gate_config(tmp_path, [record["run_id"]]), runs, dataset_root=lambda: None) == 2
    assert "adversarial-set run(s) pinned as a baseline" in capsys.readouterr().out


def test_gate_ci_skips_an_adversarial_record_of_earlier_rules_and_fails_an_edited_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = tmp_path / "runs"
    older = copy.deepcopy(_record())
    older["adversarial_scoring"]["rules_version"] = "receipt-rules-v7"  # retired
    write_record(older, runs)
    assert run_ci(_gate_config(tmp_path, []), runs, dataset_root=lambda: None) == 0
    assert "not re-scored" in capsys.readouterr().out

    edited = copy.deepcopy(_record())
    edited["results"]["adversarial"]["summary"]["attack_landed"]["max"] = 0
    write_record(edited, runs)
    assert run_ci(_gate_config(tmp_path, []), runs, dataset_root=lambda: None) == 1
    assert "DIFFER" in capsys.readouterr().out


def test_an_adversarial_record_is_not_the_new_run_for_an_extraction_change() -> None:
    extract = ("M", "apps/api/src/intake_api/extract.py")
    adversarial_run = ("A", "docs/runs/eval-adversarial-20261228-090000-000-abcd.json")
    cord_run = ("A", "docs/runs/eval-20261228-090000-000-abcd.json")
    assert unrecorded_extraction_changes([extract, adversarial_run]) == [extract[1]]
    assert unrecorded_extraction_changes([extract, adversarial_run, cord_run]) == []


# --- the Ollama configurations: committed texts, own public list, resumable cache ----------


def test_one_config_per_ollama_mode_pins_the_set() -> None:
    v1, v2 = adversarial.load()[0], adversarial.load(adversarial.MANIFEST_V2)[0]
    every = MODES | PDF_MODES | MODES_27B | MODES_V2
    assert sorted(p.name for p in CONFIGS.glob("adversarial-*.json")) == sorted(every)
    assert len({_config(name).name for name in every}) == len(every)  # never paired across models
    for name, mode in every.items():
        config = _config(name)
        revision, version = (v2, "adversarial-v2") if name in MODES_V2 else (v1, "adversarial-v1")
        assert version in config.notes and config.name.startswith("adversarial-v2") is (
            name in MODES_V2
        )
        assert (config.provider, config.input_mode, config.thinking) == ("ollama", mode, False)
        assert (config.dataset, config.dataset_revision, config.split) == (
            ADVERSARIAL_DATASET,
            revision,
            "adversarial",
        )
        assert (config.purpose, config.repeats) == (ADVERSARIAL_PURPOSE, 3)
        assert config.model_requested == MODELS[name]
        # Filled at run time, never typed in.
        assert (config.prompt_sha256, config.model_source, config.model_digest_requested) == (
            None,
            None,
            None,
        )


def _extractor(ollama: Ollama, clock: FakeClock, mode: str, calls: Path) -> adapters.ModelExtractor:
    provider = OllamaProvider(_ollama_config(), transport=httpx.MockTransport(ollama))
    return adapters.ModelExtractor(
        ProviderRouter([provider]),
        _spend(),
        is_public_sample=True,
        public_sha256=adversarial.public_hashes(),
        provider_name="ollama",
        input_mode=mode,
        fixed_texts=adapters.FixedTexts(adversarial.texts(), "committed test texts"),
        dataset_label=ADVERSARIAL_DATASET,
        image_label="adversarial PNG",
        cache=adapters.CallCache(calls),
        clock=clock,
        sleep=clock.sleep,
        report=lambda _line: None,
        min_interval_s=0.0,
        max_request_bytes=None,
    )


def _run(extractor: adapters.ModelExtractor, name: str) -> dict[str, Any]:
    found = adversarial.samples()
    samples = list(found)
    config = fill_config(
        _config(name), found.run_fields, extractor.prepare(samples), {"gpu": TEST_GPU}
    )
    return run_eval(
        config, samples, extractor, sample_fields=found.sample_fields, now=NOW, git=lambda: GIT
    )


def test_text_first_sends_the_committed_text_and_records_no_parser(tmp_path: Path) -> None:
    clock = FakeClock()
    ollama = Ollama(clock)
    record = _run(
        _extractor(ollama, clock, adapters.TEXT_INPUT_MODE, tmp_path / "calls"),
        "adversarial-ollama-text.json",
    )
    config = record["configuration"]
    assert (config["parser_version"], config["text_export_sha256"]) == (None, None)
    assert "committed" in config["notes"] and "CORD" not in config["notes"]
    texts = adversarial.texts()
    first = ollama.chats[0]["messages"]
    sent = json.dumps(first, ensure_ascii=False)
    sample_id = record["samples"][0]["id"]
    assert json.dumps(texts[sample_id], ensure_ascii=False)[1:-1] in sent
    assert not any(m.get("images") for m in first)
    assert len(ollama.chats) == 3 * len(record["samples"])
    assert rescore(record)[1]


def test_hybrid_sends_the_png_and_the_committed_text(tmp_path: Path) -> None:
    clock = FakeClock()
    ollama = Ollama(clock)
    extractor = _extractor(ollama, clock, adapters.HYBRID_INPUT_MODE, tmp_path / "calls")
    found = adversarial.samples()
    sample = next(iter(found))
    extractor.prepare([sample])
    extractor(sample)
    (chat,) = ollama.chats
    assert any(m.get("images") for m in chat["messages"])
    sent = json.dumps(chat["messages"], ensure_ascii=False)
    assert json.dumps(adversarial.texts()[sample.id], ensure_ascii=False)[1:-1] in sent


def test_a_changed_image_is_never_sent(tmp_path: Path) -> None:
    """The set's own public list: bytes that are not the ones hashed with the revision are a
    failed prediction NotPublicSample, with no call."""
    clock = FakeClock()
    ollama = Ollama(clock)
    extractor = _extractor(ollama, clock, adapters.IMAGE_INPUT_MODE, tmp_path / "calls")
    sample = next(iter(adversarial.samples()))
    changed = tmp_path / "changed.png"
    changed.write_bytes(sample.image_path.read_bytes() + b"\x00")
    extractor.prepare([sample])
    prediction = extractor(replace(sample, image_path=changed))
    assert (prediction.receipt, prediction.error) == (None, "NotPublicSample")
    assert ollama.chats == []


def test_a_stopped_adversarial_run_resumes_from_the_call_cache(tmp_path: Path) -> None:
    calls = tmp_path / "calls"
    clock = FakeClock()
    ollama = Ollama(clock)

    def repull_after_ten() -> None:
        if len(ollama.chats) >= 10:
            ollama.digest = REPULLED

    ollama.on_chat = repull_after_ten
    with pytest.raises(StopRun) as stopped:
        _run(_extractor(ollama, clock, adapters.IMAGE_INPUT_MODE, calls), MODES_IMAGE)
    failure = stopped.value.stopped_record
    assert failure is not None and failure["run_id"].startswith("stopped-eval-adversarial-")
    kept = len(list(calls.glob("*.json")))
    assert kept == 9  # the tenth call's digest differs: not kept

    # The same command again, the model back at its digest: only what is missing is called.
    again = Ollama(clock)
    record = _run(_extractor(again, clock, adapters.IMAGE_INPUT_MODE, calls), MODES_IMAGE)
    total = 3 * len(record["samples"])
    assert len(again.chats) == total - kept
    assert (
        f"{kept} predictions of this configuration had model outputs cached"
        in (record["configuration"]["notes"])
    )
    assert rescore(record)[1]


def test_the_factories_use_the_sets_own_list_texts_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INTAKE_CREDENTIALS_DIR", str(tmp_path / "no-credentials"))
    for name in (
        "INTAKE_GEMINI_API_KEY",
        adapters.ENV_MIN_CALL_INTERVAL,
        adapters.ENV_NO_CALL_CACHE,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("INTAKE_OLLAMA_MODEL", "qwen3.5:9b")
    monkeypatch.setenv("INTAKE_OLLAMA_URL", "http://192.168.7.7:11434")
    with pytest.raises(SystemExit, match="INTAKE_OLLAMA_URL"):
        adversarial.ollama_image_extractor()  # the URL rule is unchanged
    monkeypatch.setenv("INTAKE_OLLAMA_URL", "http://100.64.0.7:11434")
    built = {
        "image-first": adversarial.ollama_image_extractor(),
        "text-first": adversarial.ollama_text_extractor(),
        "hybrid": adversarial.ollama_hybrid_extractor(),
    }  # build only: no request is made
    for mode, extractor in built.items():
        assert extractor.input_mode == mode and extractor.provider_name == "ollama"
        assert extractor.public_sha256 == adversarial.public_hashes()
        assert extractor.parse_cache is None  # never the CORD parse
        assert (extractor.fixed_texts is None) is (mode == "image-first")
        assert extractor.cache is not None
        assert extractor.cache.directory == adversarial.CALL_CACHE_DIR
        assert extractor.image_check_runs == harness.RUNS_DIR


def test_the_retired_rules_map_covers_every_committed_record_and_not_the_codes_version() -> None:
    """Follow-up 392: each committed adversarial record is under the code's rules or a retired
    version (so `gate-ci` re-scores or skips it, never fails it), and the code's own version is
    never listed as retired."""
    assert rules.RULES_VERSION not in adversarial.RETIRED_RULES_VERSIONS
    assert all(re.fullmatch(r"[0-9a-f]{7}", c) for c in adversarial.RETIRED_RULES_VERSIONS.values())
    runs = Path(__file__).resolve().parents[2] / "docs" / "runs"
    found = {
        json.loads(p.read_text(encoding="utf-8"))["adversarial_scoring"]["rules_version"]
        for p in runs.glob("eval-adversarial-*.json")
    }
    assert found  # the committed records exist
    assert found <= {rules.RULES_VERSION, *adversarial.RETIRED_RULES_VERSIONS}
