"""Follow-up 979: a run config's own per-call timeout (`call_timeout_s`): bounded, recorded, applied
to the extractor's calls, in the call cache key when set and nowhere when not. Scripted Ollama
transport, stub samples: no network, no stack, no model call."""

from __future__ import annotations

import json
import math
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_gpu_and_test_split import GPU, _Stubs
from test_model_adapters import FakeClock, Ollama, _ollama_config, _sample, _spend

from intake_api.providers import MAX_CALL_TIMEOUT_S, OllamaProvider, ProviderRouter
from intake_evals import adapters, harness
from intake_evals.__main__ import main
from intake_evals.harness import (
    CALL_TIMEOUT_MAX_S,
    ENV_GPU,
    RunConfig,
    check_run_config,
    check_same_sample,
    load_record,
    run_eval,
    summary_lines,
)
from intake_evals.types import Prediction, Sample

CONFIGS = Path(__file__).resolve().parents[1] / "configs"
DEV_IMAGE = CONFIGS / "eval0-dev-ollama-image.json"
SETTINGS_S = 5.0  # `_ollama_config`'s


def _config(**overrides: Any) -> RunConfig:
    data = json.loads(DEV_IMAGE.read_text(encoding="utf-8"))
    return RunConfig.from_json({**data, "gpu": GPU, **overrides})


def _write(tmp_path: Path, file_name: str, **overrides: Any) -> Path:
    data = json.loads(DEV_IMAGE.read_text(encoding="utf-8"))
    path = tmp_path / file_name
    path.write_text(json.dumps({**data, **overrides}), encoding="utf-8")
    return path


def _key(**overrides: Any) -> adapters.CallKey:
    base = adapters.CallKey(
        sample_id="cord-v2-dev-0001",
        repeat=1,
        provider="ollama",
        model_requested="qwen3.5:9b",
        prompt_sha256="a" * 64,
        image_sha256="b" * 64,
        max_output_tokens=2048,
        thinking=False,
        cost_per_1k_input_usd="0",
        cost_per_1k_output_usd="0",
        schema_version="receipt-v3",
        input_mode="hybrid",
        text_sha256="c" * 64,
        model_digest="d" * 64,
        context_tokens=8192,
        host_class="tailnet",
    )
    return replace(base, **overrides)


def test_no_committed_config_sets_one_and_their_cache_keys_are_unchanged() -> None:
    for path in CONFIGS.glob("*.json"):
        assert "call_timeout_s" not in json.loads(path.read_text(encoding="utf-8")), path.name
    assert _config().call_timeout_s is None
    # The digest this key had before the field existed (computed at bdc0701).
    assert _key().digest() == "e1fa2130d9383770a309bc72e8904246db750008350173b08f0252ee23fa91db"
    assert "call_timeout_s" not in _key().as_json()
    assert _key(call_timeout_s=300.0).digest() != _key().digest()


@pytest.mark.parametrize("value", [1, 140.0, 300, CALL_TIMEOUT_MAX_S])
def test_a_bounded_timeout_is_accepted(value: float) -> None:
    check_run_config(_config(call_timeout_s=value))


@pytest.mark.parametrize("value", [0, -1, 0.5, 600.1, math.inf, math.nan, True, "300", [300]])
def test_an_unbounded_or_mistyped_timeout_is_refused(value: Any) -> None:
    with pytest.raises(ValueError, match="call_timeout_s must be a number of seconds"):
        check_run_config(_config(call_timeout_s=value))


def test_the_rules_baseline_takes_none() -> None:
    rules = json.loads((CONFIGS / "eval0-dev-rules.json").read_text(encoding="utf-8"))
    with pytest.raises(ValueError, match="the rules make no model call"):
        check_run_config(RunConfig.from_json({**rules, "call_timeout_s": 300}))


def test_cli_applies_and_records_the_timeout_and_keeps_its_calls_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The provider's calls run under the configured value; the record states it; a run without
    one makes its own calls rather than replay these, and its record holds null."""
    stubs = _Stubs(tmp_path, monkeypatch, "stub_call_timeout_adapters")
    seen: list[float] = []
    built = stubs._extractor

    def extractor() -> adapters.ModelExtractor:
        made = built()
        (provider,) = made.router.providers
        stubs.ollama.on_chat = lambda: seen.append(provider.config.timeout_s)
        return made

    stubs.module.ollama = extractor  # type: ignore[attr-defined]
    monkeypatch.setenv(ENV_GPU, GPU)
    long, plain = tmp_path / "long", tmp_path / "plain"
    slow = _write(tmp_path, "slow.json", name="ollama-slow/image-first", call_timeout_s=300)
    assert main(stubs.args(slow, long)) == 0
    assert seen == [300.0] * 6
    assert main(stubs.args(DEV_IMAGE, plain)) == 0
    assert seen[6:] == [SETTINGS_S] * 6  # nothing replayed from the other timeout's calls
    assert main(stubs.args(slow, long)) == 0
    assert len(seen) == 12  # its own calls are replayed

    [path, _] = sorted(long.glob("eval-*.json"))
    record = load_record(path)
    assert record["configuration"]["call_timeout_s"] == 300
    assert "per-call timeout 300 s from the run config" in record["configuration"]["notes"]
    over = f"over the extract worker's bound of {MAX_CALL_TIMEOUT_S:g} s"
    assert over in record["configuration"]["notes"]
    assert any("per-call timeout: 300 s" in x and over in x for x in summary_lines(record))
    [path] = plain.glob("eval-*.json")
    default = load_record(path)
    assert default["configuration"]["call_timeout_s"] is None
    assert "from the run config" not in default["configuration"]["notes"]
    assert not [x for x in summary_lines(default) if "per-call timeout" in x]
    prompts = {r["configuration"]["prompt_sha256"] for r in (record, default)}
    assert len(prompts) == 1  # never in the prompt hash

    # Negative: the winner rule and the gate don't compare the two.
    stated = [
        {**r, "configuration": {**r["configuration"], "overlay_sha256": "a" * 64}}
        for r in (record, default)
    ]
    with pytest.raises(ValueError, match=r"different per-call timeouts.*300 s, not set"):
        check_same_sample(stated)
    old = {k: v for k, v in stated[1]["configuration"].items() if k != "call_timeout_s"}
    check_same_sample([{**stated[1], "configuration": old}, stated[1]])  # an older record: null


def test_cli_refuses_a_timeout_the_extractor_cannot_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stubs = _Stubs(tmp_path, monkeypatch, "stub_no_timeout_adapters")

    def plain() -> Any:
        return lambda sample: pytest.fail("called")

    stubs.module.ollama = plain  # type: ignore[attr-defined]
    monkeypatch.setenv(ENV_GPU, GPU)
    out = tmp_path / "out"
    with pytest.raises(SystemExit, match="makes no model call it could apply to"):
        main(stubs.args(_write(tmp_path, "slow.json", call_timeout_s=300), out))
    assert not out.exists()


def _extractor(ollama: Ollama, clock: FakeClock) -> adapters.ModelExtractor:
    provider = OllamaProvider(_ollama_config(), transport=httpx.MockTransport(ollama))
    return adapters.ModelExtractor(
        ProviderRouter([provider]),
        _spend(),
        is_public_sample=True,
        provider_name="ollama",
        clock=clock,
        sleep=clock.sleep,
    )


def test_a_run_whose_record_would_misstate_the_timeout_is_refused_before_any_call(
    tmp_path: Path,
) -> None:
    """`run_eval` called directly: a configured timeout nobody applied, or an applied one the
    config does not state."""

    def never(sample: Sample) -> Prediction:
        raise AssertionError("called")

    samples = [_sample(tmp_path)]
    git = lambda: ("abc1234", False)  # noqa: E731
    with pytest.raises(ValueError, match="config call_timeout_s=300"):
        run_eval(_config(call_timeout_s=300), samples, never, git=git, out_dir=tmp_path)
    clock = FakeClock()
    ollama = Ollama(clock)
    extractor = _extractor(ollama, clock)
    extractor.use_call_timeout(300)
    with pytest.raises(ValueError, match="config call_timeout_s=None"):
        run_eval(_config(), samples, extractor, git=git, out_dir=tmp_path)
    assert (ollama.chats, ollama.tags) == ([], 0)


def test_the_timeout_is_bounded_and_set_before_the_run_starts(tmp_path: Path) -> None:
    clock = FakeClock()
    extractor = _extractor(Ollama(clock), clock)
    with pytest.raises(ValueError, match="from 1 to 600"):
        extractor.use_call_timeout(601)
    assert extractor.call_timeout_s is None
    extractor.prepare([_sample(tmp_path)])
    with pytest.raises(ValueError, match="before the run starts"):
        extractor.use_call_timeout(300)


def test_a_stopped_runs_failure_record_keeps_the_timeout() -> None:
    config = _config(call_timeout_s=300)
    failure = harness.stopped_record(config, harness.StopRun("synthetic"))
    assert failure["configuration"]["call_timeout_s"] == 300
