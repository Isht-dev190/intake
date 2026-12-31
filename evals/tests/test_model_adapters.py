"""The Eval 0 model configurations beyond Gemini image-first (`adapters.ModelExtractor`): Gemini
text-first and hybrid, and Ollama text-first, image-first, hybrid and text-first with thinking.
Scripted httpx transports stand in for both APIs and a stub pipeline for the parse stage: no
network, no key, no stack, no real sleeping. Every image, text and label here is synthetic."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr

from intake_api.extract import prompt_hash
from intake_api.providers import (
    DataGuardRefusal,
    GeminiProvider,
    OllamaProvider,
    ProviderConfig,
    ProviderRouter,
    SpendGuard,
)
from intake_evals import adapters, harness, image_check
from intake_evals.harness import (
    RunConfig,
    StopRun,
    check_comparable,
    fill_config,
    mode_result,
    run_eval,
)
from intake_evals.types import Sample
from intake_evals.winner import choose
from intake_schemas.receipt import SCHEMA_VERSION, LineItem, Receipt

CONFIGS = Path(__file__).resolve().parents[1] / "configs"
GEMINI = "gemini-3.6-flash"
QWEN = "qwen3.5:9b"
QWEN27 = "qwen3.5:27b"
DIGEST = "a" * 64
REPULLED = "b" * 64
TAILNET_URL = "http://100.101.102.103:11434"
SRC = "0123456789ab"  # the child.py digest the stub parses report, and the tree's here
PARSER = f"docling-9.9.9+models.test+child.3+src.{SRC}+tess.test"
EXPORT = "e" * 64
TEXT = "NASI GORENG 25.000\nES TEH 5.000\nTOTAL 30.000"
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic"
RECEIPT = Receipt(
    line_items=[LineItem(name="ES TEH", quantity="1", price="5.000")], total="5.000"
).model_dump(mode="json")
FIXTURE = "test fixture (not a result)"
GIT = ("abc1234", False)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


# --- scripted providers ---------------------------------------------------------------------


class Gemini:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.clock.now += 0.5
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps(RECEIPT)}]}, "finishReason": "STOP"}
                ],
                "usageMetadata": {"promptTokenCount": 1200, "candidatesTokenCount": 80},
                "modelVersion": GEMINI,
            },
        )

    def parts(self, i: int) -> list[dict[str, Any]]:
        body: dict[str, Any] = json.loads(self.requests[i].content)
        parts: list[dict[str, Any]] = body["contents"][0]["parts"]
        return parts


class Ollama:
    """`/api/chat` answers with the receipt; `/api/tags` lists the model at `digest` (None: the
    model is not listed). `chats` keeps each chat body."""

    def __init__(self, clock: FakeClock, digest: str | None = DIGEST) -> None:
        self.clock = clock
        self.digest = digest
        self.chats: list[dict[str, Any]] = []
        self.tags = 0
        self.on_chat: Callable[[], None] = lambda: None
        # Fields that replace the default reply's, for the next chats in order.
        self.replies: list[dict[str, Any]] = []
        self.tag_errors = 0  # the next this many /api/tags reads answer HTTP 500

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            self.tags += 1
            if self.tag_errors:
                self.tag_errors -= 1
                return httpx.Response(500, json={"error": "synthetic"})
            models = [] if self.digest is None else [{"name": QWEN, "model": QWEN}]
            if self.digest is not None:
                models[0]["digest"] = self.digest
            return httpx.Response(200, json={"models": models})
        assert request.url.path == "/api/chat"
        self.chats.append(json.loads(request.content))
        self.clock.now += 0.5
        self.on_chat()
        reply = {
            "model": QWEN,
            "message": {"role": "assistant", "content": json.dumps(RECEIPT)},
            "prompt_eval_count": 900,
            "eval_count": 70,
            "done_reason": "stop",
        }
        return httpx.Response(200, json=reply | (self.replies.pop(0) if self.replies else {}))


def _spend() -> SpendGuard:
    async def nothing() -> Decimal:
        return Decimal(0)

    return SpendGuard(per_run_cap_usd=Decimal(0), per_day_cap_usd=Decimal(0), spent_today=nothing)


def _gemini_config() -> ProviderConfig:
    return ProviderConfig(
        name="gemini",
        kind="gemini",
        model=GEMINI,
        base_url="https://gemini.invalid",
        allows_human_review=True,
        timeout_s=5.0,
        max_output_tokens=2048,
    )


def _ollama_config(base_url: str = TAILNET_URL, **overrides: Any) -> ProviderConfig:
    return ProviderConfig(
        name="ollama",
        kind="ollama",
        model=QWEN,
        base_url=base_url,
        allows_human_review=False,
        timeout_s=5.0,
        max_output_tokens=2048,
        max_concurrency=1,
        context_tokens=overrides.pop("context_tokens", 8192),
        **overrides,
    )


# --- the parse stage, stubbed ---------------------------------------------------------------


class StubPipeline:
    def __init__(self, states: list[tuple[str, str]] | None = None) -> None:
        self.states = states or [("received", "ok"), ("parsed", "ok")]
        self.submits = 0
        self.polls: dict[UUID, int] = {}

    def submit(self, filename: str, data: bytes) -> adapters.Submitted:
        self.submits += 1
        document_id = uuid4()
        self.polls[document_id] = 0
        return adapters.Submitted(document_id, hashlib.sha256(data).hexdigest(), created=True)

    def reparse(self, filename: str, data: bytes) -> adapters.Submitted:
        raise AssertionError(f"unexpected re-parse of {filename}")

    def state(self, document_id: UUID) -> tuple[str, str]:
        step = min(self.polls[document_id], len(self.states) - 1)
        self.polls[document_id] += 1
        return self.states[step]

    def close(self) -> None:
        pass


class RefusePipeline:
    def submit(self, filename: str, data: bytes) -> adapters.Submitted:
        raise AssertionError(f"unexpected parse of {filename}")

    def reparse(self, filename: str, data: bytes) -> adapters.Submitted:
        raise AssertionError(f"unexpected re-parse of {filename}")

    def state(self, document_id: UUID) -> tuple[str, str]:
        raise AssertionError("unexpected poll")

    def close(self) -> None:
        pass


def _parse_cache(
    directory: Path, pipeline: adapters.Pipeline | None = None, text: str = TEXT
) -> adapters.ParseCache:
    def read(document_id: UUID, producer: str | None = None) -> adapters.StoredText:
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return adapters.StoredText(text, sha, PARSER, {"ocr": "tesseract-test"})

    return adapters.ParseCache(
        pipeline or StubPipeline(),
        read,
        directory,
        text_export=EXPORT,
        child_source=SRC,
        sleep=lambda _s: None,
    )


def _sample(tmp_path: Path, sid: str = "cord-v2-dev-0001", data: bytes = PNG) -> Sample:
    image = tmp_path / "images" / f"{sid}.png"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(data)
    return Sample(sid, "dev", image, Receipt.model_validate(RECEIPT))


def _gemini(
    gemini: Gemini, clock: FakeClock, mode: str, tmp_path: Path, **kwargs: Any
) -> adapters.ModelExtractor:
    provider = GeminiProvider(
        _gemini_config(), SecretStr("test-key"), transport=httpx.MockTransport(gemini)
    )
    if mode != adapters.IMAGE_INPUT_MODE:
        kwargs.setdefault("parse_cache", _parse_cache(tmp_path / "parsed"))
    return adapters.ModelExtractor(
        ProviderRouter([provider]),
        _spend(),
        is_public_sample=kwargs.pop("public", True),
        input_mode=mode,
        clock=clock,
        sleep=clock.sleep,
        report=lambda _line: None,
        min_interval_s=0.0,
        **kwargs,
    )


def _ollama(
    ollama: Ollama,
    clock: FakeClock,
    mode: str,
    tmp_path: Path,
    *,
    thinking: bool = False,
    config: ProviderConfig | None = None,
    **kwargs: Any,
) -> adapters.ModelExtractor:
    provider = OllamaProvider(config or _ollama_config(), transport=httpx.MockTransport(ollama))
    if mode != adapters.IMAGE_INPUT_MODE:
        kwargs.setdefault("parse_cache", _parse_cache(tmp_path / "parsed"))
    return adapters.ModelExtractor(
        ProviderRouter([provider]),
        _spend(),
        is_public_sample=True,
        provider_name="ollama",
        input_mode=mode,
        thinking=thinking,
        clock=clock,
        sleep=clock.sleep,
        report=lambda _line: None,
        min_interval_s=0.0,
        max_request_bytes=None,
        **kwargs,
    )


def _day(day: int) -> Callable[[], datetime]:
    return lambda: datetime(2026, 12, day, 12, 0, tzinfo=UTC)


# --- each mode builds the right request -----------------------------------------------------


def test_gemini_text_first_sends_the_parsed_text_and_no_image(tmp_path: Path) -> None:
    clock = FakeClock()
    gemini = Gemini(clock)
    extractor = _gemini(gemini, clock, adapters.TEXT_INPUT_MODE, tmp_path)
    sample = _sample(tmp_path)
    fields = extractor.prepare([sample])
    assert (fields["input_mode"], fields["thinking"]) == ("text-first", False)
    assert fields["prompt_sha256"] == prompt_hash("text")
    assert fields["parser_version"] == PARSER
    assert "model_digest_requested" not in fields  # Gemini publishes no weights digest

    prediction = extractor(sample)
    assert prediction.error is None and prediction.receipt == Receipt.model_validate(RECEIPT)
    (part,) = gemini.parts(0)  # one text part, no inlineData
    assert "inlineData" not in part
    assert f"<document>\n{TEXT}\n</document>" in part["text"]


def test_gemini_hybrid_sends_the_image_and_the_text(tmp_path: Path) -> None:
    clock = FakeClock()
    gemini = Gemini(clock)
    extractor = _gemini(gemini, clock, adapters.HYBRID_INPUT_MODE, tmp_path)
    sample = _sample(tmp_path)
    fields = extractor.prepare([sample])
    assert fields["prompt_sha256"] == prompt_hash("hybrid")
    assert extractor(sample).error is None
    image, text = gemini.parts(0)
    assert image["inlineData"]["mimeType"] == "image/png"
    assert "OCR text" in text["text"] and TEXT in text["text"]


@pytest.mark.parametrize(
    ("mode", "thinking", "has_image", "has_text"),
    [
        (adapters.TEXT_INPUT_MODE, False, False, True),
        (adapters.IMAGE_INPUT_MODE, False, True, False),
        (adapters.HYBRID_INPUT_MODE, False, True, True),
        (adapters.TEXT_INPUT_MODE, True, False, True),
    ],
    ids=["text-first", "image-first", "hybrid", "text-first+thinking"],
)
def test_ollama_modes_build_the_right_request(
    tmp_path: Path, mode: str, thinking: bool, has_image: bool, has_text: bool
) -> None:
    clock = FakeClock()
    ollama = Ollama(clock)
    extractor = _ollama(ollama, clock, mode, tmp_path, thinking=thinking)
    sample = _sample(tmp_path)
    fields = extractor.prepare([sample])
    assert (fields["input_mode"], fields["thinking"]) == (mode, thinking)
    assert ("parser_version" in fields) == has_text
    assert extractor(sample).error is None
    (body,) = ollama.chats
    (message,) = body["messages"]
    assert ("images" in message) == has_image
    assert (TEXT in message["content"]) == has_text
    assert body["think"] is thinking  # sent either way: false is explicit, not a default
    assert (body["model"], body["options"]["temperature"], body["stream"]) == (QWEN, 0, False)
    assert body["format"]["type"] == "object"  # the schema as the structured-output format
    assert f"think sent as {str(thinking).lower()}" in fields["notes"]


# --- Ollama: pinned by digest ---------------------------------------------------------------


def test_the_ollama_digest_is_recorded_and_every_call_is_checked(tmp_path: Path) -> None:
    clock = FakeClock()
    ollama = Ollama(clock)
    extractor = _ollama(ollama, clock, adapters.TEXT_INPUT_MODE, tmp_path)
    sample = _sample(tmp_path)
    fields = extractor.prepare([sample])
    assert (fields["model_requested"], fields["model_source"]) == (QWEN, QWEN)
    assert fields["model_digest_requested"] == DIGEST
    assert f"at digest {DIGEST}" in fields["notes"]
    assert "concurrency 1" in fields["notes"] and "timeout 5 s" in fields["notes"]

    prediction = extractor(sample)
    assert prediction.model_served == f"{QWEN}@{DIGEST}"
    assert (prediction.input_tokens, prediction.output_tokens) == (900, 70)
    assert prediction.cost_usd == Decimal(0)
    assert prediction.latency_s == pytest.approx(0.5)
    assert extractor.stop_details()["models_served"] == [f"{QWEN}@{DIGEST}"]
    assert ollama.tags == 2  # once to pin, once after the chat (the provider's served digest)


def test_a_re_pulled_model_misses_the_cache(tmp_path: Path) -> None:
    calls = tmp_path / "calls"
    clock = FakeClock()
    ollama = Ollama(clock)
    sample = _sample(tmp_path)

    def run() -> None:
        extractor = _ollama(
            ollama, clock, adapters.TEXT_INPUT_MODE, tmp_path, cache=adapters.CallCache(calls)
        )
        extractor.prepare([sample])
        assert extractor(sample).error is None

    run()
    run()
    assert len(ollama.chats) == 1  # the same digest: a hit
    (entry,) = calls.glob("*.json")
    key = json.loads(entry.read_text(encoding="utf-8"))["key"]
    assert (key["model_digest"], key["input_mode"]) == (DIGEST, "text-first")
    assert key["text_sha256"] == hashlib.sha256(TEXT.encode()).hexdigest()
    ollama.digest = REPULLED  # `ollama pull` moved the tag to new weights
    run()
    assert len(ollama.chats) == 2
    assert len(list(calls.glob("*.json"))) == 2


@pytest.mark.parametrize("served", [REPULLED, None], ids=["re-pulled", "not-listed"])
def test_a_digest_change_during_the_run_stops_it_and_keeps_nothing(
    tmp_path: Path, served: str | None
) -> None:
    calls = tmp_path / "calls"
    clock = FakeClock()
    ollama = Ollama(clock)
    extractor = _ollama(
        ollama, clock, adapters.IMAGE_INPUT_MODE, tmp_path, cache=adapters.CallCache(calls)
    )
    sample = _sample(tmp_path)
    extractor.prepare([sample])

    def repull() -> None:
        ollama.digest = served

    ollama.on_chat = repull
    with pytest.raises(adapters.ModelDigestChanged) as raised:
        extractor(sample)
    assert isinstance(raised.value, StopRun)
    assert ("differs" if served else "could not be read") in str(raised.value)
    assert list(calls.glob("*.json")) == []  # the call is not kept


def test_a_model_not_pulled_stops_before_any_call(tmp_path: Path) -> None:
    clock = FakeClock()
    ollama = Ollama(clock, digest=None)
    extractor = _ollama(ollama, clock, adapters.IMAGE_INPUT_MODE, tmp_path)
    with pytest.raises(SystemExit, match="can't be pinned"):
        extractor.prepare([_sample(tmp_path)])
    with pytest.raises(SystemExit, match="can't be pinned"):
        extractor(_sample(tmp_path))
    assert ollama.chats == []


def test_a_cached_answer_naming_another_digest_stops_the_run(tmp_path: Path) -> None:
    calls = tmp_path / "calls"
    clock = FakeClock()
    ollama = Ollama(clock)
    sample = _sample(tmp_path)
    cache = adapters.CallCache(calls)
    _ollama(ollama, clock, adapters.IMAGE_INPUT_MODE, tmp_path, cache=cache)(sample)
    (path,) = calls.glob("*.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["outputs"][0]["model_digest"] = REPULLED
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(adapters.CallCacheError, match="another model digest"):
        _ollama(ollama, clock, adapters.IMAGE_INPUT_MODE, tmp_path, cache=cache)(sample)
    assert len(ollama.chats) == 1


# --- Ollama's URL ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://100.64.0.1:11434",
        "http://100.127.255.254:11434",
        "https://100.101.102.103",
        "http://127.0.0.1:11434",
        "http://[::1]:11434",
        "http://localhost:11434/",
    ],
)
def test_tailscale_and_loopback_urls_are_accepted(url: str) -> None:
    adapters.check_ollama_url(url)


@pytest.mark.parametrize(
    ("url", "problem"),
    [
        (None, "is not set"),
        ("http://192.168.1.20:11434", "Tailscale (100.64.0.0/10) or loopback"),
        ("http://10.0.0.5:11434", "Tailscale (100.64.0.0/10) or loopback"),
        ("http://100.128.0.1:11434", "Tailscale (100.64.0.0/10) or loopback"),  # past the /10
        ("http://100.63.255.255:11434", "Tailscale (100.64.0.0/10) or loopback"),
        ("http://203.0.113.9:11434", "Tailscale (100.64.0.0/10) or loopback"),
        ("http://gpu.tailnet-example.ts.net:11434", "not a host name"),
        ("http://user:secret@127.0.0.1:11434", "credentials"),
        ("ftp://127.0.0.1:11434", "http or https"),
        ("http://127.0.0.1:11434/api", "no path"),
        ("http://127.0.0.1:99999", "not a valid URL"),
    ],
)
def test_other_ollama_urls_are_refused_naming_the_setting_not_the_value(
    url: str | None, problem: str
) -> None:
    with pytest.raises(adapters.OllamaUrlRefused) as raised:
        adapters.check_ollama_url(url)
    message = str(raised.value)
    assert message.startswith("INTAKE_OLLAMA_URL ") and problem in message
    if url is not None:
        assert url not in message and "secret" not in message


def test_the_extractor_refuses_a_non_tailscale_provider_before_any_request(
    tmp_path: Path,
) -> None:
    clock = FakeClock()
    ollama = Ollama(clock)
    provider = OllamaProvider(
        _ollama_config("http://192.168.1.20:11434"), transport=httpx.MockTransport(ollama)
    )
    extractor = adapters.ModelExtractor(
        ProviderRouter([provider]),
        _spend(),
        is_public_sample=True,
        provider_name="ollama",
        clock=clock,
        sleep=clock.sleep,
    )
    with pytest.raises(adapters.OllamaUrlRefused):
        extractor.prepare([_sample(tmp_path)])
    assert (ollama.tags, ollama.chats) == (0, [])


def _factory_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("INTAKE_CREDENTIALS_DIR", str(tmp_path / "no-credentials"))
    for name in ("INTAKE_OLLAMA_URL", "INTAKE_GEMINI_API_KEY", adapters.ENV_MIN_CALL_INTERVAL):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(adapters.ENV_NO_CALL_CACHE, raising=False)
    monkeypatch.setenv("INTAKE_OLLAMA_MODEL", QWEN)
    monkeypatch.setenv("INTAKE_GEMINI_MODEL", GEMINI)


def test_the_ollama_factories_read_the_extract_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _factory_env(monkeypatch, tmp_path)
    with pytest.raises(SystemExit, match="INTAKE_OLLAMA_URL is not set"):
        adapters.ollama_text_extractor()
    monkeypatch.setenv("INTAKE_OLLAMA_URL", "http://192.168.7.7:11434")
    with pytest.raises(SystemExit) as raised:
        adapters.ollama_image_extractor()
    assert "INTAKE_OLLAMA_URL" in str(raised.value) and "192.168" not in str(raised.value)

    monkeypatch.setenv("INTAKE_OLLAMA_URL", "http://100.64.0.7:11434")
    monkeypatch.setenv("INTAKE_OLLAMA_TIMEOUT_S", "90")
    monkeypatch.setenv("INTAKE_GEMINI_API_KEY", "test-key")  # configured, but not routed to
    built = {
        "text": adapters.ollama_text_extractor(),
        "image": adapters.ollama_image_extractor(),
        "hybrid": adapters.ollama_hybrid_extractor(),
        "thinking": adapters.ollama_text_thinking_extractor(),
    }  # build only: no request is made
    for name, extractor in built.items():
        (provider,) = extractor.router.providers
        assert isinstance(provider, OllamaProvider)
        assert (provider.config.model, provider.config.timeout_s) == (QWEN, 90.0)
        assert extractor.provider_name == "ollama" and extractor.thinking is (name == "thinking")
        assert (extractor.min_interval_s, extractor.max_request_bytes) == (0.0, None)
        assert (extractor.parse_cache is None) is (name == "image")
        assert extractor.cache is not None and extractor.public_sha256 is not None
    assert [e.input_mode for e in built.values()] == [
        "text-first",
        "image-first",
        "hybrid",
        "text-first",
    ]
    monkeypatch.setenv("INTAKE_OLLAMA_MODEL", "qwen3.5")  # untagged means :latest
    with pytest.raises(SystemExit, match="explicit tag"):  # refused settings: a clean exit
        adapters.ollama_text_extractor()


def test_the_gemini_text_and_hybrid_factories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _factory_env(monkeypatch, tmp_path)
    monkeypatch.setenv("INTAKE_GEMINI_API_KEY", "test-key")
    text, hybrid = adapters.gemini_text_extractor(), adapters.gemini_hybrid_extractor()
    for extractor, mode in ((text, "text-first"), (hybrid, "hybrid")):
        (provider,) = extractor.router.providers
        assert isinstance(provider, GeminiProvider)
        assert (extractor.input_mode, extractor.thinking) == (mode, False)
        assert extractor.parse_cache is not None
        assert extractor.min_interval_s == adapters.DEFAULT_MIN_CALL_INTERVAL_S
        assert extractor.max_request_bytes == adapters.GEMINI_MAX_REQUEST_BYTES
    monkeypatch.setenv("INTAKE_GEMINI_COST_PER_1K_OUTPUT_USD", "0.001")
    with pytest.raises(SystemExit, match="priced Gemini provider"):
        adapters.gemini_text_extractor()


# --- the data guard runs first, the parse after it ------------------------------------------


def test_the_data_guard_runs_before_the_parse_and_the_call(tmp_path: Path) -> None:
    """ADR 0004: a sample whose bytes are off the public list is refused for Gemini before its
    image is parsed (imported as a public sample) or anything is sent; with the flag off,
    `prepare` refuses before any parse."""
    clock = FakeClock()
    gemini = Gemini(clock)
    sample = _sample(tmp_path)
    unlisted = {sample.id: "0" * 64}
    for mode in (adapters.TEXT_INPUT_MODE, adapters.HYBRID_INPUT_MODE):
        cache = _parse_cache(tmp_path / "parsed", RefusePipeline())
        extractor = _gemini(
            gemini, clock, mode, tmp_path, parse_cache=cache, public_sha256=unlisted
        )
        notes = extractor.prepare([sample])["notes"]
        assert "refused by the data guard, never sent): cord-v2-dev-0001" in notes
        with pytest.raises(DataGuardRefusal):
            extractor(sample)
        off = _gemini(gemini, clock, mode, tmp_path, parse_cache=cache, public=False)
        with pytest.raises(DataGuardRefusal):
            off.prepare([sample])
    assert gemini.requests == []


def test_ollama_never_parses_an_unlisted_image(tmp_path: Path) -> None:
    clock = FakeClock()
    ollama = Ollama(clock)
    sample = _sample(tmp_path)
    extractor = _ollama(
        ollama,
        clock,
        adapters.TEXT_INPUT_MODE,
        tmp_path,
        parse_cache=_parse_cache(tmp_path / "parsed", RefusePipeline()),
        public_sha256={sample.id: "0" * 64},
    )
    notes = extractor.prepare([sample])["notes"]
    assert "never parsed or sent (failed predictions NotPublicSample" in notes
    prediction = extractor(sample)
    assert (prediction.receipt, prediction.error) == (None, "NotPublicSample")
    assert ollama.chats == []


def test_a_document_dead_at_parse_is_a_failed_prediction_without_a_call(tmp_path: Path) -> None:
    clock = FakeClock()
    ollama = Ollama(clock)
    cache = _parse_cache(tmp_path / "parsed", StubPipeline([("received", "dead")]))
    extractor = _ollama(ollama, clock, adapters.HYBRID_INPUT_MODE, tmp_path, parse_cache=cache)
    sample = _sample(tmp_path)
    fields = extractor.prepare([sample])
    assert "dead at parse (failed predictions DocumentDeadError" in fields["notes"]
    assert fields["parser_version"] is None
    prediction = extractor(sample)
    assert (prediction.receipt, prediction.error) == (None, "DocumentDeadError")
    assert (prediction.latency_s, prediction.cost_usd) == (0.0, Decimal(0))
    assert ollama.chats == []


# --- the call cache across modes ------------------------------------------------------------


def test_modes_and_parsed_texts_do_not_share_cache_entries(tmp_path: Path) -> None:
    calls = tmp_path / "calls"
    clock = FakeClock()
    gemini = Gemini(clock)
    sample = _sample(tmp_path)

    def run(mode: str, parsed: Path = tmp_path / "parsed", text: str = TEXT) -> None:
        extractor = _gemini(
            gemini,
            clock,
            mode,
            tmp_path,
            cache=adapters.CallCache(calls, now=_day(27)),
            parse_cache=_parse_cache(parsed, text=text),
        )
        assert extractor(sample).error is None

    for mode in adapters.MODEL_INPUT_MODES:
        run(mode)
        run(mode)
    assert len(gemini.requests) == 3  # one per mode; each second run is a hit
    run(adapters.TEXT_INPUT_MODE, tmp_path / "parsed-again", TEXT + "\nCASH 50.000")
    assert len(gemini.requests) == 4  # another parse of the image: a miss


def test_an_image_first_gemini_key_is_what_it_was_before_the_new_fields(tmp_path: Path) -> None:
    """Calls cached by the image-first adapter before the text modes and Ollama keep their file
    names and still read back: the new key fields are left out when they are None."""
    key = adapters.CallKey(
        sample_id="cord-v2-dev-0001",
        repeat=1,
        provider="gemini",
        model_requested=GEMINI,
        prompt_sha256=prompt_hash("image"),
        image_sha256=hashlib.sha256(PNG).hexdigest(),
        max_output_tokens=2048,
        thinking=False,
        cost_per_1k_input_usd="0",
        cost_per_1k_output_usd="0",
        schema_version=SCHEMA_VERSION,
    )
    new = (
        "text_sha256",
        "model_digest",
        "context_tokens",
        "host_class",
        "images_sha256",
        "call_timeout_s",
    )
    before = {k: v for k, v in asdict(key).items() if k not in new}
    assert key.as_json() == before
    expected = hashlib.sha256(json.dumps(before, sort_keys=True).encode("utf-8")).hexdigest()
    assert key.digest() == expected
    assert replace(key, model_digest=DIGEST).digest() != expected
    assert replace(key, context_tokens=8192).digest() != expected
    assert replace(key, host_class="tailnet").digest() != expected
    assert replace(key, images_sha256="c" * 64).digest() != expected
    assert replace(key, call_timeout_s=300.0).digest() != expected


# --- the winner rule's inputs are comparable across one model's modes -----------------------


def _record(config_file: str, extractor: Any, samples: list[Sample]) -> dict[str, Any]:
    data = json.loads((CONFIGS / config_file).read_text(encoding="utf-8"))
    config = replace(RunConfig.from_json(data), purpose=FIXTURE, overlay_sha256="f" * 64)
    found = extractor.prepare(samples) if hasattr(extractor, "prepare") else {}
    return run_eval(fill_config(config, found), samples, extractor, git=lambda: GIT)


def test_one_models_modes_and_the_rules_are_comparable(tmp_path: Path) -> None:
    """The committed Ollama configs fill without contradiction, and their records, with the rules
    baseline's over the same parse, pass `check_comparable` and go into the winner rule. Another
    model, or the same tag at other weights, is refused."""
    samples = [_sample(tmp_path, f"cord-v2-dev-000{i}", PNG + bytes([i])) for i in (1, 2, 3)]
    clock = FakeClock()
    ollama = Ollama(clock)
    records = [
        _record(
            "eval0-dev-rules.json",
            adapters.RulesExtractor(_parse_cache(tmp_path / "parsed")),
            samples,
        )
    ]
    for config_file, mode, thinking in (
        ("eval0-dev-ollama-text.json", adapters.TEXT_INPUT_MODE, False),
        ("eval0-dev-ollama-image.json", adapters.IMAGE_INPUT_MODE, False),
        ("eval0-dev-ollama-hybrid.json", adapters.HYBRID_INPUT_MODE, False),
        ("eval0-dev-ollama-text-thinking.json", adapters.TEXT_INPUT_MODE, True),
    ):
        extractor = _ollama(ollama, clock, mode, tmp_path, thinking=thinking)
        records.append(_record(config_file, extractor, samples))
    assert len(ollama.chats) == 4 * 3 * 3
    check_comparable(records)
    configs = [r["configuration"] for r in records]
    assert {c["model_digest_requested"] for c in configs[1:]} == {DIGEST}
    assert [c["thinking"] for c in configs] == [False, False, False, False, True]
    decision = choose([mode_result(r) for r in records])
    assert decision.leaders  # a decision, whatever it is: these are fixtures, not results

    gemini = _record(
        "eval0-dev-gemini-text.json",
        _gemini(Gemini(clock), clock, adapters.TEXT_INPUT_MODE, tmp_path),
        samples,
    )
    with pytest.raises(ValueError, match="more than one model"):
        check_comparable([*records, gemini])
    ollama.digest = REPULLED
    repulled = _record(
        "eval0-dev-ollama-text.json",
        _ollama(ollama, clock, adapters.TEXT_INPUT_MODE, tmp_path),
        samples,
    )
    with pytest.raises(ValueError, match="more than one model"):
        check_comparable([*records[:2], repulled])


def test_the_gemini_modes_are_comparable(tmp_path: Path) -> None:
    samples = [_sample(tmp_path, f"cord-v2-dev-000{i}", PNG + bytes([i])) for i in (1, 2, 3)]
    clock = FakeClock()
    gemini = Gemini(clock)
    records = [
        _record(name, _gemini(gemini, clock, mode, tmp_path), samples)
        for name, mode in (
            ("eval0-dev-gemini-text.json", adapters.TEXT_INPUT_MODE),
            ("eval0-dev-gemini-image.json", adapters.IMAGE_INPUT_MODE),
            ("eval0-dev-gemini-hybrid.json", adapters.HYBRID_INPUT_MODE),
        )
    ]
    check_comparable(records)
    assert [r["configuration"]["prompt_sha256"] for r in records] == [
        prompt_hash("text"),
        prompt_hash("image"),
        prompt_hash("hybrid"),
    ]


# --- the config files -----------------------------------------------------------------------


EVAL0_CONFIGS = {
    "eval0-dev-gemini-text.json": ("gemini/text-first", "gemini", "text-first", False, GEMINI),
    "eval0-dev-gemini-image.json": ("gemini/image-first", "gemini", "image-first", False, GEMINI),
    "eval0-dev-gemini-hybrid.json": ("gemini/hybrid", "gemini", "hybrid", False, GEMINI),
    "eval0-dev-ollama-text.json": ("ollama/text-first", "ollama", "text-first", False, QWEN),
    "eval0-dev-ollama-image.json": ("ollama/image-first", "ollama", "image-first", False, QWEN),
    "eval0-dev-ollama-hybrid.json": ("ollama/hybrid", "ollama", "hybrid", False, QWEN),
    # Follow-up 220: the image modes with the parse stage's page images, as the worker sends.
    "eval0-dev-ollama-image-pages.json": (
        "ollama/image-first/page-images",
        "ollama",
        "image-first",
        False,
        QWEN,
    ),
    "eval0-dev-ollama-hybrid-pages.json": (
        "ollama/hybrid/page-images",
        "ollama",
        "hybrid",
        False,
        QWEN,
    ),
    "eval0-dev-ollama-text-thinking.json": (
        "ollama/text-first+thinking",
        "ollama",
        "text-first",
        True,
        QWEN,
    ),
    # 2026-12-31: the larger model the maintainer pulled, under names of its own (the gate keys
    # baselines on the name, so a 27B run never pairs with a 9B baseline).
    "eval0-dev-ollama27b-hybrid.json": ("ollama-27b/hybrid", "ollama", "hybrid", False, QWEN27),
    "eval0-dev-ollama27b-image.json": (
        "ollama-27b/image-first",
        "ollama",
        "image-first",
        False,
        QWEN27,
    ),
}


def test_every_eval0_configuration_has_one_config_file() -> None:
    rules = RunConfig.from_json(
        json.loads((CONFIGS / "eval0-dev-rules.json").read_text(encoding="utf-8"))
    )
    assert sorted(p.name for p in CONFIGS.glob("eval0-dev-*.json")) == sorted(
        [*EVAL0_CONFIGS, "eval0-dev-rules.json"]
    )
    shared = ("purpose", "split", "dataset", "dataset_revision", "overlay_version", "sample_seed")
    for file_name, (name, provider, mode, thinking, model) in EVAL0_CONFIGS.items():
        config = RunConfig.from_json(json.loads((CONFIGS / file_name).read_text(encoding="utf-8")))
        assert (config.name, config.provider, config.input_mode) == (name, provider, mode)
        assert (config.thinking, config.model_requested, config.repeats) == (thinking, model, 3)
        assert all(getattr(config, k) == getattr(rules, k) for k in shared), file_name
        # Filled at run time, never typed in: the prompt hash, the parser, the digest.
        assert (config.prompt_sha256, config.parser_version) == (None, None)
        assert (config.model_source, config.model_digest_requested) == (None, None)
        # Every image mode says which image it sends (follow-up 220); the text modes none.
        expected = None
        if mode != "text-first":
            expected = "parse-page-images" if name.endswith("/page-images") else "file"
        assert config.image_source == expected, file_name


# --- review fixes of 2026-12-27 ------------------------------------------------------------


@pytest.mark.parametrize(
    "mode",
    [adapters.TEXT_INPUT_MODE, adapters.IMAGE_INPUT_MODE, adapters.HYBRID_INPUT_MODE],
)
def test_ollama_scores_no_image_off_the_public_list_in_any_mode(tmp_path: Path, mode: str) -> None:
    """A PNG replaced on disk (its bytes not the pinned revision's) is a failed prediction
    `NotPublicSample` in every mode, never parsed or sent, though Ollama allows no human review
    and the data guard lets it through. Its stale call-cache entry is not read either."""
    calls = tmp_path / "calls"
    clock = FakeClock()
    ollama = Ollama(clock)
    tampered = _sample(tmp_path, data=PNG + b"replaced")
    own = {tampered.id: hashlib.sha256(PNG + b"replaced").hexdigest()}
    first = _ollama(
        ollama, clock, mode, tmp_path, cache=adapters.CallCache(calls), public_sha256=own
    )
    first.prepare([tampered])
    assert first(tampered).error is None  # a cache entry for these very bytes now exists
    chats = len(ollama.chats)

    pinned = {tampered.id: hashlib.sha256(PNG).hexdigest()}
    extractor = _ollama(
        ollama,
        clock,
        mode,
        tmp_path,
        cache=adapters.CallCache(calls),
        public_sha256=pinned,
        parse_cache=_parse_cache(tmp_path / "parsed-refused", RefusePipeline()),
    )
    notes = extractor.prepare([tampered])["notes"]
    assert "never parsed or sent (failed predictions NotPublicSample" in notes
    assert "nothing cached for these samples" in notes  # the stale entry was not looked up
    prediction = extractor(tampered)
    assert (prediction.receipt, prediction.error) == (None, "NotPublicSample")
    assert len(ollama.chats) == chats
    assert extractor.stop_details()["cache_hits"] == 0


def test_records_from_two_parsers_or_text_exports_are_not_comparable(tmp_path: Path) -> None:
    """The rules record and a text-first record must rest on one parser version and one text
    export; records from before the config field are read from their notes."""
    samples = [_sample(tmp_path, f"cord-v2-dev-000{i}", PNG + bytes([i])) for i in (1, 2, 3)]
    clock = FakeClock()
    rules = _record(
        "eval0-dev-rules.json", adapters.RulesExtractor(_parse_cache(tmp_path / "p")), samples
    )
    text = _record(
        "eval0-dev-ollama-text.json",
        _ollama(Ollama(clock), clock, adapters.TEXT_INPUT_MODE, tmp_path),
        samples,
    )
    image = _record(
        "eval0-dev-ollama-image.json",
        _ollama(Ollama(clock), clock, adapters.IMAGE_INPUT_MODE, tmp_path),
        samples,
    )
    assert rules["configuration"]["text_export_sha256"] == EXPORT
    assert text["configuration"]["text_export_sha256"] == EXPORT
    assert image["configuration"]["parser_version"] is None  # image-first reads no parse
    check_comparable([rules, text, image])

    other_parser = copy.deepcopy(text)
    other_parser["configuration"]["parser_version"] = "docling-9.9.10+models.test"
    with pytest.raises(ValueError, match="2 parser versions"):
        check_comparable([rules, other_parser])
    other_export = copy.deepcopy(text)
    other_export["configuration"]["text_export_sha256"] = "d" * 64
    with pytest.raises(ValueError, match="2 text exports"):
        check_comparable([rules, other_export])
    old = copy.deepcopy(rules)  # a record written before the field: the notes say it
    old["configuration"]["text_export_sha256"] = None
    assert harness.text_export_of(old) == EXPORT
    with pytest.raises(ValueError, match="2 text exports"):
        check_comparable([old, other_export])


def test_num_ctx_is_sent_recorded_and_keyed(tmp_path: Path) -> None:
    calls = tmp_path / "calls"
    clock = FakeClock()
    ollama = Ollama(clock)
    sample = _sample(tmp_path)
    extractor = _ollama(
        ollama, clock, adapters.TEXT_INPUT_MODE, tmp_path, cache=adapters.CallCache(calls)
    )
    notes = extractor.prepare([sample])["notes"]
    assert "num_ctx 8192 tokens" in notes and "a tailnet address" in notes
    assert extractor(sample).error is None
    assert ollama.chats[0]["options"]["num_ctx"] == 8192
    (entry,) = calls.glob("*.json")
    key = json.loads(entry.read_text(encoding="utf-8"))["key"]
    assert (key["context_tokens"], key["host_class"]) == (8192, "tailnet")

    wider = _ollama(
        ollama,
        clock,
        adapters.TEXT_INPUT_MODE,
        tmp_path,
        cache=adapters.CallCache(calls),
        config=_ollama_config(context_tokens=16384),
    )
    wider.prepare([sample])
    assert wider(sample).error is None
    assert len(ollama.chats) == 2  # another context window: a miss, not a reused call


def test_an_ollama_run_without_num_ctx_stops_before_any_call(tmp_path: Path) -> None:
    clock = FakeClock()
    ollama = Ollama(clock)
    extractor = _ollama(
        ollama,
        clock,
        adapters.TEXT_INPUT_MODE,
        tmp_path,
        config=_ollama_config(context_tokens=None),
    )
    with pytest.raises(SystemExit, match="num_ctx"):
        extractor.prepare([_sample(tmp_path)])
    assert ollama.chats == [] and ollama.tags == 0


def test_a_reply_that_fills_the_context_is_a_context_limit_without_repair(tmp_path: Path) -> None:
    """prompt_eval_count + eval_count at 95 % of num_ctx: Ollama may have cut the prompt, so the
    answer is not scored, even a valid one, and not repaired. A cache read checks it again."""
    calls = tmp_path / "calls"
    clock = FakeClock()
    ollama = Ollama(clock)
    ollama.replies = [{"prompt_eval_count": 7800, "eval_count": 10}]  # 7810 >= 0.95 * 8192
    sample = _sample(tmp_path)

    def run() -> Any:
        extractor = _ollama(
            ollama, clock, adapters.TEXT_INPUT_MODE, tmp_path, cache=adapters.CallCache(calls)
        )
        extractor.prepare([sample])
        return extractor(sample)

    first = run()
    assert (first.receipt, first.error, first.repair_calls) == (None, "ContextLimit", 0)
    assert len(ollama.chats) == 1
    again = run()  # from the cache
    assert again.error == "ContextLimit" and len(ollama.chats) == 1


def test_a_reply_cut_by_the_output_limit_is_an_output_limit(tmp_path: Path) -> None:
    """done_reason "length" (num_predict spent, thinking included) on both the first call and
    the repair: the failure says so instead of SchemaValidation. A repair that answers in full
    is kept, as the extract stage would keep it."""
    clock = FakeClock()
    ollama = Ollama(clock)
    cut = {"message": {"role": "assistant", "content": '{"total": "5.0'}, "done_reason": "length"}
    ollama.replies = [cut, cut]
    sample = _sample(tmp_path)
    extractor = _ollama(ollama, clock, adapters.TEXT_INPUT_MODE, tmp_path, thinking=True)
    extractor.prepare([sample])
    prediction = extractor(sample)
    assert (prediction.error, prediction.repair_calls) == ("OutputLimit", 1)
    ollama.replies = [cut]
    repaired = extractor(sample)
    assert (repaired.error, repaired.repair_calls) == (None, 1)


def test_a_digest_the_chat_had_no_time_to_read_is_read_again(tmp_path: Path) -> None:
    """The provider's tags read after the chat failed (its deadline spent, or one bad reply):
    the adapter reads it once more on its own deadline and keeps the call; a digest that still
    cannot be read stops the run (test_a_digest_change_during_the_run_stops_it_...)."""
    calls = tmp_path / "calls"
    clock = FakeClock()
    ollama = Ollama(clock)
    sample = _sample(tmp_path)
    extractor = _ollama(
        ollama, clock, adapters.IMAGE_INPUT_MODE, tmp_path, cache=adapters.CallCache(calls)
    )
    extractor.prepare([sample])

    def tags_fail_once() -> None:
        ollama.tag_errors = 1

    ollama.on_chat = tags_fail_once
    prediction = extractor(sample)
    assert prediction.error is None and prediction.model_served == f"{QWEN}@{DIGEST}"
    assert ollama.tags == 3  # the pin, the provider's read (HTTP 500), the adapter's re-read
    assert len(list(calls.glob("*.json"))) == 1  # kept


def test_a_loopback_run_does_not_reuse_tailnet_calls(tmp_path: Path) -> None:
    calls = tmp_path / "calls"
    clock = FakeClock()
    ollama = Ollama(clock)
    sample = _sample(tmp_path)
    for url in (TAILNET_URL, "http://127.0.0.1:11434"):
        extractor = _ollama(
            ollama,
            clock,
            adapters.TEXT_INPUT_MODE,
            tmp_path,
            cache=adapters.CallCache(calls),
            config=_ollama_config(url),
        )
        notes = extractor.prepare([sample])["notes"]
        assert f"a {adapters.host_class(url)} address" in notes
        assert extractor(sample).error is None
    assert len(ollama.chats) == 2
    assert adapters.host_class("http://localhost:11434") == "loopback"
    assert adapters.host_class("http://192.168.1.5:11434") == "other"


# --- the image-use check (ADR 0014) ---------------------------------------------------------


class ColourModel:
    """A vision model, scripted: answers the colour of the PNG it is sent (`blind`: always the
    same colour, as a model that ignores the image would)."""

    def __init__(self, blind: bool = False, digest: str = DIGEST) -> None:
        self.blind = blind
        self.digest = digest
        self.images = {
            image_check.solid_png(rgb): name for name, rgb in image_check.COLOURS.items()
        }
        self.chats: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            tag = {"name": QWEN, "model": QWEN, "digest": self.digest}
            return httpx.Response(200, json={"models": [tag]})
        body = json.loads(request.content)
        self.chats.append(body)
        (image,) = body["messages"][0]["images"]
        colour = "red" if self.blind else self.images[base64.b64decode(image)]
        return httpx.Response(
            200,
            json={
                "model": QWEN,
                "message": {"role": "assistant", "content": json.dumps({"colour": colour})},
                "prompt_eval_count": 40,
                "eval_count": 5,
                "done_reason": "stop",
            },
        )


def _check_record(model: ColourModel, runs: Path, colours: list[str]) -> dict[str, Any]:
    provider = OllamaProvider(_ollama_config(), transport=httpx.MockTransport(model))
    trials = image_check.run_trials(provider, DIGEST, colours)
    now = datetime(2026, 12, 27, 9, 0, tzinfo=UTC)
    record = image_check.build_record(
        run_id=image_check.new_run_id(now),
        started=now,
        finished=now,
        git=GIT,
        provider=provider,
        digest=DIGEST,
        host_class="tailnet",
        trials=trials,
    )
    image_check.write_record(record, runs)
    return record


def test_the_image_check_passes_a_model_that_reads_the_image_and_fails_a_blind_one(
    tmp_path: Path,
) -> None:
    seeing = _check_record(ColourModel(), tmp_path / "a", ["green", "red", "white"])
    assert seeing["result"] == "pass"
    assert [t["answer"] for t in seeing["trials"]] == ["green", "red", "white"]
    assert (seeing["model_digest"], seeing["num_ctx"], seeing["host_class"]) == (
        DIGEST,
        8192,
        "tailnet",
    )
    blind = _check_record(ColourModel(blind=True), tmp_path / "b", ["green", "red", "white"])
    assert blind["result"] == "fail"  # right once at most: the same answer to the same prompt
    assert [t["correct"] for t in blind["trials"]] == [False, True, False]
    repulled = _check_record(ColourModel(digest=REPULLED), tmp_path / "c", ["red", "blue", "black"])
    assert repulled["result"] == "error"
    assert {t["error"] for t in repulled["trials"]} == {"ModelDigestChanged"}
    png = image_check.solid_png((1, 2, 3))
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and png.endswith(b"IEND\xaeB`\x82")


def test_ollama_image_modes_refuse_to_start_without_a_passing_image_check(tmp_path: Path) -> None:
    """ADR 0014's precondition, enforced: image-first and hybrid need a recorded pass for the
    requested tag at the pinned digest; text-first does not. A failing record, or a pass for
    other weights, does not count."""
    runs = tmp_path / "runs"
    clock = FakeClock()
    sample = _sample(tmp_path)
    for mode in (adapters.IMAGE_INPUT_MODE, adapters.HYBRID_INPUT_MODE):
        ollama = Ollama(clock)
        extractor = _ollama(ollama, clock, mode, tmp_path, image_check_runs=runs)
        with pytest.raises(SystemExit, match="no passing image-use check"):
            extractor.prepare([sample])
        assert ollama.chats == []
    text = _ollama(Ollama(clock), clock, adapters.TEXT_INPUT_MODE, tmp_path, image_check_runs=runs)
    assert "image use checked" not in text.prepare([sample])["notes"]

    _check_record(ColourModel(blind=True), runs, ["green", "red", "white"])
    _check_record(ColourModel(digest=REPULLED), runs, ["green", "red", "white"])
    with pytest.raises(SystemExit, match="no passing image-use check"):
        _ollama(Ollama(clock), clock, adapters.HYBRID_INPUT_MODE, tmp_path, image_check_runs=runs)(
            sample
        )
    passed = _check_record(ColourModel(), runs, ["yellow", "black", "blue"])
    assert image_check.find_pass(QWEN, "sha256:" + DIGEST, runs) == passed["run_id"]
    assert image_check.find_pass(QWEN, REPULLED, runs) is None
    assert image_check.find_pass("other:1b", DIGEST, runs) is None
    for mode in (adapters.IMAGE_INPUT_MODE, adapters.HYBRID_INPUT_MODE):
        extractor = _ollama(Ollama(clock), clock, mode, tmp_path, image_check_runs=runs)
        notes = extractor.prepare([sample])["notes"]
        assert f"image use checked for this digest: {passed['run_id']}" in notes
        assert extractor(sample).error is None
