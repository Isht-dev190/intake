"""The validate stage (1.6; D36) end to end against real Postgres and the object store: a
document is parsed (scripted parser) and extracted (scripted provider) through the real stages,
then validated with the real rules."""

import json
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import psycopg
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from intake_api.blobstore import ARTEFACTS, BlobCorruptError, S3BlobStore, sha256_hex
from intake_api.queue import JobInfo, PermanentError
from intake_api.rules import RULES_VERSION, check
from intake_api.schema import validation_results
from intake_api.stages import Outcome, StageRunner
from intake_api.tenancy import tenant_session
from intake_api.validate import ValidateStage
from intake_schemas.receipt import Receipt
from tests.conftest import TENANT_A, TENANT_B, ClientFor, SessionsFor, api_settings
from tests.test_extract import (  # noqa: F401 (fixtures)
    GOOD,
    RECEIPT,
    ExtractRunner,
    Parsed,
    extract_for,
    parsed,
)
from tests.test_parse import NewUpload, new_upload, runner_for  # noqa: F401 (fixtures)
from tests.test_queue import NO_WAIT, _doc, _jobs, _runs

pytestmark = pytest.mark.anyio

# Every value in RECEIPT is printed here, and the item price adds up to the total.
GROUNDED = "CORNER CAFE\nFLAT WHITE 1 4.50\nTOTAL 4.50\nTHANK YOU"

Extracted = Callable[..., Awaitable[UUID]]


@pytest.fixture
def extracted(parsed: Parsed, extract_for: ExtractRunner) -> Extracted:  # noqa: F811
    """A document through the real parse and extract stages: at `extracted`."""

    async def make(text: str | None = None, reply: str = GOOD) -> UUID:
        doc_id = await parsed(text)
        runner, _ = extract_for(reply)
        assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
        return doc_id

    return make


@pytest.fixture
def validator(sessions_for: SessionsFor, store_for: Callable[[str], S3BlobStore]) -> StageRunner:
    sessions = sessions_for("validate")
    return StageRunner(
        "validate", ValidateStage(store_for("validate"), sessions), sessions, NO_WAIT
    )


def _results(admin: psycopg.Connection, doc_id: UUID) -> list[dict[str, Any]]:
    cur = admin.execute(
        "SELECT v.*, e.parse_artefact_id AS cited_artefact_id, s.stage AS run_stage"
        " FROM validation_results v"
        " JOIN extraction_runs e ON e.id = v.extraction_run_id"
        " LEFT JOIN stage_runs s ON s.id = v.stage_run_id"
        " WHERE v.document_id = %s ORDER BY v.created_at",
        (doc_id,),
    )
    names = [c.name for c in cur.description or []]
    return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


def _valid_extraction(admin: psycopg.Connection, doc_id: UUID) -> tuple[UUID, UUID]:
    row = admin.execute(
        "SELECT id, parse_artefact_id FROM extraction_runs"
        " WHERE document_id = %s AND outcome = 'valid'",
        (doc_id,),
    ).fetchone()
    assert row is not None
    return row[0], row[1]


async def _run(runner: StageRunner, doc_id: UUID, generation: int = 1) -> Outcome:
    return await runner.run(JobInfo(None, 1), TENANT_A, doc_id, generation)


# -- decisions ----------------------------------------------------------------------------


async def test_a_grounded_receipt_that_adds_up_is_accepted(
    extracted: Extracted, validator: StageRunner, admin_sql: psycopg.Connection
) -> None:
    doc_id = await extracted(GROUNDED)
    assert await _run(validator, doc_id) is Outcome.SUCCEEDED

    assert _doc(admin_sql, doc_id) == ("accepted", "ok", None, 1)
    # The accepted document's deliver job is queued in the same commit (ADR 0018: the outbox).
    assert [j[0] for j in _jobs(admin_sql, doc_id)] == ["parse", "extract", "validate", "deliver"]
    [row] = _results(admin_sql, doc_id)
    extraction_id, artefact_id = _valid_extraction(admin_sql, doc_id)
    assert (row["decision"], row["rules_version"], row["generation"]) == (
        "accepted",
        RULES_VERSION,
        1,
    )
    assert row["extraction_run_id"] == extraction_id
    assert row["parse_artefact_id"] == artefact_id == row["cited_artefact_id"]
    assert row["run_stage"] == "validate"  # cites this attempt's stage run
    assert row["verdict"] == check(Receipt.model_validate(RECEIPT), GROUNDED).as_json()
    assert set(row["verdict"]["fields"].values()) <= {"trusted", "absent"}


async def test_a_total_not_in_the_text_goes_to_needs_review_without_logging_values(
    extracted: Extracted,
    validator: StageRunner,
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    doc_id = await extracted()  # the default parse text never prints 4.50
    caplog.set_level("INFO")
    assert await _run(validator, doc_id) is Outcome.SUCCEEDED

    assert _doc(admin_sql, doc_id) == ("needs_review", "ok", None, 1)
    [row] = _results(admin_sql, doc_id)
    assert row["decision"] == "needs_review"
    assert row["verdict"]["fields"]["total"] == "untrusted"
    failed = {
        (r["rule"], tuple(r["fields"])) for r in row["verdict"]["rules"] if r["status"] == "fail"
    }
    assert ("grounded", ("total",)) in failed
    assert "validated: needs_review" in caplog.text and "grounded" in caplog.text
    assert "4.50" not in caplog.text and "FLAT WHITE" not in caplog.text


async def test_a_reprocess_from_parsed_validates_the_new_generations_extraction(
    extracted: Extracted,
    extract_for: ExtractRunner,  # noqa: F811
    validator: StageRunner,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    """Reprocess raises the generation to 2 and extract records its run at 2; validate reads
    that one, against the parse output still at generation 1. A stale generation-1 job is
    superseded and stores nothing."""
    doc_id = await extracted()
    assert await _run(validator, doc_id) is Outcome.SUCCEEDED
    assert _doc(admin_sql, doc_id)[0] == "needs_review"
    async with client_for(api_settings()) as client:
        response = await client.post(
            f"/documents/{doc_id}/reprocess", json={"from_position": "parsed", "generation": 1}
        )
        assert response.status_code == 200, response.text
    grounded = {**RECEIPT, "line_items": [], "total": "1.00"}  # "TOTAL 1.00" is in the text
    runner, _ = extract_for(json.dumps(grounded))
    assert await _run(runner, doc_id, 2) is Outcome.SUCCEEDED

    assert await _run(validator, doc_id, 1) is Outcome.SUPERSEDED
    assert await _run(validator, doc_id, 2) is Outcome.SUCCEEDED
    assert _doc(admin_sql, doc_id) == ("accepted", "ok", None, 2)
    first, second = _results(admin_sql, doc_id)
    assert (first["generation"], first["decision"]) == (1, "needs_review")
    assert (second["generation"], second["decision"]) == (2, "accepted")
    assert second["extraction_run_id"] != first["extraction_run_id"]
    assert second["parse_artefact_id"] == first["parse_artefact_id"]  # the parse at gen 1


# -- failures -----------------------------------------------------------------------------


async def test_no_valid_extraction_goes_dead(
    extracted: Extracted, validator: StageRunner, admin_sql: psycopg.Connection
) -> None:
    doc_id = await extracted(GROUNDED)
    admin_sql.execute(
        "UPDATE extraction_runs SET outcome = 'invalid', output = NULL,"
        " error_class = 'SchemaValidation' WHERE document_id = %s",
        (doc_id,),
    )
    with pytest.raises(PermanentError, match="no valid extraction"):
        await _run(validator, doc_id)
    assert _doc(admin_sql, doc_id) == ("extracted", "dead", "validate", 1)
    assert _results(admin_sql, doc_id) == []
    assert (1, "validate", 1, "dead", "PermanentError") in _runs(admin_sql, doc_id)


async def test_a_tampered_parse_artefact_goes_dead(
    extracted: Extracted,
    validator: StageRunner,
    store_for: Callable[[str], S3BlobStore],
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await extracted(GROUNDED)
    _, artefact_id = _valid_extraction(admin_sql, doc_id)
    fake = "0" * 64
    # A recorded hash other than the key's is refused by the database (migration 0018)...
    with pytest.raises(psycopg.errors.CheckViolation, match="artefacts_object_key_check"):
        admin_sql.execute("UPDATE artefacts SET sha256 = %s WHERE id = %s", (fake, artefact_id))
    # ...so a tampered artefact is bytes that don't match their key, which the store refuses.
    key = f"{TENANT_A}/{fake}"
    await store_for("parse_driver").put(ARTEFACTS, key, b"TOTAL 4.50", "text/plain")
    admin_sql.execute(
        "UPDATE artefacts SET object_key = %s, sha256 = %s WHERE id = %s", (key, fake, artefact_id)
    )
    with pytest.raises(BlobCorruptError):  # permanent: the run is recorded dead
        await _run(validator, doc_id)
    assert _doc(admin_sql, doc_id) == ("extracted", "dead", "validate", 1)
    assert _results(admin_sql, doc_id) == []


async def test_parsed_text_that_is_not_utf8_goes_dead(
    extracted: Extracted,
    validator: StageRunner,
    store_for: Callable[[str], S3BlobStore],
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await extracted(GROUNDED)
    _, artefact_id = _valid_extraction(admin_sql, doc_id)
    data = b"TOTAL \xff\xfe 4.50"
    key = f"{TENANT_A}/{sha256_hex(data)}"
    await store_for("parse_driver").put(ARTEFACTS, key, data, "text/plain")
    admin_sql.execute(
        "UPDATE artefacts SET object_key = %s, sha256 = %s WHERE id = %s",
        (key, sha256_hex(data), artefact_id),
    )
    with pytest.raises(PermanentError, match="not UTF-8"):
        await _run(validator, doc_id)
    assert _doc(admin_sql, doc_id) == ("extracted", "dead", "validate", 1)


async def test_validate_refuses_a_document_that_is_not_at_extracted(
    parsed: Parsed,  # noqa: F811
    validator: StageRunner,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await parsed(GROUNDED)
    with pytest.raises(PermanentError):
        await _run(validator, doc_id)
    assert _doc(admin_sql, doc_id)[0] == "parsed"
    assert _results(admin_sql, doc_id) == []


# -- isolation and grants -----------------------------------------------------------------


async def test_the_verdict_is_readable_by_the_api_and_hidden_from_another_tenant(
    extracted: Extracted, validator: StageRunner, sessions_for: SessionsFor
) -> None:
    doc_id = await extracted(GROUNDED)
    await _run(validator, doc_id)
    api = sessions_for("api")
    query = select(validation_results.c.decision, validation_results.c.verdict).where(
        validation_results.c.document_id == doc_id
    )
    async with tenant_session(api, TENANT_A) as session, session.begin():
        [(decision, verdict)] = (await session.execute(query)).all()
    assert decision == "accepted" and verdict["version"] == RULES_VERSION
    async with tenant_session(api, TENANT_B) as session, session.begin():
        assert (await session.execute(query)).all() == []


@pytest.mark.parametrize(
    ("role", "statement"),
    [
        (
            "validate",
            "INSERT INTO extraction_runs (tenant_id, document_id, generation, provider,"
            " model_requested, input_mode, thinking, prompt_hash, schema_version,"
            " pipeline_version, outcome)"
            " VALUES (:tenant, :doc, 1, 'fake', 'm', 'text', false, :hash, 'v', 't', 'error')",
        ),
        ("validate", "UPDATE validation_results SET decision = 'accepted'"),
        ("validate", "DELETE FROM validation_results"),
        (
            "api",
            "INSERT INTO validation_results (tenant_id, document_id, generation,"
            " extraction_run_id, rules_version, decision, verdict)"
            " VALUES (:tenant, :doc, 1, :run, 'v', 'accepted', '{}')",
        ),
    ],
)
async def test_roles_cannot_write_what_they_only_read(
    role: str,
    statement: str,
    extracted: Extracted,
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await extracted(GROUNDED)
    run_id, _ = _valid_extraction(admin_sql, doc_id)
    params = {"tenant": TENANT_A, "doc": doc_id, "hash": "0" * 64, "run": run_id}
    with pytest.raises(DBAPIError, match="permission denied"):
        async with tenant_session(sessions_for(role), TENANT_A) as session, session.begin():
            await session.execute(text(statement), params)
