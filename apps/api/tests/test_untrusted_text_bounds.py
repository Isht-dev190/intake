"""Untrusted text at the pipeline's edges (audit of 2026-12-26): characters Postgres can't store
are refused at the schema boundary, validation errors never chain document text into logged
tracebacks, database errors never carry their bound values, and validate grounds a text-mode
extraction only in the text it read. No real model is called."""

import json
import traceback
from typing import Any

import psycopg
import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from intake_api import baseline, extract, validate
from intake_api.db import create_engine
from intake_api.parse import MAX_TEXT_CHARS, _check
from intake_api.queue import JobInfo, PermanentError
from intake_api.stages import Outcome, StageRunner
from intake_schemas.receipt import LineItem, Receipt
from tests.conftest import TENANT_A, ClientFor, Db, api_settings
from tests.test_extract import (  # noqa: F401 (fixtures)
    GOOD,
    RECEIPT,
    ExtractRunner,
    Parsed,
    _extractions,
    extract_for,
    parsed,
)
from tests.test_parse import _reply, new_upload, runner_for  # noqa: F401 (fixtures)
from tests.test_queue import _doc
from tests.test_validate import (  # noqa: F401 (fixtures)
    Extracted,
    _results,
    _run,
    extracted,
    validator,
)

MARKER = "SECRET-MERCHANT-7731"


def _printed(exc: BaseException) -> str:
    return "".join(traceback.format_exception(exc))


# -- characters Postgres can't store --------------------------------------------------------


@pytest.mark.parametrize("value", ["NASI\x00GORENG", "\ud800", "4.50\udfff", "\x00"])
def test_a_value_postgres_cannot_store_is_refused_by_the_schema(value: str) -> None:
    with pytest.raises(ValidationError):
        LineItem(name=value)
    with pytest.raises(ValidationError):
        Receipt.model_validate({"total": value})


def test_ordinary_text_and_blanks_still_pass() -> None:
    assert Receipt.model_validate({"total": "Rp 25.000", "tax": "  "}).tax is None
    assert LineItem(name="NASI GORENG \u00d7 2").name == "NASI GORENG \u00d7 2"


async def test_a_model_reply_with_a_nul_is_recorded_invalid_not_lost(
    parsed: Parsed,  # noqa: F811
    extract_for: ExtractRunner,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """Before the fix the reply validated, and the `valid` insert (jsonb) failed after the call
    returned: no `extraction_runs` row, so neither provenance nor the day's spend saw it."""
    doc_id = await parsed()
    nul = json.dumps({**RECEIPT, "total": "4.\u000050"})
    runner, fake = extract_for(nul, GOOD)
    assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    rows = _extractions(admin_sql, doc_id)
    assert [(r["outcome"], r["error_class"]) for r in rows] == [
        ("invalid", "SchemaValidation"),
        ("valid", None),
    ]
    assert len(fake.requests) == 2  # every call made has its row


async def test_a_review_edit_with_a_nul_or_lone_surrogate_is_a_422(
    extracted: Extracted,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    admin_sql.execute(
        "UPDATE review_tasks SET status = 'rejected', decided_by = 'test-setup',"
        " decided_at = now(), reason = 'closed before a review test' WHERE status = 'open'"
    )
    doc_id = await extracted()  # the default parse text never prints 4.50: needs review
    await _run(validator, doc_id)
    async with client_for(api_settings()) as client:
        claimed = await client.post("/review/next", json={"reviewer": "rev-a"})
        task = claimed.json()["task"]
        assert task is not None and task["task"]["document_id"] == str(doc_id)
        for bad in ('"4.\\u000050"', '"\\ud800"'):
            body = (
                '{"generation": 1, "reviewer": "rev-a", "edits": [{"path": "total", "value": '
                + bad
                + "}]}"
            )
            response = await client.post(
                f"/review/tasks/{task['task']['id']}/edit",
                content=body,
                headers={"content-type": "application/json"},
            )
            assert response.status_code == 422, response.text


def test_a_parser_name_with_a_nul_is_refused_before_anything_is_stored() -> None:
    body = _reply()
    body["parser"]["name"] = "docling\x00"
    with pytest.raises(PermanentError, match="failed validation"):
        _check(200, json.dumps(body).encode())


# -- nothing chained into logged tracebacks -----------------------------------------------


def test_a_too_long_parser_response_logs_no_part_of_its_text() -> None:
    body = _reply()
    body["text"] = MARKER + "x" * MAX_TEXT_CHARS + MARKER
    with pytest.raises(PermanentError, match="string_too_long") as caught:
        _check(200, json.dumps(body).encode())
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert MARKER not in _printed(caught.value)


def test_a_stored_extraction_that_fails_the_schema_logs_no_values() -> None:
    with pytest.raises(PermanentError, match="receipt schema") as caught:
        validate._stored_receipt({**RECEIPT, "total": [MARKER], MARKER: MARKER})
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert MARKER not in _printed(caught.value)


async def test_a_database_error_carries_no_bound_values(db: Db) -> None:
    engine = create_engine(db.url("api"))
    try:
        async with engine.connect() as conn:
            with pytest.raises(DBAPIError) as caught:
                await conn.execute(
                    text("SELECT CAST(:v AS text) FROM no_such_table_for_this_test"),
                    {"v": MARKER},
                )
    finally:
        await engine.dispose()
    assert "no_such_table_for_this_test" in str(caught.value)  # the statement is still named
    assert MARKER not in str(caught.value)
    assert MARKER not in _printed(caught.value)


# -- grounding in what the extraction read -------------------------------------------------


def test_the_text_bound_is_the_models_and_the_baselines() -> None:
    assert extract.MAX_TEXT_CHARS == baseline.MAX_INPUT_CHARS


async def test_a_value_only_after_the_text_bound_is_not_trusted(
    extracted: Extracted,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """The model was sent the first `extract.MAX_TEXT_CHARS` characters; 4.50 is printed only
    after them. Before the fix the whole artefact was searched and the document accepted."""
    filler = "THANK YOU COME AGAIN\n" * (extract.MAX_TEXT_CHARS // 21 + 10)
    parse_text = "CORNER CAFE\nFLAT WHITE 1\n" + filler + "FLAT WHITE 1 4.50\nTOTAL 4.50\n"
    assert parse_text.index("4.50") > extract.MAX_TEXT_CHARS
    doc_id = await extracted(parse_text)
    assert await _run(validator, doc_id) is Outcome.SUCCEEDED
    assert _doc(admin_sql, doc_id)[0] == "needs_review"
    [row] = _results(admin_sql, doc_id)
    fields: dict[str, Any] = row["verdict"]["fields"]
    assert fields["total"] == "untrusted"


def test_image_and_hybrid_extractions_are_grounded_in_all_of_the_text() -> None:
    long = "A\n" * extract.MAX_TEXT_CHARS
    assert validate.grounding_text(long, "image") == long
    assert validate.grounding_text(long, "hybrid") == long
    assert len(validate.grounding_text(long, "text")) <= extract.MAX_TEXT_CHARS


def test_the_prompt_and_the_grounding_read_the_same_text_up_to_the_cut_line() -> None:
    """Review of 2026-12-26 (Low): the prompt was `text[:MAX_TEXT_CHARS]`, which can end inside
    a line, while validate grounds in the whole lines only. A value on the cut line was shown to
    the model yet could never be trusted. Both now read `baseline.bounded_text`."""
    head = "THANK YOU COME AGAIN\n" * (extract.MAX_TEXT_CHARS // 21)
    cut_line = "TOTAL 4.50 " + "." * 40  # starts inside the bound, ends after it
    parse_text = head + cut_line + "\nCASH 5.00\n"
    assert len(head) < extract.MAX_TEXT_CHARS < len(head) + len(cut_line)
    prompt = extract.build_prompt("text", parse_text)
    block = prompt[
        prompt.index("<document>\n") + len("<document>\n") : prompt.rindex("\n</document>")
    ]
    assert block == validate.grounding_text(parse_text, "text") == head[:-1]
    assert "TOTAL" not in block  # the model is not shown the value it could not be trusted on
    hybrid = extract.build_prompt("hybrid", parse_text)
    # The field rules name TOTAL lines, so look in the document block only.
    assert "TOTAL" not in hybrid[hybrid.index("<document>\n") :]
