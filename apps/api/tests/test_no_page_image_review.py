"""A document whose extraction was to read the page images and had none always goes to review
(follow-up 976, ADR 0014's proposed note): the stored fact (`extraction_runs`:
`input_mode_requested`, migration 0041) decides, not the worker's log line (follow-up 1000). Real
Postgres and object store, scripted parser and providers: no model is called."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any
from uuid import UUID

import psycopg
import pytest

from intake_api import baseline, deliver
from intake_api.extract import ExtractMode, ExtractStage
from intake_api.providers import ProviderRouter, SpendGuard
from intake_api.rules import RULES_VERSION, check
from intake_api.stages import Outcome, StageRunner
from intake_api.validate import (
    MAYBE_NO_PAGE_IMAGE,
    NO_PAGE_IMAGE,
    NO_PAGE_IMAGE_RULE,
    unread_images,
    with_input_check,
)
from intake_schemas import events
from intake_schemas.receipt import Receipt
from tests.conftest import ClientFor, api_settings
from tests.test_extract import GOOD, RECEIPT, _extractions
from tests.test_extract_modes import (  # noqa: F401 (fixtures)
    MakeStage,
    _no_images,
    _provider,
    parsed_reply,
    stage_of,
)
from tests.test_parse import _reply, new_upload, runner_for  # noqa: F401 (fixtures)
from tests.test_queue import _doc, _jobs
from tests.test_validate import (  # noqa: F401 (fixture)
    GROUNDED,
    _results,
    _run,
    validator,
)

pytestmark = pytest.mark.anyio

ParsedReply = Callable[..., Any]
RULES_VERDICT = check(Receipt.model_validate(RECEIPT), GROUNDED)


def _no_spend() -> SpendGuard:
    async def spent() -> Decimal:
        return Decimal(0)

    return SpendGuard(per_run_cap_usd=Decimal(0), per_day_cap_usd=Decimal(0), spent_today=spent)


def _tasks(admin: psycopg.Connection, doc_id: UUID) -> list[tuple[int, str]]:
    return admin.execute(
        "SELECT generation, status FROM review_tasks WHERE document_id = %s ORDER BY generation",
        (doc_id,),
    ).fetchall()


async def _extracted(
    parsed_reply: ParsedReply,  # noqa: F811
    stage_of: MakeStage,  # noqa: F811
    body: dict[str, Any],
    mode: ExtractMode | None = None,
) -> UUID:
    doc_id: UUID = await parsed_reply(body)
    assert await _run(stage_of(_provider("ollama", GOOD), mode=mode), doc_id) is Outcome.SUCCEEDED
    return doc_id


@pytest.mark.parametrize("mode", [None, "hybrid"])
async def test_a_fallback_the_rules_would_accept_goes_to_review_and_says_why(
    parsed_reply: ParsedReply,  # noqa: F811
    stage_of: MakeStage,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
    mode: ExtractMode | None,
) -> None:
    assert RULES_VERDICT.decision == "accepted"  # the rules alone let it through
    doc_id = await _extracted(parsed_reply, stage_of, _no_images(GROUNDED), mode)
    [run] = _extractions(admin_sql, doc_id)
    assert (run["input_mode_requested"], run["input_mode"]) == ("hybrid", "text")

    assert await _run(validator, doc_id) is Outcome.SUCCEEDED
    assert _doc(admin_sql, doc_id) == ("needs_review", "ok", None, 1)
    assert "deliver" not in [job[0] for job in _jobs(admin_sql, doc_id)]
    assert _tasks(admin_sql, doc_id) == [(1, "open")]
    [row] = _results(admin_sql, doc_id)
    assert (row["decision"], row["rules_version"]) == ("needs_review", RULES_VERSION)
    first, *rest = row["verdict"]["rules"]
    assert first == {
        "rule": NO_PAGE_IMAGE_RULE,
        "status": "fail",
        "fields": [],
        "detail": NO_PAGE_IMAGE,
    }
    # The rest is the rules' own verdict, field states included.
    assert rest == RULES_VERDICT.as_json()["rules"]
    assert row["verdict"]["fields"] == RULES_VERDICT.fields

    async with client_for(api_settings()) as client:
        result = (await client.get(f"/documents/{doc_id}/result")).json()
    assert result["extraction"]["input_mode_requested"] == "hybrid"
    assert result["validation"]["verdict"]["rules"][0]["detail"] == NO_PAGE_IMAGE


async def test_a_configured_text_run_is_not_touched(
    parsed_reply: ParsedReply,  # noqa: F811
    stage_of: MakeStage,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """Negative: text was asked for, so the same document without page images is accepted, with
    exactly the rules' verdict."""
    doc_id = await _extracted(parsed_reply, stage_of, _no_images(GROUNDED), "text")
    [run] = _extractions(admin_sql, doc_id)
    assert (run["input_mode_requested"], run["input_mode"]) == ("text", "text")
    assert await _run(validator, doc_id) is Outcome.SUCCEEDED
    assert _doc(admin_sql, doc_id)[0] == "accepted"
    [row] = _results(admin_sql, doc_id)
    assert row["verdict"] == RULES_VERDICT.as_json()


async def test_a_hybrid_run_with_its_images_is_not_touched(
    parsed_reply: ParsedReply,  # noqa: F811
    stage_of: MakeStage,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await _extracted(parsed_reply, stage_of, {**_reply(), "text": GROUNDED})
    [run] = _extractions(admin_sql, doc_id)
    assert (run["input_mode_requested"], run["input_mode"]) == ("hybrid", "hybrid")
    assert await _run(validator, doc_id) is Outcome.SUCCEEDED
    assert _doc(admin_sql, doc_id)[0] == "accepted"


@pytest.mark.parametrize("images", [False, True])
async def test_a_row_without_the_fact_goes_to_review_only_if_it_may_be_a_fallback(
    parsed_reply: ParsedReply,  # noqa: F811
    stage_of: MakeStage,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    admin_sql: psycopg.Connection,
    images: bool,
) -> None:
    """A row from before migration 0041, or from an extract worker not yet restarted after it:
    with page images stored it can't be a fallback, without them it may be."""
    body = {**_reply(), "text": GROUNDED} if images else _no_images(GROUNDED)
    doc_id = await _extracted(parsed_reply, stage_of, body, "text")
    admin_sql.execute(
        "UPDATE extraction_runs SET input_mode_requested = NULL WHERE document_id = %s", (doc_id,)
    )
    assert await _run(validator, doc_id) is Outcome.SUCCEEDED
    [row] = _results(admin_sql, doc_id)
    if images:
        assert row["verdict"] == RULES_VERDICT.as_json()
    else:
        assert row["decision"] == "needs_review"
        assert row["verdict"]["rules"][0]["detail"] == MAYBE_NO_PAGE_IMAGE


async def test_a_reprocess_is_judged_by_its_own_extraction(
    parsed_reply: ParsedReply,  # noqa: F811
    stage_of: MakeStage,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    """Extracted again from the same parse, a fallback is a fallback again (a new review task, the
    old one superseded); extracted again by a worker configured for text, it is not one."""
    doc_id = await _extracted(parsed_reply, stage_of, _no_images(GROUNDED))
    assert await _run(validator, doc_id) is Outcome.SUCCEEDED
    modes: list[ExtractMode | None] = [None, "text"]
    for generation, mode in enumerate(modes, start=2):
        async with client_for(api_settings()) as client:
            response = await client.post(
                f"/documents/{doc_id}/reprocess",
                json={"from_position": "parsed", "generation": generation - 1},
            )
            assert response.status_code == 200, response.text
        runner = stage_of(_provider("ollama", GOOD), mode=mode)
        assert await _run(runner, doc_id, generation) is Outcome.SUCCEEDED
        assert await _run(validator, doc_id, generation) is Outcome.SUCCEEDED
    assert [r["decision"] for r in _results(admin_sql, doc_id)] == [
        "needs_review",
        "needs_review",
        "accepted",
    ]
    assert _tasks(admin_sql, doc_id) == [(1, "superseded"), (2, "superseded")]


async def test_the_rules_baseline_reads_text_by_design(
    parsed_reply: ParsedReply,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    sessions_for: Any,
    store_for: Any,
    admin_sql: psycopg.Connection,
) -> None:
    """Negative: the rules baseline never reads a page image, so it asks for text; its verdict
    has no such result, also on a row from before the column."""
    doc_id = await parsed_reply(_no_images(GROUNDED))
    sessions = sessions_for("extract")
    stage = ExtractStage(
        store_for("extract"), ProviderRouter([]), _no_spend(), sessions, mode="rules"
    )
    assert await _run(StageRunner("extract", stage, sessions), doc_id) is Outcome.SUCCEEDED
    [run] = _extractions(admin_sql, doc_id)
    assert (run["provider"], run["input_mode_requested"]) == (baseline.PROVIDER_NAME, "text")
    admin_sql.execute(
        "UPDATE extraction_runs SET input_mode_requested = NULL WHERE document_id = %s", (doc_id,)
    )
    assert await _run(validator, doc_id) is Outcome.SUCCEEDED
    [row] = _results(admin_sql, doc_id)
    assert NO_PAGE_IMAGE_RULE not in {r["rule"] for r in row["verdict"]["rules"]}


@pytest.mark.parametrize(
    ("provider", "used", "requested", "page_images", "expected"),
    [
        ("ollama", "text", "hybrid", True, NO_PAGE_IMAGE),  # the record decides, not the artefacts
        ("ollama", "text", "text", False, None),
        ("ollama", "hybrid", "hybrid", True, None),
        ("ollama", "image", "image", True, None),
        ("ollama", "text", None, False, MAYBE_NO_PAGE_IMAGE),
        ("ollama", "text", None, True, None),
        ("ollama", "hybrid", None, False, None),
        (baseline.PROVIDER_NAME, "text", None, False, None),
    ],
)
def test_when_the_page_images_were_not_read(
    provider: str, used: str, requested: str | None, page_images: bool, expected: str | None
) -> None:
    assert unread_images(provider, used, requested, page_images=page_images) == expected


def test_the_check_never_turns_a_review_into_an_acceptance() -> None:
    rejected = check(Receipt.model_validate(RECEIPT), "nothing of it is printed here")
    assert rejected.decision == "needs_review"
    assert with_input_check(rejected, None) is rejected
    assert with_input_check(rejected, NO_PAGE_IMAGE).decision == "needs_review"


def test_the_output_contract_takes_the_result() -> None:
    """Once approved it is delivered: the event's flags carry the failed check by name, without
    its free text."""
    verdict = with_input_check(RULES_VERDICT, NO_PAGE_IMAGE)
    flags = deliver._flags(verdict.version, verdict.decision, verdict.as_json())
    first = events.Validation.model_validate(flags).rules[0]
    assert (first.rule, first.status, first.fields) == (NO_PAGE_IMAGE_RULE, "fail", [])


@pytest.mark.parametrize(
    ("used", "requested"), [("image", "hybrid"), ("text", "image"), ("hybrid", "text")]
)
async def test_the_database_refuses_any_other_difference(
    parsed_reply: ParsedReply,  # noqa: F811
    stage_of: MakeStage,  # noqa: F811
    admin_sql: psycopg.Connection,
    used: str,
    requested: str,
) -> None:
    """Negative: text in place of hybrid is the one fallback there is."""
    doc_id = await _extracted(parsed_reply, stage_of, _reply())
    with pytest.raises(psycopg.errors.CheckViolation):
        admin_sql.execute(
            "UPDATE extraction_runs SET input_mode = %s, input_mode_requested = %s"
            " WHERE document_id = %s",
            (used, requested, doc_id),
        )
