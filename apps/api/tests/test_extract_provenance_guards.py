"""Extract's provenance guards: an Ollama run recorded without its model digest says so
(follow-up 36), and a parse generation written by two producers is refused (follow-up 43).

No model is called: the Ollama provider talks to an `httpx.MockTransport`.
"""

import asyncio
import json
import logging
from collections.abc import Callable
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import psycopg
import pytest

from intake_api.blobstore import S3BlobStore
from intake_api.extract import ExtractStage, _one_producer, spent_today
from intake_api.providers import (
    ModelRequest,
    OllamaProvider,
    ProviderConfig,
    ProviderRouter,
    SpendGuard,
)
from intake_api.queue import JobInfo, PermanentError
from intake_api.stages import Outcome, StageRunner
from intake_api.tenancy import tenant_session
from tests.conftest import TENANT_A, SessionsFor
from tests.test_extract import (  # noqa: F401 (fixtures)
    GOOD,
    ExtractRunner,
    Parsed,
    _extractions,
    extract_for,
    parsed,
)
from tests.test_parse import new_upload, runner_for  # noqa: F401 (fixtures)
from tests.test_queue import NO_WAIT, _doc

pytestmark = pytest.mark.anyio

MODEL = "qwen3.5:9b"
DIGEST = "sha256:0123abcd"
Handler = Callable[[httpx.Request], httpx.Response]


def _config() -> ProviderConfig:
    return ProviderConfig(
        name="ollama",
        kind="ollama",
        model=MODEL,
        base_url="http://gpu.test:11434",
        allows_human_review=False,
        timeout_s=5.0,
        max_output_tokens=512,
    )


def _chat() -> dict[str, Any]:
    return {
        "model": MODEL,
        "message": {"role": "assistant", "content": GOOD},
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 120,
        "eval_count": 30,
    }


def _handler(tags: httpx.Response) -> Handler:
    def handle(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return tags
        return httpx.Response(200, json=_chat())

    return handle


@pytest.fixture
def ollama_extract(
    sessions_for: SessionsFor, store_for: Callable[[str], S3BlobStore]
) -> Callable[[Handler], StageRunner]:
    sessions = sessions_for("extract")

    def make(handler: Handler) -> StageRunner:
        provider = OllamaProvider(_config(), transport=httpx.MockTransport(handler))
        guard = SpendGuard(
            per_run_cap_usd=Decimal(0),
            per_day_cap_usd=Decimal(0),
            spent_today=spent_today(sessions),
        )
        stage = ExtractStage(
            store_for("extract"),
            ProviderRouter([provider]),
            guard,
            sessions,
            mode="text",
            pipeline_version="test",
        )
        return StageRunner("extract", stage, sessions, NO_WAIT)

    return make


async def _run(runner: StageRunner, doc_id: UUID) -> Outcome:
    return await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1)


def _unpinned(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == "intake_api.extract" and "without a model digest" in r.getMessage()
    ]


# -- follow-up 36: an unpinned Ollama run is said to be one --------------------------------


@pytest.mark.parametrize(
    ("tags", "reason"),
    [
        (
            httpx.Response(200, json={"models": [{"name": "other:1b", "digest": "sha256:x"}]}),
            "not_listed",
        ),
        (httpx.Response(500, json={"error": "tags broke"}), "tags_unavailable"),
        (httpx.Response(200, json={"models": "not a list"}), "tags_unavailable"),
    ],
)
async def test_an_ollama_run_without_a_digest_is_recorded_as_unpinned(
    tags: httpx.Response,
    reason: str,
    parsed: Parsed,  # noqa: F811
    ollama_extract: Callable[[Handler], StageRunner],
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="intake_api.extract")
    doc_id = await parsed()
    # Still used, as before wave 20: whether to refuse such a call or flag the run in a column
    # is the maintainer's decision (follow-up 36), not something ADR 0004 settles.
    assert await _run(ollama_extract(_handler(tags)), doc_id) is Outcome.SUCCEEDED
    assert _doc(admin_sql, doc_id)[0] == "extracted"
    [row] = _extractions(admin_sql, doc_id)
    assert (row["outcome"], row["model_served"], row["model_digest"]) == ("valid", MODEL, None)
    [record] = _unpinned(caplog)
    assert record.levelno == logging.WARNING
    assert record.__dict__["digest_missing"] == reason
    assert record.__dict__["document_id"] == str(doc_id)
    assert record.__dict__["provider"] == "ollama"
    assert reason in record.getMessage()


async def test_a_pinned_ollama_run_records_its_digest_and_no_warning(
    parsed: Parsed,  # noqa: F811
    ollama_extract: Callable[[Handler], StageRunner],
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="intake_api.extract")
    doc_id = await parsed()
    tags = httpx.Response(200, json={"models": [{"name": MODEL, "model": MODEL, "digest": DIGEST}]})
    assert await _run(ollama_extract(_handler(tags)), doc_id) is Outcome.SUCCEEDED
    [row] = _extractions(admin_sql, doc_id)
    assert row["model_digest"] == DIGEST
    assert _unpinned(caplog) == []


async def test_the_completion_names_why_the_digest_is_missing() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": []})
        return httpx.Response(200, json=_chat())

    provider = OllamaProvider(_config(), transport=httpx.MockTransport(handler))
    completion = await provider.complete(ModelRequest(prompt="p", schema={"type": "object"}))
    assert (completion.model_digest, completion.model_digest_missing) == (None, "not_listed")
    # The public digest read keeps its plain answer.
    assert await provider.model_digest() is None


async def test_a_spent_deadline_skips_the_tags_call_and_says_so(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The `deadline_spent` branch: no tags request once the deadline has passed."""
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths.append(req.url.path)
        return httpx.Response(200, json={"models": [{"name": MODEL, "digest": DIGEST}]})

    caplog.set_level(logging.WARNING, logger="intake_api.providers")
    provider = OllamaProvider(_config(), transport=httpx.MockTransport(handler))
    past = asyncio.get_running_loop().time() - 1.0
    assert await provider._digest_or_reason(MODEL, past) == (None, "deadline_spent")
    assert await provider._digest(MODEL, past) is None
    assert paths == []
    skipped = [r for r in caplog.records if "deadline spent" in r.getMessage()]
    assert len(skipped) == 2
    assert all(r.levelno == logging.WARNING for r in skipped)
    assert all(r.__dict__["provider"] == "ollama" for r in skipped)


async def test_a_chat_that_spends_the_deadline_is_recorded_as_unpinned(
    parsed: Parsed,  # noqa: F811
    ollama_extract: Callable[[Handler], StageRunner],
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As if the chat used the whole deadline: the real `_digest_or_reason` sees it spent, the
    reply is still used, and extract's WARNING carries `deadline_spent`."""
    real = OllamaProvider._digest_or_reason

    async def spent(
        self: OllamaProvider, model: str, deadline: float
    ) -> tuple[str | None, str | None]:
        return await real(self, model, asyncio.get_running_loop().time() - 1.0)

    monkeypatch.setattr(OllamaProvider, "_digest_or_reason", spent)
    caplog.set_level(logging.WARNING, logger="intake_api.extract")
    doc_id = await parsed()
    tags_calls: list[str] = []
    listed = httpx.Response(200, json={"models": [{"name": MODEL, "digest": DIGEST}]})

    def handle(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            tags_calls.append(req.url.path)
            return listed
        return httpx.Response(200, json=_chat())

    assert await _run(ollama_extract(handle), doc_id) is Outcome.SUCCEEDED
    assert tags_calls == []
    [row] = _extractions(admin_sql, doc_id)
    assert (row["outcome"], row["model_digest"]) == ("valid", None)
    [record] = _unpinned(caplog)
    assert record.__dict__["digest_missing"] == "deadline_spent"
    assert record.__dict__["document_id"] == str(doc_id)


async def test_a_provider_without_digests_is_not_flagged(
    parsed: Parsed,  # noqa: F811
    extract_for: ExtractRunner,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Only Ollama publishes a weights digest (ADR 0004); a fake or Gemini reply has none."""
    caplog.set_level(logging.WARNING, logger="intake_api.extract")
    doc_id = await parsed()
    runner, fake = extract_for(GOOD)
    fake.model_digest = None
    assert await _run(runner, doc_id) is Outcome.SUCCEEDED
    assert _unpinned(caplog) == []


# -- follow-up 43: one producer per parse generation ---------------------------------------


def _stray(admin: psycopg.Connection, doc_id: UUID, kind: str, generation: int = 1) -> None:
    """An artefact of another producer, as if a second parser had written it."""
    digest = "f" * 64
    admin.execute(
        "INSERT INTO artefacts (tenant_id, document_id, generation, kind, producer, page,"
        " object_key, sha256, size_bytes, metadata) VALUES (%s, %s, %s, %s, %s, %s, %s, %s,"
        " %s, %s)",
        (
            TENANT_A,
            doc_id,
            generation,
            kind,
            "other-parser-9.9",
            1 if kind == "page_image" else None,
            f"{TENANT_A}/{digest}",
            digest,
            1,
            json.dumps({}),
        ),
    )


@pytest.mark.parametrize("kind", ["parsed_text", "page_image"])
async def test_a_generation_with_two_parse_producers_is_refused(
    kind: str,
    parsed: Parsed,  # noqa: F811
    extract_for: ExtractRunner,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await parsed()
    _stray(admin_sql, doc_id, kind)
    runner, fake = extract_for(GOOD)
    with pytest.raises(PermanentError, match="more than one parse producer"):
        await _run(runner, doc_id)
    assert fake.requests == []  # refused before any model call
    assert _doc(admin_sql, doc_id) == ("parsed", "dead", "extract", 1)


async def test_other_producers_of_another_generation_do_not_matter(
    parsed: Parsed,  # noqa: F811
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await parsed()
    _stray(admin_sql, doc_id, "parsed_text", generation=1)
    text_row = {"document_id": doc_id, "generation": 2, "producer": "docling-2.0-test"}
    async with tenant_session(sessions_for("extract"), TENANT_A) as session, session.begin():
        await _one_producer(session, text_row)  # no raise: generation 1 is not read
        with pytest.raises(PermanentError):
            await _one_producer(session, {**text_row, "generation": 1})
