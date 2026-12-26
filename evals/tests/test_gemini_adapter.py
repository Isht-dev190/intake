"""The Gemini image-mode adapter (`adapters.GeminiImageExtractor`) against a scripted httpx
transport standing in for the Gemini API: no network, no key, no real sleeping (a fake clock
that the injected sleep advances). Every image and label here is synthetic."""

from __future__ import annotations

import json
import random
import sys
import types
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from intake_api.extract import prompt_hash
from intake_api.providers import (
    DataGuardRefusal,
    GeminiProvider,
    ProviderConfig,
    ProviderRouter,
    SpendGuard,
)
from intake_evals import adapters
from intake_evals.__main__ import main
from intake_evals.cord import DEV_SAMPLE_SEED, REVISION, split_dir, write_split
from intake_evals.harness import RunConfig, StopRun, load_record, run_eval
from intake_evals.types import Sample
from intake_schemas.receipt import LineItem, Receipt

CONFIG_FILE = Path(__file__).resolve().parents[1] / "configs" / "eval0-dev-gemini-image.json"
MODEL = "gemini-3.6-flash"
SERVED = "gemini-3.6-flash"
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic"
RECEIPT = Receipt(
    line_items=[LineItem(name="ES TEH", quantity="1", price="5.000")], total="5.000"
).model_dump(mode="json")


class FakeClock:
    """`clock` and `sleep` for the extractor: sleeping moves time on, nothing waits."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class NoJitter(random.Random):
    def uniform(self, a: float, b: float) -> float:
        return 0.0


def _reply(
    text: str, *, prompt_tokens: int = 1200, out_tokens: int = 80, thoughts: int | None = None
) -> httpx.Response:
    usage: dict[str, Any] = {"promptTokenCount": prompt_tokens, "candidatesTokenCount": out_tokens}
    if thoughts is not None:
        usage["thoughtsTokenCount"] = thoughts
    return httpx.Response(
        200,
        json={
            "candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}],
            "usageMetadata": usage,
            "modelVersion": SERVED,
        },
    )


def _limited(retry_after: str | None = None) -> httpx.Response:
    headers = {"retry-after": retry_after} if retry_after is not None else {}
    return httpx.Response(429, headers=headers, json={"error": {"status": "RESOURCE_EXHAUSTED"}})


Script = list[httpx.Response] | Callable[[httpx.Request], httpx.Response]


class Gemini:
    """A scripted Gemini endpoint: each request gets the next response; requests are kept."""

    def __init__(self, script: Script, clock: FakeClock, call_s: float = 0.5) -> None:
        self.script = script
        self.clock = clock
        self.call_s = call_s
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.clock.now += self.call_s  # the call's own time, which latency must count
        if callable(self.script):
            return self.script(request)
        return self.script.pop(0)

    def body(self, i: int) -> dict[str, Any]:
        data: dict[str, Any] = json.loads(self.requests[i].content)
        return data


def _config(**kwargs: Any) -> ProviderConfig:
    values: dict[str, Any] = {
        "name": "gemini",
        "kind": "gemini",
        "model": MODEL,
        "base_url": "https://gemini.invalid",
        "allows_human_review": True,
        "timeout_s": 5.0,
        "max_output_tokens": 2048,
    }
    return ProviderConfig(**(values | kwargs))


def _spend() -> SpendGuard:
    async def nothing() -> Decimal:
        return Decimal(0)

    return SpendGuard(per_run_cap_usd=Decimal(0), per_day_cap_usd=Decimal(0), spent_today=nothing)


def _extractor(
    gemini: Gemini,
    clock: FakeClock,
    *,
    public: bool = True,
    config: ProviderConfig | None = None,
    **kwargs: Any,
) -> adapters.GeminiImageExtractor:
    provider = GeminiProvider(
        config or _config(), SecretStr("test-key"), transport=httpx.MockTransport(gemini)
    )
    return adapters.GeminiImageExtractor(
        ProviderRouter([provider]),
        _spend(),
        is_public_sample=public,
        clock=clock,
        sleep=clock.sleep,
        rng=NoJitter(),
        report=lambda _line: None,
        **kwargs,
    )


def _sample(tmp_path: Path, sid: str = "cord-v2-dev-0001", data: bytes = PNG) -> Sample:
    image = tmp_path / "images" / f"{sid}.png"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(data)
    return Sample(sid, "dev", image, Receipt.model_validate(RECEIPT))


def test_happy_path_sends_the_image_and_returns_a_scored_prediction(tmp_path: Path) -> None:
    clock = FakeClock()
    gemini = Gemini([_reply(json.dumps(RECEIPT), thoughts=40)], clock)
    prediction = _extractor(gemini, clock)(_sample(tmp_path))

    assert prediction.receipt == Receipt.model_validate(RECEIPT)
    assert prediction.error is None
    assert (prediction.input_tokens, prediction.output_tokens) == (1200, 120)  # thoughts count
    assert prediction.model_served == SERVED
    assert (prediction.repair_calls, prediction.cost_usd) == (0, Decimal(0))
    assert prediction.latency_s == pytest.approx(0.5)
    assert prediction.pipeline_version is None  # no extraction stage ran

    (request,) = gemini.requests
    assert request.url.path == f"/v1beta/models/{MODEL}:generateContent"
    assert request.headers["x-goog-api-key"] == "test-key"
    assert "key" not in request.url.params
    parts = gemini.body(0)["contents"][0]["parts"]
    assert parts[0]["inlineData"]["mimeType"] == "image/png"
    assert "attached page images" in parts[1]["text"]  # the production image-mode prompt
    assert "thinkingConfig" not in gemini.body(0)["generationConfig"]


def test_invalid_output_gets_one_repair_call(tmp_path: Path) -> None:
    clock = FakeClock()
    gemini = Gemini(
        [_reply("not json", out_tokens=3), _reply(json.dumps(RECEIPT), out_tokens=90)], clock
    )
    prediction = _extractor(gemini, clock, min_interval_s=7.0)(_sample(tmp_path))

    assert prediction.receipt == Receipt.model_validate(RECEIPT)
    assert prediction.repair_calls == 1
    assert (prediction.input_tokens, prediction.output_tokens) == (2400, 93)  # both calls
    assert prediction.latency_s == pytest.approx(1.0)  # both calls, not the 6.5 s pacing wait
    assert clock.sleeps == [pytest.approx(6.5)]
    repair = gemini.body(1)["contents"][0]["parts"]
    assert "untrusted_previous_output" in repair[1]["text"]
    assert repair[0]["inlineData"] == gemini.body(0)["contents"][0]["parts"][0]["inlineData"]


def test_two_invalid_outputs_are_a_failed_prediction(tmp_path: Path) -> None:
    clock = FakeClock()
    gemini = Gemini([_reply("{}"), _reply("[1]")], clock)
    prediction = _extractor(gemini, clock)(_sample(tmp_path))
    assert (prediction.receipt, prediction.error) == (None, "SchemaValidation")
    assert (prediction.repair_calls, prediction.model_served) == (1, SERVED)
    assert prediction.input_tokens == 2400  # the calls still count


def test_429_then_success_honours_retry_after_and_the_interval(tmp_path: Path) -> None:
    clock = FakeClock()
    gemini = Gemini(
        [_limited("12"), _reply(json.dumps(RECEIPT)), _limited(), _reply(json.dumps(RECEIPT))],
        clock,
    )
    extractor = _extractor(gemini, clock, min_interval_s=7.0)
    first = extractor(_sample(tmp_path, "cord-v2-dev-0001"))
    # Retry-After 12 s honoured; the interval (7 s) has passed by then, so no extra wait.
    assert clock.sleeps == [12.0]
    assert first.error is None and first.receipt is not None
    assert first.latency_s == pytest.approx(1.0)  # the two attempts, not the 12 s wait
    assert (first.input_tokens, first.model_served) == (1200, SERVED)  # the 429 reported none

    second = extractor(_sample(tmp_path, "cord-v2-dev-0002"))
    # The interval from the last call start (0.5 s ago), then the backoff without Retry-After.
    assert clock.sleeps[1:] == [pytest.approx(6.5), adapters.BACKOFF_BASE_S]
    assert second.error is None
    assert len(gemini.requests) == 4


def test_persistent_429_is_a_failed_prediction_after_bounded_retries(tmp_path: Path) -> None:
    clock = FakeClock()
    gemini = Gemini(lambda _r: _limited(), clock)
    prediction = _extractor(gemini, clock, min_interval_s=0.0)(_sample(tmp_path))
    assert prediction.receipt is None
    assert prediction.error == "ProviderUnavailableError HTTP 429"
    assert len(gemini.requests) == 1 + adapters.MAX_TRANSIENT_RETRIES
    assert clock.sleeps == [10.0, 20.0, 40.0]  # doubling backoff, no jitter in this test
    assert prediction.latency_s == pytest.approx(2.0)
    assert (prediction.input_tokens, prediction.model_served) == (None, None)


def test_a_retry_after_past_the_bound_fails_the_sample_without_waiting(tmp_path: Path) -> None:
    clock = FakeClock()
    gemini = Gemini(lambda _r: _limited("3600"), clock)
    prediction = _extractor(gemini, clock)(_sample(tmp_path))
    assert prediction.error == "ProviderUnavailableError HTTP 429"
    assert (len(gemini.requests), clock.sleeps) == (1, [])


def test_a_refusal_is_not_retried(tmp_path: Path) -> None:
    clock = FakeClock()
    gemini = Gemini(lambda _r: httpx.Response(400, json={"error": {"status": "BAD"}}), clock)
    prediction = _extractor(gemini, clock)(_sample(tmp_path))
    assert prediction.error == "ProviderRefusedError HTTP 400"
    assert len(gemini.requests) == 1


def test_samples_still_rate_limited_in_a_row_stop_the_run(tmp_path: Path) -> None:
    clock = FakeClock()
    gemini = Gemini(lambda _r: _limited(), clock)
    extractor = _extractor(gemini, clock, quota_stop_after=2)
    samples = [_sample(tmp_path, f"cord-v2-dev-000{i}", PNG + bytes([i])) for i in (1, 2, 3)]
    config = RunConfig(
        "gemini/image-first",
        "test fixture (not a result)",
        "gemini",
        "image-first",
        False,
        "dev",
        repeats=1,
    )
    with pytest.raises(adapters.QuotaExhausted) as raised:
        run_eval(config, samples, extractor, git=lambda: ("abc1234", False))
    assert isinstance(raised.value, StopRun)
    assert len(gemini.requests) == 2 * (1 + adapters.MAX_TRANSIENT_RETRIES)  # the third: no call


def test_an_oversized_image_is_a_failed_prediction_and_never_sent(tmp_path: Path) -> None:
    clock = FakeClock()
    gemini = Gemini([], clock)
    big = _sample(tmp_path, data=PNG + b"x" * 30_000)
    extractor = _extractor(gemini, clock, max_request_bytes=30_000)
    fields = extractor.prepare([big])
    prediction = extractor(big)
    assert (prediction.receipt, prediction.error) == (None, "ImageTooLarge")
    assert (prediction.latency_s, prediction.cost_usd) == (0.0, Decimal(0))
    assert gemini.requests == []
    assert "never sent): cord-v2-dev-0001" in fields["notes"]


def test_the_default_limit_counts_base64(tmp_path: Path) -> None:
    """A 15.1 MB PNG is about 20.1 MB as base64: over Gemini's 20 MB total request."""
    under = adapters.request_bytes(adapters.model_request("image", "", (b"x" * 14_900_000,)))
    over = adapters.request_bytes(adapters.model_request("image", "", (b"x" * 15_100_000,)))
    assert under < adapters.GEMINI_MAX_REQUEST_BYTES < over


def test_a_non_png_image_is_a_failed_prediction(tmp_path: Path) -> None:
    clock = FakeClock()
    gemini = Gemini([], clock)
    prediction = _extractor(gemini, clock)(_sample(tmp_path, data=b"\xff\xd8\xff" + b"jpeg"))
    assert prediction.error == "UnsupportedImageType"
    assert gemini.requests == []


def test_the_data_guard_refuses_a_non_public_input(tmp_path: Path) -> None:
    """ADR 0004: Gemini's free tier allows human review, so only public samples reach it."""
    clock = FakeClock()
    gemini = Gemini([_reply(json.dumps(RECEIPT))], clock)
    extractor = _extractor(gemini, clock, public=False)
    sample = _sample(tmp_path)
    with pytest.raises(DataGuardRefusal):
        extractor.prepare([sample])
    with pytest.raises(DataGuardRefusal):
        extractor(sample)
    assert gemini.requests == []


def test_image_bytes_off_the_public_list_are_refused_before_any_request(tmp_path: Path) -> None:
    """Follow-up 156: with a per-image list, the flag alone doesn't make a sample public. A
    listed id whose bytes differ (a replaced file), or an id not on the list, is refused by the
    data guard; the listed bytes go through."""
    import hashlib

    clock = FakeClock()
    gemini = Gemini(lambda _r: _reply(json.dumps(RECEIPT)), clock)
    listed = {"cord-v2-dev-0001": hashlib.sha256(PNG).hexdigest()}
    extractor = _extractor(gemini, clock, public_sha256=listed)
    replaced = _sample(tmp_path / "a", data=PNG + b"someone else's receipt")
    unknown = _sample(tmp_path / "b", sid="cord-v2-dev-0002")
    notes = extractor.prepare([replaced, unknown])["notes"]
    assert "cord-v2-dev-0001, cord-v2-dev-0002" in notes
    for sample in (replaced, unknown):
        with pytest.raises(DataGuardRefusal):
            extractor(sample)
    assert gemini.requests == []
    assert extractor(_sample(tmp_path / "c")).error is None
    assert len(gemini.requests) == 1


def test_the_committed_image_list_covers_the_pinned_dev_and_test_splits() -> None:
    hashes = adapters.load_public_image_hashes()
    assert len(hashes) == 200
    assert {k.rsplit("-", 1)[0] for k in hashes} == {"cord-v2-dev", "cord-v2-test"}
    assert all(len(v) == 64 for v in hashes.values())


def test_an_image_list_for_another_revision_is_refused(tmp_path: Path) -> None:
    bad = tmp_path / "list.json"
    bad.write_text(json.dumps({"dataset": "x", "revision": "y", "images": {"a": "b"}}), "utf-8")
    with pytest.raises(SystemExit, match="not the image list"):
        adapters.load_public_image_hashes(bad)


def test_a_priced_call_over_the_zero_cap_is_never_made(tmp_path: Path) -> None:
    clock = FakeClock()
    gemini = Gemini([_reply(json.dumps(RECEIPT))], clock)
    priced = _config(cost_per_1k_input_usd=Decimal("0.001"))
    prediction = _extractor(gemini, clock, config=priced)(_sample(tmp_path))
    assert prediction.error == "SpendEstimateOverCap"
    assert gemini.requests == []


def test_prepare_reports_what_the_config_must_match(tmp_path: Path) -> None:
    clock = FakeClock()
    fields = _extractor(Gemini([], clock), clock).prepare([_sample(tmp_path)])
    assert fields["model_requested"] == MODEL
    assert fields["prompt_sha256"] == prompt_hash("image")
    assert (fields["provider"], fields["input_mode"], fields["thinking"]) == (
        "gemini",
        "image-first",
        False,
    )
    assert "parser_version" not in fields
    assert "is_public_sample=True" in fields["notes"]


def test_config_file_loads_into_run_config() -> None:
    config = RunConfig.from_json(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    assert (config.provider, config.input_mode, config.thinking, config.split) == (
        "gemini",
        "image-first",
        False,
        "dev",
    )
    assert (config.model_requested, config.repeats, config.sample_seed) == (
        MODEL,
        3,
        DEV_SAMPLE_SEED,
    )
    assert config.dataset_revision == REVISION
    assert (config.prompt_sha256, config.parser_version) == (None, None)


def test_factory_reads_the_extract_provider_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INTAKE_CREDENTIALS_DIR", str(tmp_path / "no-credentials"))
    monkeypatch.delenv("INTAKE_OLLAMA_URL", raising=False)
    monkeypatch.setenv("INTAKE_GEMINI_MODEL", MODEL)
    monkeypatch.delenv("INTAKE_GEMINI_API_KEY", raising=False)
    with pytest.raises(SystemExit, match="no Gemini provider"):
        adapters.gemini_image_extractor()
    monkeypatch.setenv("INTAKE_GEMINI_API_KEY", "test-key")
    monkeypatch.setenv(adapters.ENV_MIN_CALL_INTERVAL, "2.5")
    extractor = adapters.gemini_image_extractor()  # builds; makes no call
    assert extractor.is_public_sample is True
    assert extractor.public_sha256 == adapters.load_public_image_hashes()
    assert extractor.min_interval_s == 2.5
    monkeypatch.delenv(adapters.ENV_MIN_CALL_INTERVAL)
    assert adapters.gemini_image_extractor().min_interval_s == adapters.DEFAULT_MIN_CALL_INTERVAL_S
    # Follow-up 157: a priced provider is refused (its spend would escape the per-day cap).
    monkeypatch.setenv("INTAKE_GEMINI_COST_PER_1K_INPUT_USD", "0.0001")
    with pytest.raises(SystemExit, match="priced Gemini provider"):
        adapters.gemini_image_extractor()


def _snapshot(root: Path, n: int = 40) -> Path:
    rows = [
        (
            PNG + bytes([i]),
            json.dumps(
                {"gt_parse": {"total": {"total_price": f"{i}.000"}}, "meta": {"image_id": i}}
            ),
        )
        for i in range(n)
    ]
    write_split(rows, "dev", split_dir("dev", root))
    return root / REVISION


def test_cli_run_with_the_config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The committed config runs end to end: 30 samples x 3 repeats through the CLI, the
    config checks pass, and the record carries tokens and the served model."""
    monkeypatch.setenv(adapters.ENV_CORD_DIR, str(_snapshot(tmp_path / "raw")))
    clock = FakeClock()
    gemini = Gemini(lambda _r: _reply(json.dumps(RECEIPT)), clock)
    module = types.ModuleType("stub_gemini_adapters")
    module.gemini = lambda: _extractor(gemini, clock)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module.__name__, module)
    out = tmp_path / "runs"
    args = ["run", "--config", str(CONFIG_FILE), "--samples", "intake_evals.adapters:dev_sample"]
    assert main([*args, "--extractor", f"{module.__name__}:gemini", "--out-dir", str(out)]) == 0
    (path,) = out.glob("eval-*.json")
    record = load_record(path)
    config = record["configuration"]
    assert config["prompt_sha256"] == prompt_hash("image")
    assert config["parser_version"] is None
    summary = record["results"]["summary"]
    assert (summary["docs"], summary["repeats"], summary["failed_calls"]) == (30, 3, 0)
    assert summary["model_served"] == [SERVED]
    assert summary["input_tokens"]["mean_per_doc"] == 1200
    assert len(gemini.requests) == 90

    # A provider configured with another model than the config names stops before any call.
    other = types.ModuleType("stub_gemini_other")
    other.gemini = lambda: _extractor(  # type: ignore[attr-defined]
        gemini, clock, config=_config(model="gemini-other")
    )
    monkeypatch.setitem(sys.modules, other.__name__, other)
    with pytest.raises(SystemExit, match="model_requested"):
        main([*args, "--extractor", f"{other.__name__}:gemini", "--out-dir", str(out)])
    assert len(gemini.requests) == 90
