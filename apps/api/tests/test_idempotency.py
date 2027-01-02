"""S2 2.2 idempotency (ADR 0012, ADR 0015): every stage is safe to run twice, enqueue is keyed by
stage, document and generation, and uploads of the same bytes share one object. Real Postgres,
real object store, real stages with a scripted parser and provider."""

import asyncio
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from psycopg import sql
from sqlalchemy import insert

from intake_api.blobstore import UPLOADS, S3BlobStore
from intake_api.queue import JobInfo, enqueue
from intake_api.schema import documents
from intake_api.stages import Outcome, StageJob, StageResult, StageRunner
from intake_api.tenancy import tenant_session
from intake_api.validate import ValidateStage
from tests.conftest import TENANT_A, ClientFor, SessionsFor, api_settings
from tests.test_extract import GOOD, ExtractRunner, extract_for, parsed  # noqa: F401 (fixtures)
from tests.test_parse import (  # noqa: F401 (fixtures)
    FakeParser,
    NewUpload,
    _ok,
    _reply,
    new_upload,
    runner_for,
)
from tests.test_queue import NO_WAIT, _doc, _doc_values, _jobs, _runs
from tests.test_validate import GROUNDED, Extracted, extracted, validator  # noqa: F401 (fixtures)

pytestmark = pytest.mark.anyio


_LIVE_ROWS = sql.SQL(
    "SELECT count(*) FROM {} t JOIN stage_runs s ON s.id = t.stage_run_id"
    " WHERE t.document_id = %s AND s.outcome = 'succeeded'"
)
_ALL_ROWS = sql.SQL("SELECT count(*) FROM {} WHERE document_id = %s")


def count_rows(admin: psycopg.Connection, table: str, doc_id: UUID, *, live: bool = False) -> int:
    """The document's rows in `table`; `live`: only those whose stage run succeeded, the rows a
    stage writes during its work that readers count (`results.load_result`, `review._LIVE`,
    `deliver`)."""
    query = (_LIVE_ROWS if live else _ALL_ROWS).format(sql.Identifier(table))
    row = admin.execute(query, (doc_id,)).fetchone()
    assert row is not None
    return int(row[0])


def _rows(admin: psycopg.Connection, doc_id: UUID) -> dict[str, Any]:
    """Everything a stage run can write for a document, counted, plus its state and jobs."""
    tables = ("artefacts", "stage_runs", "extraction_runs", "validation_results", "review_tasks")
    return {
        **{table: count_rows(admin, table, doc_id) for table in tables},
        "document": _doc(admin, doc_id),
        "jobs": [(j[0], j[4]["generation"]) for j in _jobs(admin, doc_id)],
    }


# -- uploads ------------------------------------------------------------------------------


async def test_concurrent_uploads_of_the_same_bytes_are_documents_on_one_object(
    client: httpx.AsyncClient,
    admin_sql: psycopg.Connection,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    """Uploads are not deduplicated into one document (no spec asks for it; the importer does,
    for datasets): each upload is its own document with its own parse job. The object store is
    content-addressed per tenant, so concurrent puts of the same bytes land on one object."""
    data = b"\x89PNG\r\n\x1a\n" + uuid4().bytes
    responses = await asyncio.gather(
        *(client.post("/documents", files={"file": ("r.png", data, "image/png")}) for _ in range(5))
    )
    assert [r.status_code for r in responses] == [201] * 5, [r.text for r in responses]
    ids = [UUID(r.json()["id"]) for r in responses]
    assert len(set(ids)) == 5
    keys = admin_sql.execute(
        "SELECT DISTINCT object_key, sha256 FROM documents WHERE id = ANY(%s)", (ids,)
    ).fetchall()
    assert len(keys) == 1
    assert await store_for("parse_driver").get(UPLOADS, keys[0][0]) == data
    for doc_id in ids:
        assert [(j[0], j[2]) for j in _jobs(admin_sql, doc_id)] == [("parse", "todo")]


# -- enqueue ------------------------------------------------------------------------------


@pytest.mark.parametrize("first_commits", [True, False], ids=["commit", "rollback"])
async def test_concurrent_enqueues_of_one_stage_job_create_it_once(
    sessions_for: SessionsFor, admin_sql: psycopg.Connection, first_commits: bool
) -> None:
    """The queueing lock (stage:document:generation) is the idempotency key. A second enqueue
    racing the first waits for it: if the first commits, the second is a no-op (None); if the
    first rolls back, the second creates the job. Never two waiting jobs, never none."""
    first, second = sessions_for("api"), sessions_for("api")
    async with tenant_session(first, TENANT_A) as session, session.begin():
        doc_id: UUID = (
            await session.execute(
                insert(documents).values(**_doc_values(TENANT_A)).returning(documents.c.id)
            )
        ).scalar_one()

    async def enqueue_in(factory: Any) -> int | None:
        async with tenant_session(factory, TENANT_A) as session, session.begin():
            return await enqueue(session, "parse", doc_id, 1)

    async with tenant_session(first, TENANT_A) as session:
        await session.begin()
        assert await enqueue(session, "parse", doc_id, 1) is not None
        racing = asyncio.create_task(enqueue_in(second))
        await asyncio.sleep(0.5)
        assert not racing.done()  # blocked on the first transaction's queueing lock
        if first_commits:
            await session.commit()
        else:
            await session.rollback()
    created = await asyncio.wait_for(racing, timeout=10)
    assert (created is None) is first_commits
    assert [(j[0], j[2]) for j in _jobs(admin_sql, doc_id)] == [("parse", "todo")]

    # A new generation is a new key: its job is created alongside.
    admin_sql.execute("UPDATE documents SET generation = 2 WHERE id = %s", (doc_id,))
    async with tenant_session(first, TENANT_A) as session, session.begin():
        assert await enqueue(session, "parse", doc_id, 2) is not None
        assert await enqueue(session, "parse", doc_id, 2) is None
    assert [j[4]["generation"] for j in _jobs(admin_sql, doc_id)] == [1, 2]


# -- stage jobs delivered more than once ----------------------------------------------------


async def test_every_real_stage_run_again_after_success_stores_nothing_and_calls_nothing(
    new_upload: NewUpload,  # noqa: F811
    runner_for: Callable[[FakeParser], StageRunner],  # noqa: F811
    extract_for: ExtractRunner,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """At-least-once delivery: a stage job re-run after its success (a redelivery, a sweeper
    requeue, a stalled retry of a job that had committed) is a duplicate. It writes no stage
    run, artefact, extraction or verdict, enqueues nothing, and never calls the parser or the
    model again; nor does any earlier stage re-run once the document has moved on."""
    body = _reply()
    body["text"] = GROUNDED
    doc_id, _ = await new_upload()
    parser = FakeParser(_ok(body))
    parse = runner_for(parser)
    extract, provider = extract_for(GOOD)

    def calls() -> tuple[int, int]:
        return len(parser.requests), len(provider.requests)

    async def run(runner: StageRunner, attempt: int = 1) -> Outcome:
        return await runner.run(JobInfo(None, attempt), TENANT_A, doc_id, 1)

    chain = [parse, extract, validator]
    for done, runner in enumerate(chain, start=1):
        assert await run(runner) is Outcome.SUCCEEDED
        before = _rows(admin_sql, doc_id)
        made = calls()
        for again in chain[:done]:  # this stage and every one before it
            assert await run(again, attempt=2) is Outcome.DUPLICATE
        assert _rows(admin_sql, doc_id) == before
        assert calls() == made  # no parser or model call

    final = _rows(admin_sql, doc_id)
    assert final["document"] == ("accepted", "ok", None, 1)
    assert final["jobs"] == [("parse", 1), ("extract", 1), ("validate", 1), ("deliver", 1)]
    assert (final["stage_runs"], final["extraction_runs"], final["validation_results"]) == (3, 1, 1)
    assert (parser.paths, len(provider.requests)) == (["/ready", "/parse"], 1)


async def test_a_superseded_validate_run_leaves_no_live_verdict_or_review_task(
    extracted: Extracted,  # noqa: F811
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    """Validate writes its verdict and review task during its work. If the document is
    reprocessed meanwhile, the run ends superseded: those rows stay (they are history) but
    nothing reads them, and the old generation's verdict never shows."""
    doc_id = await extracted()  # the default parse text never prints the total: needs_review
    sessions = sessions_for("validate")
    real = ValidateStage(store_for("validate"), sessions)

    async def overtaken(job: StageJob) -> StageResult:
        result = await real(job)
        async with client_for(api_settings()) as client:
            response = await client.post(
                f"/documents/{doc_id}/reprocess",
                json={"from_position": "parsed", "generation": 1},
            )
            assert response.status_code == 200, response.text
        return result

    runner = StageRunner("validate", overtaken, sessions, NO_WAIT)
    assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUPERSEDED
    assert _doc(admin_sql, doc_id) == ("parsed", "ok", None, 2)
    assert (1, "validate", 1, "superseded", None) in _runs(admin_sql, doc_id)
    rows = _rows(admin_sql, doc_id)
    assert (rows["validation_results"], rows["review_tasks"]) == (1, 1)
    assert count_rows(admin_sql, "validation_results", doc_id, live=True) == 0
    assert count_rows(admin_sql, "review_tasks", doc_id, live=True) == 0
    assert rows["jobs"][-1] == ("extract", 2)  # the new generation re-extracts; no deliver job
    async with client_for(api_settings()) as client:
        result = (await client.get(f"/documents/{doc_id}/result")).json()
    assert (result["generation"], result["validation"]) == (2, None)
