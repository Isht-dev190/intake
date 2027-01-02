"""S2 2.4 crash tests (ADR 0011 acceptance, ADR 0015): real worker processes killed at chosen
points, Postgres connections terminated mid-transaction, and an object store that is not there.
Each ends with the document in the right state and no duplicate rows that anything reads.

The stall threshold is 2 s here (120 s in production, `queue.STALLED_AFTER_S`), so recovery is
quick; `maintenance.handle_stalled` runs as the `maintenance` role, as its worker does."""

import asyncio
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker

from intake_api import maintenance, queue
from intake_api.app import create_app
from intake_api.blobstore import BlobUnavailableError, S3BlobStore, open_s3, sha256_hex
from intake_api.db import create_engine
from intake_api.dbadmin import libpq_dsn
from intake_api.extract import ExtractStage
from intake_api.parse import ParseStage
from intake_api.queue import JobInfo
from intake_api.stages import Outcome, StageJob, StageResult, StageRunner
from intake_api.tenancy import TenantSession, session_factory
from tests.conftest import TENANT_A, ClientFor, Db, SessionsFor, api_settings, service_settings
from tests.test_extract import (  # noqa: F401 (fixtures)
    GOOD,
    ExtractRunner,
    Parsed,
    _extractions,
    extract_for,
    parsed,
)
from tests.test_idempotency import count_rows
from tests.test_parse import (  # noqa: F401 (fixtures)
    FakeParser,
    NewUpload,
    _artefacts,
    _ok,
    new_upload,
    runner_for,
)
from tests.test_queue import (  # noqa: F401 (fixtures)
    API_DIR,
    NO_WAIT,
    _doc,
    _jobs,
    _purge_queue,
    _runs,
    new_doc,
)
from tests.test_queue import _ok as _parsed_ok
from tests.test_validate import Extracted, extracted, validator  # noqa: F401 (fixtures)

pytestmark = pytest.mark.anyio

NewDoc = Callable[..., Awaitable[UUID]]
# Nothing listens here: connections are refused at once.
DOWN = {"s3_endpoint_url": "http://127.0.0.1:1", "s3_timeout_s": 1.0}


def _job_status(admin: psycopg.Connection, job_id: int) -> str:
    row = admin.execute(
        "SELECT status::text FROM procrastinate_jobs WHERE id = %s", (job_id,)
    ).fetchone()
    assert row is not None
    return str(row[0])


def _doing_job(admin: psycopg.Connection, doc_id: UUID, stage: str) -> int:
    row = admin.execute(
        "SELECT id FROM procrastinate_jobs WHERE args->>'document_id' = %s"
        " AND queue_name = %s AND status = 'doing'",
        (str(doc_id), stage),
    ).fetchone()
    assert row is not None, "the killed worker's job should still be `doing`"
    return int(row[0])


def _reached(marker: Path) -> str | None:
    """The document ID the crash worker wrote on reaching its hang point, if it has."""
    return marker.read_text(encoding="utf-8") if marker.exists() else None


async def _crash_worker(mode: str, url: str, marker: Path, doc_id: UUID) -> None:
    """Start `tests.crash_worker` in `mode`, wait until it reaches its hang point on this
    document, then hard-kill it (SIGKILL / TerminateProcess: no cleanup runs)."""
    # This interpreter and a fixed test module; started once, so blocking Popen is fine.
    worker = subprocess.Popen(  # noqa: S603, ASYNC220
        [sys.executable, "-m", "tests.crash_worker", mode, url, str(marker)], cwd=API_DIR
    )
    try:
        for _ in range(300):
            if _reached(marker) is not None or worker.poll() is not None:
                break
            await asyncio.sleep(0.1)
        reached = _reached(marker)
        assert reached is not None, f"crash worker exited ({worker.returncode}) before its point"
        assert reached == str(doc_id)
    finally:
        worker.kill()
        worker.wait(timeout=30)


async def _recover(
    db: Db, sessions_for: SessionsFor, admin: psycopg.Connection, job_id: int
) -> None:
    """The maintenance worker's stalled-job check, once the dead worker's heartbeat is stale."""
    await asyncio.sleep(2.5)
    app = queue.create_app(libpq_dsn(db.url("maintenance")))
    async with app.open_async():
        await maintenance.handle_stalled(
            app, sessions_for("maintenance"), NO_WAIT, seconds_since_heartbeat=2
        )
    assert _job_status(admin, job_id) == "todo"  # retried, one attempt used


async def _drain(db: Db, stage: str, role: str, runner: StageRunner) -> None:
    """A real Procrastinate worker for the stage's queue, until the queue is empty."""
    app = queue.create_app(libpq_dsn(db.url(role)))
    queue.register_stage(app, stage, runner, runner.policy)
    await asyncio.wait_for(queue.run_worker(app, [stage], wait=False), timeout=60)


# -- killed worker processes ----------------------------------------------------------------


async def test_a_worker_killed_after_its_commit_but_before_the_ack_reruns_as_a_no_op(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
    tmp_path: Path,
) -> None:
    """The stage's finishing transaction committed (document moved, artefact stored, extract
    enqueued), then the worker died before Procrastinate marked the job done. The stalled job
    is retried and the re-run is a duplicate: no work, no new rows, no second extract job."""
    doc_id = await new_doc()
    _purge_queue(admin_sql, "parse", {doc_id})
    await _crash_worker("after-commit", db.url("parse_driver"), tmp_path / "hung", doc_id)

    assert _doc(admin_sql, doc_id) == ("parsed", "ok", None, 1)
    assert [(j[0], j[2]) for j in _jobs(admin_sql, doc_id)] == [
        ("parse", "doing"),
        ("extract", "todo"),
    ]
    job_id = _doing_job(admin_sql, doc_id, "parse")
    await _recover(db, sessions_for, admin_sql, job_id)

    async def must_not_run(job: StageJob) -> StageResult:
        raise AssertionError("a duplicate must not redo the work")

    runner = StageRunner("parse", must_not_run, sessions_for("parse_driver"), NO_WAIT)
    await _drain(db, "parse", "parse_driver", runner)

    assert _job_status(admin_sql, job_id) == "succeeded"
    assert _doc(admin_sql, doc_id) == ("parsed", "ok", None, 1)
    assert _runs(admin_sql, doc_id) == [(1, "parse", 1, "succeeded", None)]
    assert count_rows(admin_sql, "artefacts", doc_id) == 1
    assert [(j[0], j[2]) for j in _jobs(admin_sql, doc_id)] == [
        ("parse", "succeeded"),
        ("extract", "todo"),
    ]


async def test_a_validate_worker_killed_after_its_verdict_is_recovered_with_one_live_verdict(
    extracted: Extracted,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
    client_for: ClientFor,
    tmp_path: Path,
) -> None:
    """The real validate stage in a real process, killed after its verdict and review task
    committed but before the runner's finish. Those rows stay as history of a lost attempt; the
    re-run writes the verdict that counts. Readers see exactly one verdict and one open task."""
    doc_id = await extracted()  # needs_review: the default parse text never prints the total
    _purge_queue(admin_sql, "validate", {doc_id})
    # The fixtures ran parse and extract directly; mark their jobs done as a worker would, or
    # they hold the document's ordered lock and the validate job never starts.
    admin_sql.execute(
        "UPDATE procrastinate_jobs SET status = 'succeeded' WHERE args->>'document_id' = %s"
        " AND queue_name IN ('parse', 'extract')",
        (str(doc_id),),
    )
    await _crash_worker("validate-after-verdict", db.url("validate"), tmp_path / "hung", doc_id)

    assert _doc(admin_sql, doc_id) == ("extracted", "ok", None, 1)
    assert [r for r in _runs(admin_sql, doc_id) if r[1] == "validate"] == [
        (1, "validate", 1, "running", None)
    ]
    assert (
        count_rows(admin_sql, "validation_results", doc_id),
        count_rows(admin_sql, "review_tasks", doc_id),
    ) == (1, 1)
    assert count_rows(admin_sql, "validation_results", doc_id, live=True) == 0
    async with client_for(api_settings()) as client:
        assert (await client.get(f"/documents/{doc_id}/result")).json()["validation"] is None

    await _recover(db, sessions_for, admin_sql, _doing_job(admin_sql, doc_id, "validate"))
    await _drain(db, "validate", "validate", validator)

    assert _doc(admin_sql, doc_id) == ("needs_review", "ok", None, 1)
    assert [r for r in _runs(admin_sql, doc_id) if r[1] == "validate"] == [
        (1, "validate", 1, "retrying", "WorkerLost"),
        (1, "validate", 2, "succeeded", None),
    ]
    assert count_rows(admin_sql, "validation_results", doc_id) == 2
    assert count_rows(admin_sql, "validation_results", doc_id, live=True) == 1
    assert count_rows(admin_sql, "review_tasks", doc_id, live=True) == 1
    async with client_for(api_settings()) as client:
        result = (await client.get(f"/documents/{doc_id}/result")).json()
    assert result["validation"]["decision"] == "needs_review"
    # needs_review waits for a reviewer: no deliver job.
    assert [j[0] for j in _jobs(admin_sql, doc_id)] == ["parse", "extract", "validate"]


# -- Postgres connections terminated mid-transaction ----------------------------------------


def _terminate_on(
    engine: Any, admin: psycopg.Connection, marker: str, *, before: bool
) -> list[bool]:
    """Terminate the backend of the connection running the first statement that contains
    `marker`, just before or just after that statement. Returns the termination results (one,
    once it fired). `pg_terminate_backend(pid, 5000)` waits until the backend is gone."""
    fired: list[bool] = []

    def terminate(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if fired or marker not in statement:
            return
        pid = conn.connection.driver_connection.info.backend_pid
        row = admin.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,)).fetchone()
        fired.append(bool(row and row[0]))

    event.listen(
        engine.sync_engine, "before_cursor_execute" if before else "after_cursor_execute", terminate
    )
    return fired


async def test_a_connection_dropped_inside_the_finishing_transaction_leaves_nothing_half_written(
    new_doc: NewDoc,  # noqa: F811
    db: Db,
    admin_sql: psycopg.Connection,
) -> None:
    """The finish has moved the document and inserted the artefact when its connection dies:
    the whole transaction is gone. The failure is recorded on a new connection as a transient
    one (`retrying`), and the retry finishes with one artefact and one extract job."""
    doc_id = await new_doc()
    engine = create_engine(db.url("parse_driver"))  # as the workers build it (pre-ping on)
    try:
        fired = _terminate_on(engine, admin_sql, "INSERT INTO artefacts", before=False)
        runner = StageRunner("parse", _parsed_ok, session_factory(engine), NO_WAIT)
        with pytest.raises(OperationalError):
            await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1)
        assert fired == [True]
        assert queue.is_transient(OperationalError("x", None, Exception()))
        assert _doc(admin_sql, doc_id) == ("received", "retrying", "parse", 1)
        assert _runs(admin_sql, doc_id) == [(1, "parse", 1, "retrying", "OperationalError")]
        assert count_rows(admin_sql, "artefacts", doc_id) == 0
        assert [j[0] for j in _jobs(admin_sql, doc_id)] == ["parse"]  # no extract job

        assert await runner.run(JobInfo(None, 2), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    finally:
        await engine.dispose()
    assert _doc(admin_sql, doc_id) == ("parsed", "ok", None, 1)
    assert _runs(admin_sql, doc_id)[-1] == (1, "parse", 2, "succeeded", None)
    assert count_rows(admin_sql, "artefacts", doc_id) == 1
    assert [j[0] for j in _jobs(admin_sql, doc_id)] == ["parse", "extract"]


async def test_a_connection_lost_as_the_finish_commits_ends_as_a_success(
    new_doc: NewDoc,  # noqa: F811
    db: Db,
    admin_sql: psycopg.Connection,
) -> None:
    """The finish's COMMIT reached the server, then the connection died before the reply: the
    runner sees an error and can't know the commit landed. Recording the failure finds its own
    stage run already closed by that commit (the fence) and writes nothing, so the job ends as
    a success: not retried, no second artefact or extract job, not marked retrying."""

    class LosesCommitReply(TenantSession):
        pass

    engine = create_engine(db.url("parse_driver"))
    sessions = async_sessionmaker(
        engine, sync_session_class=LosesCommitReply, expire_on_commit=False
    )
    finishing: list[int] = []
    lost: list[bool] = []

    def note_finish(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if "INSERT INTO artefacts" in statement:
            finishing.append(conn.connection.driver_connection.info.backend_pid)

    def lose_reply(session: Any) -> None:
        if finishing and not lost:
            row = admin_sql.execute(
                "SELECT pg_terminate_backend(%s, 5000)", (finishing[0],)
            ).fetchone()
            lost.append(bool(row and row[0]))
            raise OperationalError("COMMIT", None, ConnectionError("server closed the connection"))

    event.listen(engine.sync_engine, "after_cursor_execute", note_finish)
    event.listen(LosesCommitReply, "after_commit", lose_reply)
    doc_id = await new_doc()
    try:
        runner = StageRunner("parse", _parsed_ok, sessions, NO_WAIT)
        assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.FENCED
    finally:
        await engine.dispose()
    assert lost == [True]
    assert _doc(admin_sql, doc_id) == ("parsed", "ok", None, 1)
    assert _runs(admin_sql, doc_id) == [(1, "parse", 1, "succeeded", None)]
    assert count_rows(admin_sql, "artefacts", doc_id) == 1
    assert [j[0] for j in _jobs(admin_sql, doc_id)] == ["parse", "extract"]


@asynccontextmanager
async def _api_with_engine() -> AsyncIterator[tuple[httpx.AsyncClient, Any]]:
    app = create_app(api_settings())
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client,
    ):
        yield client, app.state.sessions.kw["bind"]


async def test_an_upload_whose_connection_drops_before_its_job_is_enqueued_creates_nothing(
    admin_sql: psycopg.Connection,
) -> None:
    """The document row is inserted, then the connection dies before its parse job is: 503, and
    neither exists (a document never waits without its job). The next upload works."""
    data = b"\x89PNG\r\n\x1a\n" + uuid4().bytes
    files = {"file": ("r.png", data, "image/png")}
    digest = sha256_hex(data)
    async with _api_with_engine() as (client, engine):
        fired = _terminate_on(engine, admin_sql, "intake_enqueue_stage", before=True)
        response = await client.post("/documents", files=files)
        assert fired == [True]
        assert response.status_code == 503, response.text
        assert admin_sql.execute(
            "SELECT count(*) FROM documents WHERE sha256 = %s", (digest,)
        ).fetchone() == (0,)

        again = await client.post("/documents", files=files)
        assert again.status_code == 201, again.text
    doc_id = UUID(again.json()["id"])
    assert [(j[0], j[2]) for j in _jobs(admin_sql, doc_id)] == [("parse", "todo")]


# -- the object store unavailable -----------------------------------------------------------


class _WritesFailAfter:
    """The object store going away partway through a stage: reads and the first `n` writes go
    to the real store, later writes to one that is not there."""

    def __init__(self, real: S3BlobStore, down: S3BlobStore, n: int) -> None:
        self.real, self.down, self.left = real, down, n

    async def get(self, bucket: str, key: str) -> bytes:
        return await self.real.get(bucket, key)

    async def put(self, bucket: str, key: str, data: bytes, content_type: str) -> None:
        if self.left > 0:
            self.left -= 1
            await self.real.put(bucket, key, data, content_type)
        else:
            await self.down.put(bucket, key, data, content_type)


async def test_an_object_store_outage_during_parse_is_retried_then_recovers(
    new_upload: NewUpload,  # noqa: F811
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
    admin_sql: psycopg.Connection,
) -> None:
    """Down before the upload is read: the parser is never called. Down after the first
    artefact is written: no artefact row lands. Both are transient (`retrying`), and the
    retry stores each artefact once (keys are content hashes, so the written object is reused)."""
    sessions = sessions_for("parse_driver")
    real = store_for("parse_driver")
    async with open_s3(service_settings("parse_driver", **DOWN)) as down:
        unread, _ = await new_upload()
        parser = FakeParser(_ok())
        runner = StageRunner("parse", ParseStage(down, parser.client()), sessions, NO_WAIT)
        with pytest.raises(BlobUnavailableError):
            await runner.run(JobInfo(None, 1), TENANT_A, unread, 1)
        assert parser.requests == []
        assert _doc(admin_sql, unread) == ("received", "retrying", "parse", 1)
        assert _runs(admin_sql, unread) == [(1, "parse", 1, "retrying", "BlobUnavailableError")]

        halfway, _ = await new_upload()
        flaky = _WritesFailAfter(real, down, n=1)
        parser = FakeParser(_ok(), _ok())
        runner = StageRunner("parse", ParseStage(flaky, parser.client()), sessions, NO_WAIT)  # type: ignore[arg-type]
        with pytest.raises(BlobUnavailableError):
            await runner.run(JobInfo(None, 1), TENANT_A, halfway, 1)
        assert _doc(admin_sql, halfway) == ("received", "retrying", "parse", 1)
        assert _artefacts(admin_sql, halfway) == []

    assert NO_WAIT.will_retry(BlobUnavailableError("down"), 1)
    for doc_id in (unread, halfway):
        retry = StageRunner(
            "parse", ParseStage(real, FakeParser(_ok()).client()), sessions, NO_WAIT
        )
        assert await retry.run(JobInfo(None, 2), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
        assert _doc(admin_sql, doc_id) == ("parsed", "ok", None, 1)
        assert _runs(admin_sql, doc_id)[-1] == (1, "parse", 2, "succeeded", None)
        kinds = [(a[0], a[1]) for a in _artefacts(admin_sql, doc_id)]
        assert kinds == [
            ("layout", None),
            ("page_image", 1),
            ("page_image", 2),
            ("parsed_text", None),
        ]
        assert [j[0] for j in _jobs(admin_sql, doc_id)] == ["parse", "extract"]


async def test_an_object_store_outage_during_extract_calls_no_model_and_recovers(
    parsed: Parsed,  # noqa: F811
    extract_for: ExtractRunner,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """Extract reads the parse output before it calls a model: with the store down, no model
    call is made or paid for, and the retry makes exactly one."""
    doc_id = await parsed()
    runner, provider = extract_for(GOOD)
    stage = runner.work
    assert isinstance(stage, ExtractStage)
    async with open_s3(service_settings("extract", **DOWN)) as down:
        cut_off = StageRunner("extract", replace(stage, store=down), runner.sessions, NO_WAIT)
        with pytest.raises(BlobUnavailableError):
            await cut_off.run(JobInfo(None, 1), TENANT_A, doc_id, 1)
    assert provider.requests == []
    assert _extractions(admin_sql, doc_id) == []
    assert _doc(admin_sql, doc_id) == ("parsed", "retrying", "extract", 1)

    assert await runner.run(JobInfo(None, 2), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    assert len(provider.requests) == 1
    assert [e["outcome"] for e in _extractions(admin_sql, doc_id)] == ["valid"]
    assert _doc(admin_sql, doc_id) == ("extracted", "ok", None, 1)
    assert [r for r in _runs(admin_sql, doc_id) if r[1] == "extract"] == [
        (1, "extract", 1, "retrying", "BlobUnavailableError"),
        (1, "extract", 2, "succeeded", None),
    ]
