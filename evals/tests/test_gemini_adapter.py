"""The Gemini image-mode adapter (`adapters.GeminiImageExtractor`) against a scripted httpx
transport standing in for the Gemini API: no network, no key, no real sleeping (a fake clock
that the injected sleep advances). Every image and label here is synthetic."""

from __future__ import annotations

import json
import random
import sys
import types
from collections.abc import Callable
from datetime import UTC, datetime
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
from intake_evals.harness import RunConfig, StopRun, fill_config, load_record, run_eval
from intake_evals.types import Sample
from intake_schemas.receipt import SCHEMA_VERSION, LineItem, Receipt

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
    text: str,
    *,
    prompt_tokens: int = 1200,
    out_tokens: int = 80,
    thoughts: int | None = None,
    served: str = SERVED,
) -> httpx.Response:
    usage: dict[str, Any] = {"promptTokenCount": prompt_tokens, "candidatesTokenCount": out_tokens}
    if thoughts is not None:
        usage["thoughtsTokenCount"] = thoughts
    return httpx.Response(
        200,
        json={
            "candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}],
            "usageMetadata": usage,
            "modelVersion": served,
        },
    )


def _limited(retry_after: str | None = None) -> httpx.Response:
    headers = {"retry-after": retry_after} if retry_after is not None else {}
    return httpx.Response(429, headers=headers, json={"error": {"status": "RESOURCE_EXHAUSTED"}})


DAILY = "GenerateRequestsPerDayPerProjectPerModel-FreeTier"
PER_MINUTE = "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"
QUOTA_TEXT = "You exceeded your current quota, please check your plan and billing details."


def _quota(quota_id: str | None = DAILY, delay: str | None = "74808s") -> httpx.Response:
    """A 429 shaped like the one Gemini's free tier sent on 2026-12-26 (follow-up 160)."""
    details: list[dict[str, Any]] = []
    if quota_id is not None:
        violation = {
            "quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
            "quotaId": quota_id,
            "quotaDimensions": {"location": "global", "model": MODEL},
            "quotaValue": "20",
        }
        details.append(
            {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [violation]}
        )
    details.append({"@type": "type.googleapis.com/google.rpc.Help", "links": []})
    if delay is not None:
        details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay})
    error = {"code": 429, "message": QUOTA_TEXT, "status": "RESOURCE_EXHAUSTED", "details": details}
    return httpx.Response(429, json={"error": error})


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


@pytest.mark.parametrize(
    ("quota_id", "delay"),
    [(DAILY, "74808s"), (DAILY, None), (None, "74808s"), (PER_MINUTE, "301s")],
    ids=["per-day-id-and-delay", "per-day-id-only", "delay-only", "delay-past-the-bound"],
)
def test_a_daily_quota_429_stops_the_run_at_once(
    tmp_path: Path, quota_id: str | None, delay: str | None
) -> None:
    """Follow-up 160: a spent daily quota is not retried (no backoff sleep) and is not a failed
    prediction: the run stops. The message names the quota id and delay, never the body text."""
    clock = FakeClock()
    gemini = Gemini(lambda _r: _quota(quota_id, delay), clock)
    extractor = _extractor(gemini, clock, min_interval_s=0.0)
    with pytest.raises(adapters.QuotaExhausted) as raised:
        extractor(_sample(tmp_path))
    assert (len(gemini.requests), clock.sleeps) == (1, [])
    message = str(raised.value)
    assert message.startswith("cord-v2-dev-0001 repeat 1: HTTP 429, quota ")
    assert (quota_id or "not named") in message
    if delay == "74808s":
        assert "retry delay 74808 s (about 20.8 h)" in message
    assert QUOTA_TEXT not in message and "billing" not in message
    assert "a re-run starts over" in raised.value.resume  # no cache in this extractor


def test_a_per_minute_429_still_backs_off(tmp_path: Path) -> None:
    """A per-minute quota waits: the body's RetryInfo delay when it sends one within the bound,
    else the doubling backoff; then the call goes through."""
    clock = FakeClock()
    gemini = Gemini(
        [_quota(PER_MINUTE, "30s"), _quota(PER_MINUTE, None), _reply(json.dumps(RECEIPT))], clock
    )
    prediction = _extractor(gemini, clock, min_interval_s=0.0)(_sample(tmp_path))
    assert prediction.error is None and prediction.receipt is not None
    assert clock.sleeps == [30.0, adapters.BACKOFF_BASE_S * 2]
    assert len(gemini.requests) == 3


def _fixture_config(repeats: int = 3) -> RunConfig:
    return RunConfig(
        "gemini/image-first",
        "test fixture (not a result)",
        "gemini",
        "image-first",
        False,
        "dev",
        model_requested=MODEL,
        repeats=repeats,
    )


def _day(day: int) -> Callable[[], datetime]:
    return lambda: datetime(2026, 12, day, 23, 59, tzinfo=UTC)


def test_a_stopped_run_resumes_from_the_cache(tmp_path: Path) -> None:
    """Day 1: five calls answer, the sixth hits the daily quota, the run stops with no run record.
    Day 2: a new run with the same configuration calls only the four missing (sample, repeat)
    pairs; the cached five keep what they were (latency, served model), and the record's notes
    say how many came from the cache, per repeat, and the dates of their calls."""
    samples = [_sample(tmp_path, f"cord-v2-dev-000{i}", PNG + bytes([i])) for i in (1, 2, 3)]
    calls_dir = tmp_path / "calls"
    git = lambda: ("abc1234", False)  # noqa: E731

    clock = FakeClock()
    budget = {"left": 5}

    def day_one(_request: httpx.Request) -> httpx.Response:
        if budget["left"] == 0:
            return _quota()
        budget["left"] -= 1
        return _reply(json.dumps(RECEIPT))

    first = Gemini(day_one, clock, call_s=0.5)
    extractor = _extractor(first, clock, cache=adapters.CallCache(calls_dir, now=_day(26)))
    config = fill_config(_fixture_config(), extractor.prepare(samples))
    assert "nothing cached for these samples" in config.notes
    with pytest.raises(adapters.QuotaExhausted) as raised:
        run_eval(config, samples, extractor, git=git)
    assert len(first.requests) == 6
    assert clock.sleeps == [pytest.approx(6.5)] * 5  # pacing only: the quota 429 waits for nothing
    assert "the 5 predictions made so far" in raised.value.resume
    assert len(list(calls_dir.glob("*.json"))) == 5
    assert (calls_dir / ".gitignore").read_text(encoding="utf-8") == "*\n"
    entry = next(calls_dir.glob("*.json")).read_text(encoding="utf-8")
    data = json.loads(entry)
    assert set(data) == {"format", "key", "outputs"}
    assert data["format"] == "call-cache-v2"
    assert data["key"]["schema_version"] == SCHEMA_VERSION
    (output,) = data["outputs"]
    # The raw model output and finish reason, not a validated receipt (follow-up 176).
    assert (output["kind"], output["text"], output["finish_reason"]) == (
        "first",
        json.dumps(RECEIPT),
        "STOP",
    )
    assert "receipt" not in output and output["called_on"] == "2026-12-26"
    assert "inlineData" not in entry and "image-mode" not in entry  # no image, no prompt

    clock2 = FakeClock()
    second = Gemini(lambda _r: _reply(json.dumps(RECEIPT), served="later-model"), clock2, 2.0)
    extractor2 = _extractor(second, clock2, cache=adapters.CallCache(calls_dir, now=_day(27)))
    config2 = fill_config(_fixture_config(), extractor2.prepare(samples))
    record = run_eval(config2, samples, extractor2, git=git)
    assert len(second.requests) == 4  # 9 pairs, 5 from the cache
    notes = record["configuration"]["notes"]
    assert "5 predictions of this configuration had model outputs cached" in notes
    assert "validated again in this run, under schema" in notes
    assert "(repeat 1: 3, repeat 2: 2)" in notes
    assert "from calls made on UTC dates 2026-12-26;" in notes
    assert "(from 2026-12-27 UTC)" in notes
    served = [[p["model_served"] for p in r["predictions"]] for r in record["repeats"]]
    assert served == [
        [SERVED, SERVED, SERVED],
        [SERVED, SERVED, "later-model"],
        ["later-model", "later-model", "later-model"],
    ]
    latency = [p["latency_s"] for p in record["repeats"][0]["predictions"]]
    assert latency == [pytest.approx(0.5)] * 3  # the original call's, not a cache read's
    assert record["results"]["summary"]["failed_calls"] == 0
    assert len(list(calls_dir.glob("*.json"))) == 9

    # A third run of the same configuration is wholly cached, and says so.
    third = Gemini([], FakeClock())
    extractor3 = _extractor(third, FakeClock(), cache=adapters.CallCache(calls_dir, now=_day(28)))
    notes3 = extractor3.prepare(samples)["notes"]
    assert "(repeat 1: 3, repeat 2: 3, repeat 3: 3)" in notes3
    assert "UTC dates 2026-12-26, 2026-12-27;" in notes3
    run_eval(_fixture_config(), samples, extractor3, git=git)
    assert third.requests == []


def test_a_changed_prompt_model_or_image_misses_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls_dir = tmp_path / "calls"
    clock = FakeClock()
    gemini = Gemini(lambda _r: _reply(json.dumps(RECEIPT)), clock)

    def run(sample: Sample, **kwargs: Any) -> None:
        cache = adapters.CallCache(calls_dir, now=_day(26))
        _extractor(gemini, clock, cache=cache, **kwargs)(sample)

    sample = _sample(tmp_path)
    run(sample)
    run(sample)
    assert len(gemini.requests) == 1  # the same key: a hit
    run(sample, config=_config(model="gemini-other"))
    assert len(gemini.requests) == 2
    run(sample, config=_config(max_output_tokens=4096))
    assert len(gemini.requests) == 3
    run(_sample(tmp_path / "other", data=PNG + b"other bytes"))  # same id, other image
    assert len(gemini.requests) == 4
    monkeypatch.setattr(adapters, "prompt_hash", lambda *_args: "0" * 64)
    run(sample)
    assert len(gemini.requests) == 5
    monkeypatch.undo()
    run(sample)
    assert len(gemini.requests) == 5  # the original key is still there


def test_only_final_outcomes_are_cached(tmp_path: Path) -> None:
    """A refusal is final (the same request is refused again) and is cached; a transient
    failure left after the retries is not, so a later run calls again."""
    calls_dir = tmp_path / "calls"
    clock = FakeClock()

    def predict(status: int) -> tuple[str | None, int]:
        gemini = Gemini(lambda _r: httpx.Response(status, json={"error": {}}), clock)
        cache = adapters.CallCache(calls_dir, now=_day(26))
        extractor = _extractor(gemini, clock, cache=cache, max_retries=0)
        return extractor(_sample(tmp_path, f"cord-v2-dev-{status}")).error, len(gemini.requests)

    assert predict(503) == ("ProviderUnavailableError HTTP 503", 1)
    assert predict(503) == ("ProviderUnavailableError HTTP 503", 1)  # called again
    assert predict(400) == ("ProviderRefusedError HTTP 400", 1)
    assert predict(400) == ("ProviderRefusedError HTTP 400", 0)  # from the cache


def test_a_corrupt_cache_entry_stops_the_run(tmp_path: Path) -> None:
    calls_dir = tmp_path / "calls"
    clock = FakeClock()
    gemini = Gemini(lambda _r: _reply(json.dumps(RECEIPT)), clock)
    cache = adapters.CallCache(calls_dir, now=_day(26))
    _extractor(gemini, clock, cache=cache)(_sample(tmp_path))
    (path,) = calls_dir.glob("*.json")
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(adapters.CallCacheError) as raised:
        _extractor(gemini, clock, cache=cache)(_sample(tmp_path))
    assert isinstance(raised.value, StopRun)
    assert len(gemini.requests) == 1


def test_a_cache_that_cannot_store_a_finished_call_stops_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of 2026-12-26 (Medium): a failed store is not a model failure. Scoring it as a
    failed prediction would lower the accuracy and drop the call's cost; the run stops."""
    clock = FakeClock()
    gemini = Gemini(lambda _r: _reply(json.dumps(RECEIPT)), clock)
    cache = adapters.CallCache(tmp_path / "calls", now=_day(26))

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise PermissionError("the file is held by another process")

    monkeypatch.setattr(cache, "put", refuse)
    with pytest.raises(adapters.CallCacheError, match="could not store") as raised:
        _extractor(gemini, clock, cache=cache)(_sample(tmp_path))
    assert isinstance(raised.value, StopRun)
    assert len(gemini.requests) == 1


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("latency_s", float("nan")),
        ("latency_s", -1.0),
        ("latency_s", True),
        ("cost_usd", "-0.01"),
        ("cost_usd", "NaN"),
        ("input_tokens", -5),
    ],
)
def test_a_cache_entry_with_impossible_numbers_stops_the_run(
    tmp_path: Path, field: str, value: Any
) -> None:
    calls_dir, sample = tmp_path / "calls", _sample(tmp_path)
    clock = FakeClock()
    gemini = Gemini(lambda _r: _reply(json.dumps(RECEIPT)), clock)
    _extractor(gemini, clock, cache=adapters.CallCache(calls_dir, now=_day(26)))(sample)
    (path,) = calls_dir.glob("*.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["outputs"][0][field] = value
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(adapters.CallCacheError):
        _extractor(gemini, clock, cache=adapters.CallCache(calls_dir, now=_day(27)))(sample)
    assert len(gemini.requests) == 1


def test_the_data_guard_refuses_a_cached_sample_that_is_not_public(tmp_path: Path) -> None:
    """ADR 0004 before the cache: a cached entry for a sample whose bytes are off the public
    list is never read back or returned."""
    import hashlib

    calls_dir, sample = tmp_path / "calls", _sample(tmp_path)
    clock = FakeClock()
    gemini = Gemini(lambda _r: _reply(json.dumps(RECEIPT)), clock)
    listed = {sample.id: hashlib.sha256(PNG).hexdigest()}
    cache = adapters.CallCache(calls_dir, now=_day(26))
    assert _extractor(gemini, clock, cache=cache, public_sha256=listed)(sample).error is None
    unlisted = {sample.id: "0" * 64}
    with pytest.raises(DataGuardRefusal):
        _extractor(gemini, clock, cache=cache, public_sha256=unlisted)(sample)
    assert len(gemini.requests) == 1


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
    assert extractor.cache is not None and extractor.cache.directory == adapters.CALL_CACHE_DIR
    monkeypatch.setenv(adapters.ENV_NO_CALL_CACHE, "1")
    assert adapters.gemini_image_extractor().cache is None
    monkeypatch.delenv(adapters.ENV_NO_CALL_CACHE)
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


def test_cli_prints_one_line_and_exits_3_on_a_quota_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(adapters.ENV_CORD_DIR, str(_snapshot(tmp_path / "raw")))
    clock = FakeClock()
    replies = {"left": 2}

    def gemini_day(_request: httpx.Request) -> httpx.Response:
        if replies["left"] == 0:
            return _quota()
        replies["left"] -= 1
        return _reply(json.dumps(RECEIPT))

    gemini = Gemini(gemini_day, clock)
    cache = adapters.CallCache(tmp_path / "calls", now=_day(26))
    module = types.ModuleType("stub_gemini_quota")
    module.gemini = lambda: _extractor(gemini, clock, cache=cache)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module.__name__, module)
    out = tmp_path / "runs"
    args = ["run", "--config", str(CONFIG_FILE), "--samples", "intake_evals.adapters:dev_sample"]
    assert main([*args, "--extractor", f"{module.__name__}:gemini", "--out-dir", str(out)]) == 3
    captured = capsys.readouterr()
    (line,) = captured.err.splitlines()
    assert line.startswith("run stopped, no run record: cord-v2-dev-")
    assert f"repeat 1: HTTP 429, quota {DAILY}, retry delay 74808 s" in line
    assert "to resume, re-run the same command after the quota resets: the 2 predictions" in line
    assert "Traceback" not in captured.err and QUOTA_TEXT not in captured.err
    assert list(out.glob("eval-*.json")) == []  # no run record
    (failure,) = out.glob("stopped-eval-*.json")  # follow-up 175: a failure record instead
    assert f"failure record {failure} (not a result)" in line
    record = json.loads(failure.read_text(encoding="utf-8"))
    assert (record["record_format"], record["status"], record["purpose"]) == (
        "eval-run-stopped-v1",
        "stopped",
        "failed: QuotaExhausted",
    )
    assert record["stop"]["quota_ids"] == [DAILY]
    assert record["stop"]["retry_delay_s"] == 74808.0
    assert (record["calls_attempted"], record["cache_hits"]) == (3, 0)
    assert record["progress"]["outcome_counts"] == {"extracted": 2}
    assert record["models_served"] == [SERVED]
    assert QUOTA_TEXT not in failure.read_text(encoding="utf-8")
    assert len(gemini.requests) == 3


# --- follow-up 176: the cache holds raw outputs, validated on every read ---------------------


def _cached_run(
    calls_dir: Path, script: Script, sample: Sample, day: int = 26, **kwargs: Any
) -> tuple[Any, Gemini]:
    clock = FakeClock()
    gemini = Gemini(script, clock)
    cache = adapters.CallCache(calls_dir, now=_day(day))
    return _extractor(gemini, clock, cache=cache, **kwargs)(sample), gemini


def _rejects_everything(_completion: Any) -> tuple[None, str]:
    return None, "total: stricter_rule"


def test_a_cached_raw_output_is_validated_again_by_the_current_validator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same cached output, read after a validator change, gives the new validator's result:
    a different receipt with no call, or (rejected) the repair call made live, as on a live run."""
    calls_dir, sample = tmp_path / "calls", _sample(tmp_path)
    first, gemini = _cached_run(calls_dir, [_reply(json.dumps(RECEIPT))], sample)
    assert first.receipt == Receipt.model_validate(RECEIPT) and len(gemini.requests) == 1

    other = Receipt(total="9.000")
    monkeypatch.setattr(adapters, "validate_completion", lambda _c: (other, ""))
    again, gemini = _cached_run(calls_dir, [], sample)
    assert (again.receipt, again.repair_calls, gemini.requests) == (other, 0, [])
    assert again.latency_s == pytest.approx(0.5)  # the original call's

    monkeypatch.setattr(adapters, "validate_completion", _rejects_everything)
    rejected, gemini = _cached_run(calls_dir, [_reply(json.dumps(RECEIPT))], sample, day=27)
    assert (rejected.receipt, rejected.error, rejected.repair_calls) == (
        None,
        "SchemaValidation",
        1,
    )
    assert len(gemini.requests) == 1  # the first call came from the cache; the repair is live
    assert "untrusted_previous_output" in gemini.body(0)["contents"][0]["parts"][1]["text"]

    monkeypatch.undo()
    back, gemini = _cached_run(calls_dir, [], sample, day=28)
    assert (back.receipt, back.repair_calls, gemini.requests) == (
        Receipt.model_validate(RECEIPT),
        0,
        [],
    )  # the stored repair is ignored: the first output is valid again


def test_a_schema_version_change_misses_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls_dir, sample = tmp_path / "calls", _sample(tmp_path)
    script = lambda _r: _reply(json.dumps(RECEIPT))  # noqa: E731
    _cached_run(calls_dir, script, sample)
    _, gemini = _cached_run(calls_dir, script, sample)
    assert gemini.requests == []  # a hit
    monkeypatch.setattr(adapters, "SCHEMA_VERSION", "receipt-v999")
    _, gemini = _cached_run(calls_dir, script, sample)
    assert len(gemini.requests) == 1  # the key names the schema version: a miss
    assert len(list(calls_dir.glob("*.json"))) == 2  # both kept, neither overwritten


def test_a_cached_repair_is_reused_and_a_missing_one_is_called(tmp_path: Path) -> None:
    """An invalid first output with its repair cached: no call. A quota stop on the repair keeps
    the first output; the resumed run makes only the repair call."""
    calls_dir = tmp_path / "calls"
    one = _sample(tmp_path, "cord-v2-dev-0001")
    made, _ = _cached_run(calls_dir, [_reply("not json"), _reply(json.dumps(RECEIPT))], one)
    replay, gemini = _cached_run(calls_dir, [], one, day=27)
    assert gemini.requests == []
    assert (replay.receipt, replay.repair_calls) == (made.receipt, 1)
    assert replay.latency_s == pytest.approx(made.latency_s)

    two = _sample(tmp_path, "cord-v2-dev-0002", PNG + b"2")
    with pytest.raises(adapters.QuotaExhausted):
        _cached_run(calls_dir, [_reply("not json"), _quota()], two, min_interval_s=0.0)
    (path,) = calls_dir.glob("cord-v2-dev-0002.*.json")
    kinds = [o["kind"] for o in json.loads(path.read_text(encoding="utf-8"))["outputs"]]
    assert kinds == ["first"]
    resumed, gemini = _cached_run(calls_dir, [_reply(json.dumps(RECEIPT))], two, day=27)
    assert len(gemini.requests) == 1  # the repair only
    assert "untrusted_previous_output" in gemini.body(0)["contents"][0]["parts"][1]["text"]
    assert (resumed.receipt, resumed.repair_calls) == (Receipt.model_validate(RECEIPT), 1)


def test_a_cached_repair_of_another_repair_request_is_called_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The repair quotes the validator's problem summary: when that changes, the cached repair
    answered another request, so the repair call is made again and replaces it."""
    calls_dir, sample = tmp_path / "calls", _sample(tmp_path)
    _cached_run(calls_dir, [_reply("not json"), _reply(json.dumps(RECEIPT))], sample)
    real = adapters.validate_completion

    def other_summary(completion: Any) -> tuple[Receipt | None, str]:
        receipt, problem = real(completion)
        return receipt, problem and f"{problem} (worded otherwise)"

    monkeypatch.setattr(adapters, "validate_completion", other_summary)
    again, gemini = _cached_run(calls_dir, [_reply(json.dumps(RECEIPT))], sample, day=27)
    assert len(gemini.requests) == 1 and again.repair_calls == 1
    _, gemini = _cached_run(calls_dir, [], sample, day=28)
    assert gemini.requests == []  # the new repair is the cached one now


def test_old_format_cache_entries_are_ignored_and_named_in_the_notes(tmp_path: Path) -> None:
    """call-cache-v1 held validated predictions: never reused, never mixed, counted in notes."""
    calls_dir, sample = tmp_path / "calls", _sample(tmp_path)
    calls_dir.mkdir()
    old = {"format": "call-cache-v1", "key": {}, "called_on": "2026-12-26", "prediction": {}}
    (calls_dir / "cord-v2-dev-0001.r1.0123456789abcdef.json").write_text(
        json.dumps(old), encoding="utf-8"
    )
    clock = FakeClock()
    gemini = Gemini(lambda _r: _reply(json.dumps(RECEIPT)), clock)
    extractor = _extractor(gemini, clock, cache=adapters.CallCache(calls_dir, now=_day(26)))
    notes = extractor.prepare([sample])["notes"]
    assert "nothing cached for these samples" in notes
    assert "1 entries of an earlier cache format (call-cache-v1" in notes
    assert extractor(sample).error is None and len(gemini.requests) == 1
    assert len(list(calls_dir.glob("*.json"))) == 2  # the old file is left as it was


def test_a_corrupt_v2_entry_stops_the_run(tmp_path: Path) -> None:
    calls_dir, sample = tmp_path / "calls", _sample(tmp_path)
    _cached_run(calls_dir, [_reply(json.dumps(RECEIPT))], sample)
    (path,) = calls_dir.glob("*.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["outputs"][0]["error"] = "ProviderRefusedError"  # both an output and an error
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(adapters.CallCacheError, match="unreadable"):
        _cached_run(calls_dir, [], sample)


# --- follow-up 175: a quota stop leaves a failure record --------------------------------------


def test_a_quota_stop_carries_a_failure_record(tmp_path: Path) -> None:
    samples = [_sample(tmp_path, f"cord-v2-dev-000{i}", PNG + bytes([i])) for i in (1, 2, 3)]
    clock = FakeClock()
    replies = [_reply(json.dumps(RECEIPT)), httpx.Response(400, json={"error": {}}), _quota()]
    gemini = Gemini(replies, clock)
    cache = adapters.CallCache(tmp_path / "calls", now=_day(26))
    extractor = _extractor(gemini, clock, cache=cache, min_interval_s=0.0)
    with pytest.raises(adapters.QuotaExhausted) as raised:
        run_eval(_fixture_config(), samples, extractor, git=lambda: ("abc1234", True))
    record = raised.value.stopped_record
    assert record is not None
    assert record["run_id"].startswith("stopped-eval-")
    assert (record["pipeline_sha"], record["working_tree_dirty"]) == ("abc1234", True)
    assert record["stop"] == {
        "reason_class": "QuotaExhausted",
        "during": "repeats",
        "sample_id": "cord-v2-dev-0003",
        "repeat": 1,
        "quota_ids": [DAILY],
        "retry_delay_s": 74808.0,
        "http_status": 429,
    }
    assert (record["calls_attempted"], record["cache_hits"]) == (3, 0)
    progress = record["progress"]
    assert progress["outcome_counts"] == {"ProviderRefusedError HTTP 400": 1, "extracted": 1}
    assert progress["per_repeat"] == [
        {
            "repeat": 1,
            "predictions": [
                {"sample_id": "cord-v2-dev-0001", "outcome": "extracted"},
                {"sample_id": "cord-v2-dev-0002", "outcome": "ProviderRefusedError HTTP 400"},
            ],
        }
    ]
    assert record["models_served"] == [SERVED]
    assert "ES TEH" not in json.dumps(record)  # nothing the model returned

    def keys(value: Any) -> set[str]:
        if isinstance(value, dict):
            return set(value) | {k for v in value.values() for k in keys(v)}
        if isinstance(value, list):
            return {k for v in value for k in keys(v)}
        return set()

    found = keys(record)
    for absent in ("receipt", "latency_s", "input_tokens", "cost_usd", "results", "truth"):
        assert absent not in found
