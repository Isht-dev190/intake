"""The extract stage's input mode (ADR 0014): unset, each provider runs its own default, and the
prompt, the page images and the `extraction_runs` row follow the provider that serves the call;
hybrid falls back to the text when the parse stored no page image (follow-up 976). Real Postgres
and object store, scripted providers: no model is called."""

import json
import logging
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

import psycopg
import pytest

from intake_api import worker
from intake_api.blobstore import S3BlobStore
from intake_api.extract import (
    MAX_TEXT_CHARS,
    ExtractMode,
    ExtractStage,
    InputMode,
    _dropped_images,
    build_prompt,
    default_input_mode,
    prompt_hash,
    spent_today,
)
from intake_api.providers import (
    FakeProvider,
    Provider,
    ProviderRouter,
    ProviderUnavailableError,
    SpendGuard,
    fake_config,
)
from intake_api.queue import JobInfo, PermanentError
from intake_api.stages import Outcome, StageRunner
from tests.conftest import TENANT_A, SessionsFor, service_settings
from tests.test_extract import GOOD, RECEIPT, _extractions, _run
from tests.test_parse import (  # noqa: F401 (fixtures)
    FakeParser,
    NewUpload,
    _ok,
    _png,
    _reply,
    new_upload,
    runner_for,
)
from tests.test_queue import NO_WAIT, _doc
from tests.test_validate import _results, validator  # noqa: F401 (fixture)

pytestmark = pytest.mark.anyio

Kind = Literal["ollama", "gemini"]
MakeStage = Callable[..., StageRunner]


def _provider(kind: Kind, *replies: str | BaseException) -> FakeProvider:
    # Not flagged for human review, so the data guard lets a scripted Gemini serve these private
    # test documents (the guard itself is tested in test_providers.py and test_extract.py).
    return FakeProvider(
        replace(fake_config(kind), kind=kind), list(replies), model_digest="sha256:fake"
    )


class _InTurn(ProviderRouter):
    """Chooses its providers in turn, one per run of the stage: today's router never moves a
    document to another provider by itself, so this stands in for one that would."""

    def choose(self, *, is_public_sample: bool, preferred: str | None = None) -> Provider:
        return self.providers.pop(0)


@pytest.fixture
def stage_of(sessions_for: SessionsFor, store_for: Callable[[str], S3BlobStore]) -> MakeStage:
    """An extract runner that uses these providers in turn; `mode` None is unset."""
    sessions = sessions_for("extract")

    def make(*providers: FakeProvider, mode: ExtractMode | None = None) -> StageRunner:
        guard = SpendGuard(
            per_run_cap_usd=Decimal(0),
            per_day_cap_usd=Decimal(0),
            spent_today=spent_today(sessions),
        )
        stage = ExtractStage(
            store_for("extract"),
            _InTurn(providers),
            guard,
            sessions,
            mode=mode,
            pipeline_version="test",
        )
        return StageRunner("extract", stage, sessions, NO_WAIT)

    return make


@pytest.fixture
def parsed_reply(
    new_upload: NewUpload,  # noqa: F811
    runner_for: Callable[[FakeParser], StageRunner],  # noqa: F811
) -> Callable[..., Any]:
    """A document parsed from this parser reply."""

    async def make(body: dict[str, Any] | None = None) -> UUID:
        doc_id, _ = await new_upload()
        runner = runner_for(FakeParser(_ok(body or _reply())))
        assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
        return doc_id

    return make


def _no_images(text: str | None = None) -> dict[str, Any]:
    body = _reply()
    for page, reason in zip(body["pages"], ("not_rendered", "over_budget"), strict=True):
        page["image_png_b64"] = None
        page["image_note"] = {"action": "dropped", "reason": reason}
    if text is not None:
        body["text"] = text
    return body


def _assert_mode(row: dict[str, Any], mode: InputMode) -> None:
    assert (row["input_mode"], row["prompt_hash"]) == (mode, prompt_hash(mode))


# -- each provider's default ----------------------------------------------------------------


def test_the_defaults_by_provider_kind() -> None:
    assert (default_input_mode("ollama"), default_input_mode("gemini")) == ("hybrid", "text")
    # Negative: a kind with no recorded winner gets the ADR's own default, never hybrid.
    assert default_input_mode("some-new-provider") == "text"


async def test_unset_each_document_runs_the_default_of_the_provider_that_serves_it(
    parsed_reply: Callable[..., Any], stage_of: MakeStage, admin_sql: psycopg.Connection
) -> None:
    """One worker, two providers, a document each: prompt, images and record follow the one
    that served it, in either order."""
    first, second = await parsed_reply(), await parsed_reply()
    gemini, ollama = _provider("gemini", GOOD), _provider("ollama", GOOD)
    runner = stage_of(gemini, ollama)
    assert await _run(runner, first) is Outcome.SUCCEEDED
    assert await _run(runner, second) is Outcome.SUCCEEDED

    [asked], [row] = gemini.requests, _extractions(admin_sql, first)
    assert row["provider"] == "gemini"
    _assert_mode(row, "text")
    assert (asked.images, asked.prompt) == ((), build_prompt("text", _reply()["text"]))

    [asked], [row] = ollama.requests, _extractions(admin_sql, second)
    assert row["provider"] == "ollama"
    _assert_mode(row, "hybrid")
    assert asked.images == (_png(1), _png(2))
    assert asked.prompt == build_prompt("hybrid", _reply()["text"])


async def test_a_document_that_falls_over_to_another_provider_records_each_call_in_its_mode(
    parsed_reply: Callable[..., Any], stage_of: MakeStage, admin_sql: psycopg.Connection
) -> None:
    """Tried on Ollama (down), then served by Gemini: the failed call stays recorded as hybrid,
    the answer as text, and Gemini is never sent the page images."""
    doc_id = await parsed_reply()
    down = _provider("ollama", ProviderUnavailableError("ollama", "down", status=503))
    gemini = _provider("gemini", GOOD)
    runner = stage_of(down, gemini)
    with pytest.raises(ProviderUnavailableError):
        await _run(runner, doc_id)
    assert await runner.run(JobInfo(None, 2), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    failed, answered = _extractions(admin_sql, doc_id)
    assert (failed["provider"], failed["outcome"]) == ("ollama", "error")
    _assert_mode(failed, "hybrid")
    assert (answered["provider"], answered["outcome"]) == ("gemini", "valid")
    _assert_mode(answered, "text")
    assert len(down.requests[0].images) == 2 and gemini.requests[0].images == ()


@pytest.mark.parametrize("mode", ["text", "image", "hybrid"])
@pytest.mark.parametrize("kind", ["ollama", "gemini"])
async def test_a_configured_mode_applies_to_every_provider(
    parsed_reply: Callable[..., Any],
    stage_of: MakeStage,
    admin_sql: psycopg.Connection,
    kind: Kind,
    mode: InputMode,
) -> None:
    doc_id = await parsed_reply()
    provider = _provider(kind, GOOD)
    assert await _run(stage_of(provider, mode=mode), doc_id) is Outcome.SUCCEEDED
    [row] = _extractions(admin_sql, doc_id)
    _assert_mode(row, mode)
    assert len(provider.requests[0].images) == (0 if mode == "text" else 2)


# -- hybrid with no page image (follow-up 976) ----------------------------------------------


@pytest.mark.parametrize("mode", [None, "hybrid"])
async def test_hybrid_without_a_page_image_extracts_the_text_and_says_so(
    parsed_reply: Callable[..., Any],
    stage_of: MakeStage,
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
    mode: ExtractMode | None,
) -> None:
    """The call and its repair are text-mode calls and are recorded as such; one warning names
    the document and why the images are missing, never the document's text."""
    doc_id = await parsed_reply(_no_images())
    ollama = _provider("ollama", "not json", GOOD)
    with caplog.at_level(logging.WARNING, logger="intake_api.extract"):
        assert await _run(stage_of(ollama, mode=mode), doc_id) is Outcome.SUCCEEDED
    rows = _extractions(admin_sql, doc_id)
    assert [r["outcome"] for r in rows] == ["invalid", "valid"]
    for row in rows:
        _assert_mode(row, "text")
    text = _reply()["text"]
    assert [r.images for r in ollama.requests] == [(), ()]
    assert ollama.requests[0].prompt == build_prompt("text", text)
    [warning] = [r for r in caplog.records if "instead of hybrid" in r.getMessage()]
    assert "(not_rendered, over_budget)" in warning.getMessage()
    assert warning.__dict__["document_id"] == str(doc_id)
    assert text not in caplog.text


async def test_validate_grounds_a_fallback_only_in_the_text_the_model_was_sent(
    parsed_reply: Callable[..., Any],
    stage_of: MakeStage,
    validator: StageRunner,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """Validate reads the recorded mode: a text run is grounded in the text within the prompt's
    bound. Recorded as hybrid, the total below (past the bound, so never sent) would pass."""
    filler = "THANK YOU\n" * (MAX_TEXT_CHARS // 10 + 1)
    doc_id = await parsed_reply(_no_images(f"FLAT WHITE 1 4.50\n{filler}TOTAL 9.75\n"))
    unsent = json.dumps({**RECEIPT, "total": "9.75"})
    ollama = _provider("ollama", unsent)
    assert await _run(stage_of(ollama), doc_id) is Outcome.SUCCEEDED
    assert "9.75" not in ollama.requests[0].prompt
    [row] = _extractions(admin_sql, doc_id)
    assert (row["input_mode"], row["input_truncated"]) == ("text", True)
    assert await _run(validator, doc_id) is Outcome.SUCCEEDED
    [verdict] = _results(admin_sql, doc_id)
    assert verdict["decision"] == "needs_review"
    assert verdict["verdict"]["fields"]["total"] == "untrusted"


async def test_image_mode_without_a_page_image_still_goes_dead(
    parsed_reply: Callable[..., Any], stage_of: MakeStage, admin_sql: psycopg.Connection
) -> None:
    """Negative: image mode was configured to send no OCR text, so it never falls back."""
    doc_id = await parsed_reply(_no_images())
    ollama = _provider("ollama", GOOD)
    with pytest.raises(PermanentError, match="image mode needs page images"):
        await _run(stage_of(ollama, mode="image"), doc_id)
    assert _doc(admin_sql, doc_id)[1:3] == ("dead", "extract")
    assert ollama.requests == [] and _extractions(admin_sql, doc_id) == []


async def test_hybrid_with_a_page_image_does_not_fall_back(
    parsed_reply: Callable[..., Any],
    stage_of: MakeStage,
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Negative: one image of two is enough for hybrid, as before."""
    body = _no_images()
    body["pages"][1] = _reply()["pages"][1]
    doc_id = await parsed_reply(body)
    ollama = _provider("ollama", GOOD)
    assert await _run(stage_of(ollama), doc_id) is Outcome.SUCCEEDED
    [row] = _extractions(admin_sql, doc_id)
    _assert_mode(row, "hybrid")
    assert ollama.requests[0].images == (_png(2),)
    assert "instead of hybrid" not in caplog.text


@pytest.mark.parametrize(
    "metadata",
    [None, {}, {"page_image_notes": ["x"]}, {"page_image_notes": {"1": {"reason": "<script>"}}}],
)
def test_an_unknown_drop_reason_is_not_logged(metadata: Any) -> None:
    assert _dropped_images(metadata) == "no reason recorded"


# -- the worker -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("setting", "logged"),
    [
        (None, "ollama hybrid, gemini text (each provider's default)"),
        ("image", "ollama image, gemini image (INTAKE_EXTRACT_MODE)"),
    ],
)
async def test_the_worker_passes_the_setting_on_and_logs_the_modes(
    sessions_for: SessionsFor,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    setting: ExtractMode | None,
    logged: str,
) -> None:
    providers = [_provider("ollama"), _provider("gemini")]
    monkeypatch.setattr(worker, "load_provider_settings", lambda _service: object())
    monkeypatch.setattr(worker, "load_providers", lambda _settings: providers)
    monkeypatch.setattr(
        worker,
        "spend_guard",
        lambda _settings, spent: SpendGuard(
            per_run_cap_usd=Decimal(0), per_day_cap_usd=Decimal(0), spent_today=spent
        ),
    )
    settings = service_settings("extract", extract_mode=setting)
    with caplog.at_level(logging.INFO, logger="intake_api.worker"):
        async with worker.stage_work("extract", settings, sessions_for("extract")) as work:
            assert isinstance(work, ExtractStage) and work.mode == setting
    assert f"extract input modes: {logged}" in caplog.text


async def test_rules_still_loads_no_provider(
    sessions_for: SessionsFor, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: Any) -> Any:
        raise AssertionError("rules mode loaded the providers")

    monkeypatch.setattr(worker, "load_provider_settings", refuse)
    monkeypatch.setattr(worker, "load_providers", refuse)
    settings = service_settings("extract", extract_mode="rules")
    async with worker.stage_work("extract", settings, sessions_for("extract")) as work:
        assert isinstance(work, ExtractStage)
        assert (work.mode, work.router.providers) == ("rules", [])
