"""The fence's log line says who closed the run (follow-up 80).

A run finds its stage run already closed in two cases: a newer run of the same job (or the
sweeper) closed it, or its own finishing commit went through and only the reply was lost, so the
error handler comes back to a run it closed itself. The two need different log lines: only the
first means the run was taken over.
"""

import asyncio
import logging
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy import insert
from sqlalchemy.exc import OperationalError

from intake_api.queue import JobInfo, RetryPolicy, enqueue
from intake_api.schema import documents
from intake_api.stages import NewArtefact, Outcome, StageJob, StageResult, StageRunner
from intake_api.tenancy import tenant_session
from tests.conftest import TENANT_A, SessionsFor

NO_WAIT = RetryPolicy(max_attempts=3, base_s=0, cap_s=0)
OWN_COMMIT = "closed by its own earlier commit"
TAKEN_OVER = "closed by another run"


async def _new_doc(sessions_for: SessionsFor) -> UUID:
    digest = uuid4().hex * 2
    async with tenant_session(sessions_for("api"), TENANT_A) as session, session.begin():
        doc_id: UUID = (
            await session.execute(
                insert(documents)
                .values(
                    tenant_id=TENANT_A,
                    source="upload",
                    filename="r.png",
                    content_type="image/png",
                    size_bytes=10,
                    sha256=digest,
                    object_key=f"{TENANT_A}/{digest}",
                )
                .returning(documents.c.id)
            )
        ).scalar_one()
        await enqueue(session, "parse", doc_id, 1)
    return doc_id


async def _parsed(job: StageJob) -> StageResult:
    digest = uuid4().hex * 2
    key = f"{job.document.tenant_id}/{digest}"
    return StageResult("parsed", [NewArtefact("parsed_text", "test-parser", key, digest, 5)])


def _fence_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "intake_api.stages" and "writing nothing" in r.getMessage()
    ]


def _runs(admin: psycopg.Connection, doc_id: UUID) -> list[tuple[Any, ...]]:
    return admin.execute(
        "SELECT attempt, outcome, error_class FROM stage_runs WHERE document_id = %s"
        " ORDER BY attempt",
        (doc_id,),
    ).fetchall()


async def test_a_lost_commit_reply_is_logged_as_the_runs_own_close(
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc_id = await _new_doc(sessions_for)
    runner = StageRunner("parse", _parsed, sessions_for("parse_driver"), NO_WAIT)
    finish = runner._finish

    async def finish_then_lose_the_reply(job: StageJob, run_id: UUID, result: StageResult) -> Any:
        await finish(job, run_id, result)  # committed
        raise OperationalError("COMMIT", {}, ConnectionError("server closed the connection"))

    monkeypatch.setattr(runner, "_finish", finish_then_lose_the_reply)
    caplog.set_level(logging.WARNING, logger="intake_api.stages")

    assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.FENCED
    lines = _fence_lines(caplog)
    assert len(lines) == 1
    assert OWN_COMMIT in lines[0] and "outcome succeeded" in lines[0]
    assert TAKEN_OVER not in lines[0]
    # The commit stands; the error handler wrote nothing over it.
    assert _runs(admin_sql, doc_id) == [(1, "succeeded", None)]
    assert admin_sql.execute(
        "SELECT position, stage_status FROM documents WHERE id = %s", (doc_id,)
    ).fetchone() == ("parsed", "ok")


async def test_a_run_taken_over_by_a_newer_run_says_so(
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    doc_id = await _new_doc(sessions_for)
    started, release = asyncio.Event(), asyncio.Event()

    async def work(job: StageJob) -> StageResult:
        if job.job.attempt == 1:
            started.set()
            await release.wait()
        return await _parsed(job)

    runner = StageRunner("parse", work, sessions_for("parse_driver"), NO_WAIT)
    caplog.set_level(logging.WARNING, logger="intake_api.stages")
    first = asyncio.create_task(runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1))
    await asyncio.wait_for(started.wait(), timeout=10)
    assert await runner.run(JobInfo(None, 2), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    # Negative: the second run held its own running run, so it logged no fence line.
    assert _fence_lines(caplog) == []
    release.set()
    assert await asyncio.wait_for(first, timeout=10) is Outcome.FENCED
    lines = _fence_lines(caplog)
    assert len(lines) == 1
    assert TAKEN_OVER in lines[0] and OWN_COMMIT not in lines[0]
    assert _runs(admin_sql, doc_id) == [(1, "retrying", "WorkerLost"), (2, "succeeded", None)]
