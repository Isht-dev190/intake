"""Follow-up 660 and section 3.3: an Ollama run records the GPU the operator states (Ollama does not
report one), each call cache entry keeps it, and a test-split run (published, ADR 0014) runs only
as a winner recorded in evals/configs/winners.json. Scripted Ollama transport, stub samples: no
network, no stack, no model call. Every GPU string here is synthetic, never a real product name."""

from __future__ import annotations

import json
import sys
import types
from dataclasses import asdict, fields, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_model_adapters import QWEN, FakeClock, Ollama, _ollama_config, _sample, _spend

from intake_api.providers import OllamaProvider, ProviderRouter
from intake_evals import adapters, harness, winners
from intake_evals.__main__ import main
from intake_evals.cord import REVISION, split_dir, write_split
from intake_evals.harness import (
    ENV_GPU,
    RunConfig,
    check_comparable,
    check_gpu,
    check_run_config,
    check_same_gpu,
    load_record,
    rescore,
    run_eval,
    summary_lines,
)
from intake_evals.types import Prediction, Sample
from intake_schemas.receipt import Receipt

CONFIGS = Path(__file__).resolve().parents[1] / "configs"
RUNS = Path(__file__).resolve().parents[2] / "docs" / "runs"
GPU = "synthetic test GPU 1"
OTHER_GPU = "synthetic test GPU 2"
DECISION = "synthetic winner decision (test)"
# The committed decision's reference (evals/configs/winners.json).
REFERENCE = "ADR 0014 note: Eval 0 winner for Ollama (2026-12-29, the maintainer)"
NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
GIT = ("abc1234", False)
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic"
# Committed Ollama records written before the field (no `gpu` in their configuration).
OLD_OLLAMA_RECORDS = ("eval-20261227-121951-199-9ee0.json", "eval-20261227-161641-598-2228.json")


def _cited_runs(directory: Path) -> Path:
    """A runs folder holding only the dev records the committed winners cite: the guard's view
    before any test-split run was recorded (docs/runs now holds the rules' first test-split run,
    so a "first attempt" there is a second one)."""
    directory.mkdir(parents=True, exist_ok=True)
    for w in winners.load_winners().values():
        for run_id in (*w.winner_runs, *w.other_runs):
            (directory / f"{run_id}.json").write_bytes((RUNS / f"{run_id}.json").read_bytes())
    return directory


def _config(file_name: str, **changes: Any) -> RunConfig:
    data = json.loads((CONFIGS / file_name).read_text(encoding="utf-8"))
    return replace(RunConfig.from_json(data), **changes)


def _samples(split: str = "dev") -> list[Sample]:
    truth = Receipt(total="5.000")
    return [
        Sample(f"cord-v2-{split}-000{i}", split, Path(f"unused-{i}.png"), truth) for i in (1, 2)
    ]


def _counting() -> tuple[list[str], Any]:
    called: list[str] = []

    def extract(sample: Sample) -> Prediction:
        called.append(sample.id)
        return Prediction(sample.id, sample.truth, 0.1, Decimal(0), None)

    return called, extract


def _run(
    config: RunConfig, samples: list[Sample] | None = None, **kwargs: Any
) -> tuple[list[str], Any]:
    called, extract = _counting()
    found = samples or _samples(config.split)
    return called, run_eval(config, found, extract, now=NOW, git=lambda: GIT, **kwargs)


def write_winner(
    tmp_path: Path,
    name: str,
    provider: str,
    model: str,
    reference: str = DECISION,
    *,
    cite: str = "eval-20261201-000000-000-aaaa",
) -> tuple[Path, Path]:
    """(winners file, runs dir) in `tmp_path`, naming `name` as the winner of `provider` `model`
    and citing one dev record of it, written into the runs dir. Also used by test_harness."""
    runs = tmp_path / "cited-runs"
    runs.mkdir(parents=True, exist_ok=True)
    dev = {"name": name, "provider": provider, "model_requested": model, "split": "dev"}
    record = {"record_format": "eval-run-v1", "run_id": cite, "configuration": dev}
    (runs / f"{cite}.json").write_text(json.dumps(record), encoding="utf-8")
    entry = {
        "provider": provider,
        "model_requested": model,
        "winner": name,
        "reference": reference,
        "decided_on": "2026-12-01",
        "winner_runs": [cite],
        "other_runs": [],
    }
    path = tmp_path / "winners.json"
    path.write_text(
        json.dumps({"format": winners.WINNERS_FORMAT, "winners": [entry]}), encoding="utf-8"
    )
    return path, runs


# --- the GPU text --------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["G", "synthetic GPU 24GB", "x" * harness.GPU_MAX_CHARS])
def test_check_gpu_takes_bounded_printable_ascii(value: str) -> None:
    assert check_gpu(value) == value


@pytest.mark.parametrize(
    "value",
    [
        "",
        " ",
        " leading space",
        "trailing space ",
        "two\nlines",
        "a\ttab",
        "carriage\rreturn",
        "non-ascii \u2122",
        "x" * (harness.GPU_MAX_CHARS + 1),
        "pipe | in a table",
        "a `backtick`",
        "AIzaSyNOTAKEY",
        "ya29.not-a-token",
        "1//not-a-token",
        "AQ.not-a-token",
        None,
        42,
    ],
)
def test_check_gpu_refuses_anything_else(value: object) -> None:
    """Negative: free text from the operator stays one bounded line of printable ASCII, with no
    Markdown table or code marks and nothing log redaction would take for a credential."""
    with pytest.raises(ValueError, match="printable ASCII"):
        check_gpu(value)


# --- run_eval: the GPU of an Ollama run -----------------------------------------------------


def test_an_ollama_run_without_a_gpu_is_refused_before_any_call() -> None:
    """Negative (follow-up 660): a new Ollama record would not name its hardware."""
    called, extract = _counting()
    config = _config("eval0-dev-ollama-image.json", overlay_sha256="a" * 64)
    with pytest.raises(ValueError, match=f"--gpu TEXT or set {ENV_GPU}"):
        run_eval(config, _samples(), extract, now=NOW, git=lambda: GIT)
    assert called == []


def test_an_ollama_run_records_the_gpu_in_its_configuration_and_summary() -> None:
    config = _config("eval0-dev-ollama-image.json", gpu=GPU)
    called, record = _run(config)
    assert len(called) == 2 * 3
    assert record["configuration"]["gpu"] == GPU
    lines = summary_lines(record)
    assert lines[1] == f"gpu: {GPU} (as stated by the operator; Ollama does not report it)"
    # Not part of the results: re-scoring is unchanged.
    assert rescore(record)[1] is True


@pytest.mark.parametrize("file_name", ["eval0-dev-rules.json", "eval0-dev-gemini-image.json"])
def test_a_gpu_on_a_run_of_another_provider_is_refused(file_name: str) -> None:
    """Negative: a rules or Gemini record must not claim a GPU it did not run on."""
    called, extract = _counting()
    config = _config(file_name, gpu=GPU)
    with pytest.raises(ValueError, match="gpu is recorded only"):
        run_eval(config, _samples(), extract, now=NOW, git=lambda: GIT)
    assert called == []


def test_a_rules_or_gemini_run_needs_no_gpu() -> None:
    for file_name in ("eval0-dev-rules.json", "eval0-dev-gemini-image.json"):
        _, record = _run(_config(file_name))
        assert record["configuration"]["gpu"] is None
        assert not [line for line in summary_lines(record) if line.startswith("gpu:")]


def test_a_malformed_gpu_is_refused_even_on_a_fixture() -> None:
    """Negative: the bound holds for every record, fixtures included."""
    config = _config("eval0-dev-ollama-image.json", purpose="test fixture (not a result)")
    assert _run(config)[1]["configuration"]["gpu"] is None  # a fixture needs none
    with pytest.raises(ValueError, match="printable ASCII"):
        _run(replace(config, gpu="two\nlines"))


@pytest.mark.parametrize("file_name", OLD_OLLAMA_RECORDS)
def test_older_ollama_records_stay_valid_and_say_not_recorded(file_name: str) -> None:
    record = load_record(RUNS / file_name)
    assert "gpu" not in record["configuration"]
    # Recorded under receipt-v2 and metric-v1, both retired since: not re-scored, still read.
    assert harness.version_differences(record)
    assert "gpu: not recorded (the record predates follow-up 660)" in summary_lines(record)
    RunConfig.from_json(record["configuration"])  # an older configuration still loads


def test_the_gpu_is_not_in_the_call_cache_key() -> None:
    assert not [f.name for f in fields(adapters.CallKey) if "gpu" in f.name.lower()]


# --- the CLI: --gpu and INTAKE_EVALS_GPU ----------------------------------------------------


class _Stubs:
    """A stub adapters module for `run`: samples (counted) and a scripted Ollama extractor with
    the call cache in `calls`."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
        self.samples_loaded = 0
        self.clock = FakeClock()
        self.ollama = Ollama(self.clock)
        self.calls = tmp_path / "calls"
        self.images = [_sample(tmp_path, f"cord-v2-dev-000{i}", PNG + bytes([i])) for i in (1, 2)]
        self.module = types.ModuleType(name)
        self.module.samples = self._load  # type: ignore[attr-defined]
        self.module.ollama = self._extractor  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, name, self.module)

    def _load(self) -> list[Sample]:
        self.samples_loaded += 1
        return list(self.images)

    def _extractor(self) -> adapters.ModelExtractor:
        provider = OllamaProvider(_ollama_config(), transport=httpx.MockTransport(self.ollama))
        return adapters.ModelExtractor(
            ProviderRouter([provider]),
            _spend(),
            is_public_sample=True,
            provider_name="ollama",
            input_mode=adapters.IMAGE_INPUT_MODE,
            cache=adapters.CallCache(self.calls),
            clock=self.clock,
            sleep=self.clock.sleep,
            report=lambda _line: None,
            min_interval_s=0.0,
            max_request_bytes=None,
            gpu=adapters._operator_gpu(),  # as `model_extractor` reads it
        )

    def args(self, config: Path, out: Path, *extra: str) -> list[str]:
        name = self.module.__name__
        return [
            "run",
            "--config",
            str(config),
            "--samples",
            f"{name}:samples",
            "--extractor",
            f"{name}:ollama",
            "--out-dir",
            str(out),
            *extra,
        ]


def test_cli_records_the_gpu_and_keeps_the_call_cache_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The variable or the flag fills `gpu`; a second run on another GPU reads every call from
    the cache (the key and the prompt hash do not carry the GPU), and says per call which GPU the
    replayed call was made on; the winner rule refuses to compare them (latency is hardware's)."""
    stubs = _Stubs(tmp_path, monkeypatch, "stub_gpu_adapters")
    config = CONFIGS / "eval0-dev-ollama-image.json"
    out = tmp_path / "runs"
    monkeypatch.setenv(ENV_GPU, GPU)
    assert main(stubs.args(config, out)) == 0
    assert len(stubs.ollama.chats) == 2 * 3
    assert main(stubs.args(config, out, "--gpu", OTHER_GPU)) == 0  # the flag wins
    assert len(stubs.ollama.chats) == 2 * 3  # wholly cached: the GPU is not in the key
    records = sorted((load_record(p) for p in out.glob("eval-*.json")), key=lambda r: r["date"])
    assert [r["configuration"]["gpu"] for r in records] == [GPU, OTHER_GPU]
    assert len({r["configuration"]["prompt_sha256"] for r in records}) == 1
    assert [r["call_provenance"]["calls_replayed"] for r in records] == [0, 6]
    assert {r["configuration"]["model_requested"] for r in records} == {QWEN}
    live, replayed = records
    assert {
        c["gpu"] for rep in live["repeats"] for p in rep["predictions"] for c in p["calls"]
    } == {GPU}
    assert replayed["call_provenance"]["replayed_call_gpus"] == [GPU]
    line = next(x for x in summary_lines(replayed) if x.startswith("model calls:"))
    assert f"on GPU: {GPU})" in line
    entries = [json.loads(e.read_text(encoding="utf-8")) for e in stubs.calls.glob("*.json")]
    assert entries and {o["gpu"] for e in entries for o in e["outputs"]} == {GPU}
    err = capsys.readouterr().err
    assert f"gpu: {GPU} (from {ENV_GPU})" in err and f"gpu: {OTHER_GPU} (from --gpu)" in err
    check_same_gpu([live])
    # Negative: a record that replays another GPU's calls, or two records on two GPUs.
    with pytest.raises(ValueError, match=f"made on GPU {GPU}, the record states {OTHER_GPU}"):
        check_same_gpu([replayed])
    with pytest.raises(ValueError, match="ran on 2 GPUs"):
        check_same_gpu([live, {**replayed, "repeats": live["repeats"]}])
    stated = [
        {**r, "configuration": {**r["configuration"], "overlay_sha256": "a" * 64}}
        for r in (live, {**replayed, "repeats": live["repeats"]})
    ]
    with pytest.raises(ValueError, match="ran on 2 GPUs"):
        check_comparable(stated)  # the winner rule's input check


def test_a_legacy_cache_entry_replays_as_an_unknown_gpu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An entry written before entries kept the GPU still reads back (the key is unchanged); the
    replayed calls say "unknown", and the winner rule refuses the record."""
    stubs = _Stubs(tmp_path, monkeypatch, "stub_legacy_gpu_adapters")
    config = CONFIGS / "eval0-dev-ollama-image.json"
    out = tmp_path / "runs"
    monkeypatch.setenv(ENV_GPU, GPU)
    assert main(stubs.args(config, out)) == 0
    for path in stubs.calls.glob("*.json"):
        entry = json.loads(path.read_text(encoding="utf-8"))
        for output in entry["outputs"]:
            del output["gpu"]
        path.write_text(json.dumps(entry), encoding="utf-8")
    for path in out.glob("eval-*.json"):
        path.unlink()
    assert main(stubs.args(config, out)) == 0
    assert len(stubs.ollama.chats) == 2 * 3  # the second run made no call
    (path,) = out.glob("eval-*.json")
    record = load_record(path)
    assert record["call_provenance"]["replayed_call_gpus"] == ["unknown"]
    with pytest.raises(ValueError, match="made on GPU unknown"):
        check_same_gpu([record])
    # Negative: an entry whose GPU text is malformed is unreadable, never replayed.
    path = next(stubs.calls.glob("*.json"))
    entry = json.loads(path.read_text(encoding="utf-8"))
    entry["outputs"][0]["gpu"] = "two\nlines"
    path.write_text(json.dumps(entry), encoding="utf-8")
    assert main(stubs.args(config, out)) == 3  # stopped: CallCacheError, a failure record
    capsys.readouterr()


def test_cli_refuses_an_ollama_run_without_a_gpu_before_the_samples_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative: no flag, no variable (an empty one counts as unset): refused, nothing loaded."""
    stubs = _Stubs(tmp_path, monkeypatch, "stub_no_gpu_adapters")
    config = CONFIGS / "eval0-dev-ollama-image.json"
    monkeypatch.setenv(ENV_GPU, "")
    with pytest.raises(SystemExit, match=ENV_GPU):
        main(stubs.args(config, tmp_path / "runs"))
    monkeypatch.setenv(ENV_GPU, "bad\ttext")
    with pytest.raises(SystemExit, match="printable ASCII"):
        main(stubs.args(config, tmp_path / "runs"))
    assert stubs.samples_loaded == 0 and stubs.ollama.chats == []
    assert not (tmp_path / "runs").exists()


def test_cli_refuses_a_gpu_the_config_contradicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative: a config that names one GPU is not run as another (`fill_config`)."""
    stubs = _Stubs(tmp_path, monkeypatch, "stub_contradicted_gpu_adapters")
    data = json.loads((CONFIGS / "eval0-dev-ollama-image.json").read_text(encoding="utf-8"))
    config = tmp_path / "config.json"
    config.write_text(json.dumps({**data, "gpu": GPU}), encoding="utf-8")
    with pytest.raises(SystemExit, match="config sets gpu"):
        main(stubs.args(config, tmp_path / "runs", "--gpu", OTHER_GPU))
    assert stubs.samples_loaded == 0


def test_cli_refuses_the_gpu_flag_for_another_provider_and_ignores_the_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = types.ModuleType("stub_rules_gpu_adapters")
    loaded: list[int] = []

    def samples() -> list[Sample]:
        loaded.append(1)
        return _samples()

    module.samples = samples  # type: ignore[attr-defined]
    module.extractor = lambda: _counting()[1]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module.__name__, module)
    out = tmp_path / "runs"
    args = ["run", "--config", str(CONFIGS / "eval0-dev-rules.json")]
    args += ["--samples", f"{module.__name__}:samples"]
    args += ["--extractor", f"{module.__name__}:extractor", "--out-dir", str(out)]
    with pytest.raises(SystemExit, match="--gpu is recorded only for an Ollama run"):
        main([*args, "--gpu", GPU])
    assert loaded == []
    monkeypatch.setenv(ENV_GPU, GPU)  # left set in a shell: not recorded on a rules run
    assert main(args) == 0
    (path,) = out.glob("eval-*.json")
    assert load_record(path)["configuration"]["gpu"] is None
    capsys.readouterr()


# --- the test split: configs, winners.json and the guards ----------------------------------


TEST_CONFIGS = {
    "eval0-test-ollama-hybrid.json": "eval0-dev-ollama-hybrid.json",
    "eval0-test-rules.json": "eval0-dev-rules.json",
}
# What a test config may state differently from its dev screening config.
_PER_SPLIT = {"purpose", "split", "sample_seed", "notes", "gpu", "winner_decision", "rerun_reason"}


def _stub_module(monkeypatch: pytest.MonkeyPatch, name: str, split: str) -> list[int]:
    module = types.ModuleType(name)
    loaded: list[int] = []

    def samples() -> list[Sample]:
        loaded.append(1)
        return _samples(split)

    module.samples = samples  # type: ignore[attr-defined]
    module.extractor = lambda: _counting()[1]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, name, module)
    return loaded


def _args(config: Path, module: str, out: Path, *extra: str) -> list[str]:
    return [
        "run",
        "--config",
        str(config),
        "--samples",
        f"{module}:samples",
        "--extractor",
        f"{module}:extractor",
        "--out-dir",
        str(out),
        *extra,
    ]


@pytest.mark.parametrize(("test_file", "dev_file"), sorted(TEST_CONFIGS.items()))
def test_each_test_config_matches_its_dev_screening_config(test_file: str, dev_file: str) -> None:
    """Same name (the gate keys on name and split), model, mode, thinking, prompt and dataset as
    the dev config; every document (no seed), 3 repeats, the committed decision's reference."""
    test, dev = _config(test_file), _config(dev_file)
    assert (test.split, test.purpose) == ("test", harness.PURPOSE_FOR_SPLIT["test"])
    assert (test.sample_seed, test.repeats) == (None, 3)
    assert (test.gpu, test.winner_decision, test.rerun_reason) == (None, REFERENCE, None)
    assert test.label_exclusions is None  # refused on the test split (follow-up 188)
    for f in fields(RunConfig):
        if f.name not in _PER_SPLIT:
            assert getattr(test, f.name) == getattr(dev, f.name), f.name


def test_the_test_configs_are_the_ollama_winner_and_the_rules() -> None:
    assert sorted(p.name for p in CONFIGS.glob("eval0-test-*.json")) == sorted(TEST_CONFIGS)


def test_the_committed_winners_file_names_hybrid_and_the_rules_with_records_in_docs_runs() -> None:
    found = winners.load_winners()
    assert {k: w.winner for k, w in found.items()} == {
        ("ollama", QWEN): "ollama/hybrid",
        ("rules", "rules-baseline-v1"): "rules",
    }
    # The run the decision was made on, then the same winner re-screened under receipt-v3.
    assert found[("ollama", QWEN)].winner_runs == (
        "eval-20261227-161641-598-2228",
        "eval-20261231-135027-894-b5b3",
    )
    assert "eval-20261227-121951-199-9ee0" in found[("ollama", QWEN)].other_runs
    for file_name in TEST_CONFIGS:
        assert winners.winner_problem(asdict(_config(file_name))) is None, file_name


def test_the_committed_test_configs_pass_the_guard(tmp_path: Path) -> None:
    runs = _cited_runs(tmp_path / "runs")
    check_run_config(_config("eval0-test-ollama-hybrid.json", gpu=GPU), runs_dir=runs)
    check_run_config(_config("eval0-test-rules.json"), runs_dir=runs)


def test_the_committed_rules_test_run_makes_another_one_a_second_attempt() -> None:
    """Negative: with the rules' test-split record in docs/runs, its config needs a reason."""
    assert winners.earlier_test_runs("rules", "cord-v2", [RUNS])
    with pytest.raises(ValueError, match="--rerun-reason"):
        check_run_config(_config("eval0-test-rules.json"))
    check_run_config(_config("eval0-test-rules.json", rerun_reason="synthetic (test)"))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        # Image-first was the runner-up: its config is not the winner (and was not committed).
        ({"name": "ollama/image-first", "input_mode": "image-first"}, "is 'ollama/hybrid', not"),
        ({"model_requested": "other-model:1b"}, "no Eval 0 winner is recorded"),
        ({"provider": "gemini", "model_requested": "gemini-x", "gpu": None}, "no Eval 0 winner"),
        ({"winner_decision": None}, "winner_decision must equal"),
        ({"winner_decision": DECISION}, "winner_decision must equal"),
        ({"sample_seed": 20261221}, "sample_seed must be null"),
        # The winner was screened under the settings' timeout, not a longer one (follow-up 979).
        ({"call_timeout_s": 600, "rerun_reason": "synthetic"}, "ran under None"),
        ({"winner_decision": "two\nlines"}, "printable ASCII"),
        ({"winner_decision": "x" * (harness.REFERENCE_MAX_CHARS + 1)}, "printable ASCII"),
        # A fixture purpose does not open the real test split (the review's M1).
        ({"purpose": "test fixture (not a result)", "winner_decision": None}, "winner_decision"),
        ({"purpose": "test fixture (not a result)", "name": "x"}, "is 'ollama/hybrid', not"),
    ],
)
def test_a_test_split_run_that_is_not_the_recorded_winner_is_refused(
    changes: dict[str, Any], message: str
) -> None:
    """Negative (ADR 0014): the test split stays unseen except for a recorded winner's run."""
    called, extract = _counting()
    config = _config("eval0-test-ollama-hybrid.json", **{"gpu": GPU, **changes})
    with pytest.raises(ValueError, match=message):
        run_eval(config, _samples("test"), extract, now=NOW, git=lambda: GIT)
    assert called == []


def test_a_synthetic_test_split_needs_no_winner() -> None:
    """Fixtures on the synthetic dataset are the only exemption (they hold no test documents)."""
    config = _config("eval0-test-rules.json", dataset=harness.SYNTHETIC_DATASET, name="x")
    assert _run(replace(config, winner_decision=None))[1]["configuration"]["name"] == "x"


def test_a_cited_record_missing_or_of_another_model_refuses_the_winner(tmp_path: Path) -> None:
    """Negative: the decision must rest on dev records that are in docs/runs and are that model's
    screening."""
    config = _config("eval0-test-rules.json", winner_decision=DECISION)
    path, runs = write_winner(tmp_path, "rules", "rules", "rules-baseline-v1")
    check_run_config(config, winners_file=path, runs_dir=runs)
    with pytest.raises(ValueError, match="is not in empty/"):
        check_run_config(config, winners_file=path, runs_dir=tmp_path / "empty")
    other = tmp_path / "other"
    path2, runs2 = write_winner(other, "rules", "rules", "rules-baseline-v1")
    cited = next(runs2.glob("*.json"))
    record = json.loads(cited.read_text(encoding="utf-8"))
    record["configuration"]["provider"] = "ollama"
    cited.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ValueError, match="is not a dev screening of rules"):
        check_run_config(config, winners_file=path2, runs_dir=runs2)
    path2.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="not a eval0-winners-v1 file"):
        check_run_config(config, winners_file=path2, runs_dir=runs2)


def test_a_winner_screened_under_its_own_timeout_is_tested_under_it(tmp_path: Path) -> None:
    path, runs = write_winner(tmp_path, "ollama/hybrid", "ollama", QWEN)
    [cited] = runs.glob("eval-*.json")
    record = json.loads(cited.read_text(encoding="utf-8"))
    record["configuration"]["call_timeout_s"] = 300
    cited.write_text(json.dumps(record), encoding="utf-8")
    config = _config("eval0-test-ollama-hybrid.json", gpu=GPU, winner_decision=DECISION)
    same = replace(config, call_timeout_s=300)
    check_run_config(same, winners_file=path, runs_dir=runs)
    with pytest.raises(ValueError, match="call_timeout_s is None"):  # negative
        check_run_config(config, winners_file=path, runs_dir=runs)


def test_a_second_test_split_run_needs_a_recorded_reason(tmp_path: Path) -> None:
    """Negative: a second attempt at the test split is not silent; the reason is recorded."""
    config = _config("eval0-test-rules.json", winner_decision=DECISION)
    path, runs = write_winner(tmp_path, "rules", "rules", "rules-baseline-v1")
    out = tmp_path / "out"
    with pytest.raises(ValueError, match="no test-split record yet"):
        _run(replace(config, rerun_reason="why"), winners_file=path, runs_dir=runs, out_dir=out)
    _, first = _run(config, winners_file=path, runs_dir=runs, out_dir=out)
    harness.write_record(first, out)
    with pytest.raises(ValueError, match=f"already has a test-split record \\({first['run_id']}"):
        _run(config, winners_file=path, runs_dir=runs, out_dir=out)
    # A failure record is not an attempt that measured anything.
    _, again = _run(
        replace(config, rerun_reason="synthetic reason"),
        winners_file=path,
        runs_dir=runs,
        out_dir=out,
    )
    assert again["configuration"]["rerun_reason"] == "synthetic reason"


def test_cli_runs_the_test_split_only_for_the_winner_and_keeps_the_rerun_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "runs"
    monkeypatch.setattr(harness, "RUNS_DIR", _cited_runs(tmp_path / "docs-runs"))
    loaded = _stub_module(monkeypatch, "stub_test_split_winner", "test")
    config = CONFIGS / "eval0-test-rules.json"
    assert main(_args(config, "stub_test_split_winner", out)) == 0
    with pytest.raises(SystemExit, match="--rerun-reason"):
        main(_args(config, "stub_test_split_winner", out))
    assert loaded == [1]  # the refusal came before the samples loaded
    assert main(_args(config, "stub_test_split_winner", out, "--rerun-reason", "synthetic")) == 0
    reasons = sorted(
        str(load_record(p)["configuration"]["rerun_reason"]) for p in out.glob("eval-*.json")
    )
    assert reasons == ["None", "synthetic"]
    capsys.readouterr()


def test_cli_refuses_a_test_split_config_that_is_not_a_winner_before_the_samples_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative: the runner-up's config, written by hand, does not open the test split."""
    data = json.loads((CONFIGS / "eval0-test-ollama-hybrid.json").read_text(encoding="utf-8"))
    config = tmp_path / "image.json"
    image = {**data, "name": "ollama/image-first", "input_mode": "image-first"}
    config.write_text(json.dumps(image), encoding="utf-8")
    loaded = _stub_module(monkeypatch, "stub_test_split_runner_up", "test")
    monkeypatch.setenv(ENV_GPU, GPU)  # the GPU alone does not open the test split
    with pytest.raises(SystemExit, match="the recorded winner for ollama"):
        main(_args(config, "stub_test_split_runner_up", tmp_path / "runs"))
    assert loaded == [] and not (tmp_path / "runs").exists()


def test_a_winner_decision_or_rerun_reason_on_a_dev_run_is_refused() -> None:
    """Negative: only a published (test) run names the decision it follows."""
    for changes in ({"winner_decision": DECISION}, {"rerun_reason": "why"}):
        with pytest.raises(ValueError, match="test-split runs only"):
            check_run_config(_config("eval0-dev-rules.json", **changes))


def test_test_split_loads_every_test_document_with_no_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`adapters:test_split` (the published runs' `--samples`): every document, no sampling."""
    rows = [
        (
            PNG + bytes([i]),
            json.dumps(
                {"gt_parse": {"total": {"total_price": f"{i}.000"}}, "meta": {"image_id": i}}
            ),
        )
        for i in range(100)
    ]
    root = tmp_path / "raw"
    write_split(rows, "test", split_dir("test", root))
    monkeypatch.setenv(adapters.ENV_CORD_DIR, str(root / REVISION))
    found = adapters.test_split()
    assert len(found) == 100 and {s.split for s in found} == {"test"}
    assert found.run_fields["sample_seed"] is None
    assert "test split: 100 documents, 100 after exclusions" in found.run_fields["notes"]
