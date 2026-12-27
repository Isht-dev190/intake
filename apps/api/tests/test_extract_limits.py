"""Follow-up 249 (migration 0025): the extract worker records the context window it sent
(`extraction_runs.context_tokens`) and flags a reply cut by it or by the output limit, as the
eval does (`ContextLimit`, `OutputLimit`). Real Postgres and object store; a scripted provider
that reports token counts and a stop reason. No real model is called."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any

import psycopg
import pytest

from intake_api.blobstore import S3BlobStore
from intake_api.extract import (
    CONTEXT_FULL_SHARE,
    ContextLimit,
    ExtractStage,
    OutputLimit,
    context_full,
    spent_today,
)
from intake_api.providers import (
    Completion,
    ModelRequest,
    ProviderConfig,
    ProviderRouter,
    SpendGuard,
    fake_config,
    parse_json_object,
)
from intake_api.queue import PermanentError
from intake_api.stages import Outcome, StageRunner
from tests.conftest import SessionsFor
from tests.test_extract import GOOD, RECEIPT, Parsed, _extractions, _run, parsed  # noqa: F401
from tests.test_parse import new_upload, runner_for  # noqa: F401 (fixtures)
from tests.test_queue import NO_WAIT, _doc

pytestmark = pytest.mark.anyio

WINDOW = 8192


@dataclass(frozen=True)
class Reply:
    text: str
    input_tokens: int | None = 1000
    output_tokens: int | None = 200
    finish_reason: str = "stop"


@dataclass
class CountingProvider:
    """Scripted replies with token counts and a stop reason (FakeProvider reports neither)."""

    config: ProviderConfig
    replies: list[Reply]
    requests: list[ModelRequest] = field(default_factory=list)

    async def complete(self, request: ModelRequest) -> Completion:
        self.requests.append(request)
        reply = self.replies.pop(0)
        return Completion(
            text=reply.text,
            data=parse_json_object(reply.text),
            model_requested=self.config.model,
            model_served=self.config.model,
            model_digest=None,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            latency_ms=0,
            cost_usd=Decimal(0),
            finish_reason=reply.finish_reason,
        )


Make = Callable[..., tuple[StageRunner, CountingProvider]]


@pytest.fixture
def extract_with(sessions_for: SessionsFor, store_for: Callable[[str], S3BlobStore]) -> Make:
    sessions = sessions_for("extract")

    def make(*replies: Reply, context_tokens: int | None = WINDOW) -> tuple[StageRunner, Any]:
        provider = CountingProvider(
            replace(fake_config(), context_tokens=context_tokens), list(replies)
        )
        guard = SpendGuard(
            per_run_cap_usd=Decimal(0),
            per_day_cap_usd=Decimal(0),
            spent_today=spent_today(sessions),
        )
        stage = ExtractStage(
            store_for("extract"), ProviderRouter([provider]), guard, sessions, pipeline_version="t"
        )
        return StageRunner("extract", stage, sessions, NO_WAIT), provider

    return make


def _full(at: float = CONTEXT_FULL_SHARE) -> Reply:
    used = int(WINDOW * at) + 1
    return Reply(GOOD, input_tokens=used - 100, output_tokens=100)


def test_the_share_that_counts_as_full() -> None:
    def completion(i: int | None, o: int | None) -> Completion:
        return Completion("", None, "m", "m", None, i, o, 0, Decimal(0))

    # 95 % of 8192 is 7782.4: 7783 tokens in all is full, 7782 is not.
    assert context_full(completion(7683, 100), WINDOW)
    assert not context_full(completion(7682, 100), WINDOW)
    assert not context_full(completion(None, 9000), WINDOW)  # no prompt count: never flagged
    assert not context_full(completion(9000, 0), None)  # no window sent (Gemini): never


async def test_a_valid_reply_records_the_context_window_it_was_sent_with(
    parsed: Parsed,  # noqa: F811
    extract_with: Make,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await parsed()
    runner, _ = extract_with(Reply(GOOD))
    assert await _run(runner, doc_id) is Outcome.SUCCEEDED
    [row] = _extractions(admin_sql, doc_id)
    assert (row["outcome"], row["context_tokens"], row["output"]) == ("valid", WINDOW, RECEIPT)


async def test_no_window_sent_is_recorded_as_null(
    parsed: Parsed,  # noqa: F811
    extract_with: Make,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await parsed()
    runner, _ = extract_with(Reply(GOOD, input_tokens=50_000), context_tokens=None)
    assert await _run(runner, doc_id) is Outcome.SUCCEEDED
    [row] = _extractions(admin_sql, doc_id)
    assert (row["outcome"], row["context_tokens"]) == ("valid", None)


async def test_a_reply_at_the_context_window_is_not_used_and_goes_dead_without_a_repair(
    parsed: Parsed,  # noqa: F811
    extract_with: Make,
    admin_sql: psycopg.Connection,
) -> None:
    """Negative: even a schema-valid receipt from a reply that filled the window is dropped (the
    prompt may have been cut), and no repair is tried."""
    doc_id = await parsed()
    runner, provider = extract_with(_full(), Reply(GOOD))
    with pytest.raises(ContextLimit):
        await _run(runner, doc_id)
    assert len(provider.requests) == 1
    [row] = _extractions(admin_sql, doc_id)
    assert (row["outcome"], row["error_class"], row["output"]) == ("invalid", "ContextLimit", None)
    assert row["context_tokens"] == WINDOW
    assert _doc(admin_sql, doc_id) == ("parsed", "dead", "extract", 1)
    stage = admin_sql.execute(
        "SELECT outcome, error_class FROM stage_runs WHERE document_id = %s AND stage = 'extract'",
        (doc_id,),
    ).fetchall()
    assert stage == [("dead", "ContextLimit")]


async def test_an_invalid_reply_cut_by_the_output_limit_is_output_limit_not_schema(
    parsed: Parsed,  # noqa: F811
    extract_with: Make,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await parsed()
    cut = Reply(json.dumps(RECEIPT)[:40], finish_reason="length")
    runner, provider = extract_with(cut, Reply('{"total": 7}'))
    with pytest.raises(OutputLimit):
        await _run(runner, doc_id)
    assert len(provider.requests) == 2  # the repair is still tried
    rows = _extractions(admin_sql, doc_id)
    assert [(r["outcome"], r["error_class"]) for r in rows] == [
        ("invalid", "OutputLimit"),
        ("invalid", "SchemaValidation"),
    ]
    assert _doc(admin_sql, doc_id) == ("parsed", "dead", "extract", 1)


async def test_a_cut_reply_whose_repair_is_valid_moves_on(
    parsed: Parsed,  # noqa: F811
    extract_with: Make,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await parsed()
    runner, _ = extract_with(Reply("{", finish_reason="MAX_TOKENS"), Reply(GOOD))
    assert await _run(runner, doc_id) is Outcome.SUCCEEDED
    rows = _extractions(admin_sql, doc_id)
    assert [(r["outcome"], r["error_class"]) for r in rows] == [
        ("invalid", "OutputLimit"),
        ("valid", None),
    ]


async def test_a_reply_invalid_twice_without_a_cut_is_still_a_schema_failure(
    parsed: Parsed,  # noqa: F811
    extract_with: Make,
) -> None:
    doc_id = await parsed()
    runner, _ = extract_with(Reply("not json"), Reply('{"total": 7}'))
    with pytest.raises(PermanentError, match="failed the schema twice") as raised:
        await _run(runner, doc_id)
    assert not isinstance(raised.value, OutputLimit | ContextLimit)
