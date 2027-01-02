"""Follow-up sweep C of 2026-12-26 (track C): rows closed outside the files other tracks own.
No real model, parser or third party is called."""

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest

from intake_api import extract, maintenance, observability, parse, queue
from intake_api.blobstore import blob_key, sha256_hex
from intake_api.dbadmin import libpq_dsn
from intake_api.queue import JobInfo, PermanentError
from intake_api.stages import Document, Outcome, StageJob, StageResult, StageRunner
from tests.conftest import TENANT_A, TENANT_B, Db, SessionsFor
from tests.test_observability import start
from tests.test_queue import NO_WAIT, _doc, _fake_stalled, new_doc  # noqa: F401 (fixture)


@pytest.fixture(autouse=True)
def _sentry_reset() -> Any:
    yield
    observability.reset_for_tests()


class _AnyKeyStore:
    """Serves the same bytes for any key, as a store would if a row named another tenant's
    object holding the same bytes."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.gets: list[str] = []

    async def get(self, bucket: str, key: str) -> bytes:
        self.gets.append(key)
        return self.data


# -- 141: parse and extract refuse a row naming another tenant's object ---------------------


class _NoParser:
    async def parse(self, data: bytes, content_type: str) -> Any:
        raise AssertionError("the parser must not be called")


def _job(object_key: str, sha256: str) -> StageJob:
    doc = Document(
        id=uuid4(),
        tenant_id=TENANT_A,
        generation=1,
        position="received",
        stage_status="ok",
        failed_stage=None,
        filename="r.png",
        content_type="image/png",
        size_bytes=4,
        sha256=sha256,
        object_key=object_key,
        is_public_sample=False,
    )
    return StageJob("parse", doc, None, 1)  # type: ignore[arg-type]


async def test_parse_refuses_an_upload_whose_key_is_another_tenants() -> None:
    data = b"\x89PNG"
    digest = sha256_hex(data)
    store = _AnyKeyStore(data)
    stage = parse.ParseStage(store=store, parser=_NoParser())  # type: ignore[arg-type]
    with pytest.raises(parse.UploadKeyMismatch) as caught:
        await stage(_job(blob_key(TENANT_B, digest), digest))
    assert isinstance(caught.value, PermanentError)
    assert store.gets == []  # the other tenant's object was never read


async def test_extract_refuses_a_parse_artefact_whose_key_is_another_tenants() -> None:
    data = b"TOTAL 4.50\n"
    digest = sha256_hex(data)
    store = _AnyKeyStore(data)
    stage = extract.ExtractStage(store=store, router=None, spend=None, sessions=None)  # type: ignore[arg-type]
    own = {"tenant_id": TENANT_A, "sha256": digest, "object_key": blob_key(TENANT_A, digest)}
    assert await stage._read(own) == data
    other = {**own, "object_key": blob_key(TENANT_B, digest)}
    with pytest.raises(PermanentError, match="object key"):
        await stage._read(other)
    assert store.gets == [own["object_key"]]


# -- 151: dead stages reported from the runner hook, the sweeper and the stalled handler -----


async def test_the_runner_calls_its_dead_hook_once_and_never_for_a_retry(
    new_doc: Callable[..., Awaitable[UUID]],  # noqa: F811
    sessions_for: SessionsFor,
) -> None:
    seen: list[BaseException] = []

    async def failing(job: StageJob) -> StageResult:
        raise TimeoutError("down")

    runner = StageRunner(
        "parse", failing, sessions_for("parse_driver"), NO_WAIT, on_dead=seen.append
    )
    doc_id = await new_doc()
    for attempt in (1, 2):  # retried by the queue: no call
        with pytest.raises(TimeoutError):
            await runner.run(JobInfo(None, attempt), TENANT_A, doc_id, 1)
    assert seen == []
    with pytest.raises(TimeoutError):  # the last attempt: dead
        await runner.run(JobInfo(None, 3), TENANT_A, doc_id, 1)
    assert [type(e) for e in seen] == [TimeoutError]
    # A late job finds the stage dead: nothing recorded, no second call.
    assert await runner.run(JobInfo(None, 4), TENANT_A, doc_id, 1) is Outcome.SKIPPED
    assert len(seen) == 1


async def test_a_failing_dead_hook_never_changes_the_jobs_outcome(
    new_doc: Callable[..., Awaitable[UUID]],  # noqa: F811
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    def broken(exc: BaseException) -> None:
        raise RuntimeError("hook down")

    async def bad(job: StageJob) -> StageResult:
        raise PermanentError("not a receipt")

    runner = StageRunner("parse", bad, sessions_for("parse_driver"), NO_WAIT, on_dead=broken)
    doc_id = await new_doc()
    with pytest.raises(PermanentError):
        await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1)
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)


async def test_the_stalled_handler_reports_the_stage_it_ends_dead(
    new_doc: Callable[..., Awaitable[UUID]],  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
) -> None:
    """Before the fix the stalled-job handler logged the dead stage and reported nothing."""
    transport = start("worker")
    retried, exhausted = await new_doc(), await new_doc()
    _fake_stalled(admin_sql, retried, attempts=0)
    _fake_stalled(admin_sql, exhausted, attempts=NO_WAIT.max_attempts - 1)
    app = queue.create_app(libpq_dsn(db.url("maintenance")))
    async with app.open_async():
        await maintenance.handle_stalled(
            app, sessions_for("maintenance"), NO_WAIT, seconds_since_heartbeat=60
        )
    assert _doc(admin_sql, exhausted) == ("received", "dead", "parse", 1)
    dead = [e for e in transport.events() if e["tags"].get("document_id") == str(exhausted)]
    assert len(dead) == 1
    (event,) = dead
    assert event["exception"]["values"][-1]["type"] == "WorkerLost"
    assert (event["tags"]["outcome"], event["tags"]["stage"]) == ("dead", "parse")
    assert not [e for e in transport.events() if e["tags"].get("document_id") == str(retried)]


async def test_the_sweeper_reports_the_stage_it_ends_dead(
    new_doc: Callable[..., Awaitable[UUID]],  # noqa: F811
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    transport = start("worker")
    doc_id = await new_doc()
    admin_sql.execute(
        "UPDATE procrastinate_jobs SET status = 'failed' WHERE args->>'document_id' = %s",
        (str(doc_id),),
    )
    admin_sql.execute(
        "UPDATE documents SET updated_at = now() - interval '1 hour' WHERE id = %s", (doc_id,)
    )
    await maintenance.sweep(sessions_for("maintenance"), grace_s=60)
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)
    events = [e for e in transport.events() if e["tags"].get("document_id") == str(doc_id)]
    assert [e["exception"]["values"][-1]["type"] for e in events] == ["SweptDead"]
    assert events[0]["tags"]["outcome"] == "dead"


async def test_a_stalled_job_whose_handling_fails_is_reported_as_a_task_failure(
    new_doc: Callable[..., Awaitable[UUID]],  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = start("worker")
    doc_id = await new_doc()
    _fake_stalled(admin_sql, doc_id, attempts=0)

    async def broken(*args: object) -> None:
        raise RuntimeError("handler down")

    monkeypatch.setattr(maintenance, "_handle_stalled_job", broken)
    app = queue.create_app(libpq_dsn(db.url("maintenance")))
    async with app.open_async():
        await maintenance.handle_stalled(
            app, sessions_for("maintenance"), NO_WAIT, seconds_since_heartbeat=60
        )
    ours = [e for e in transport.events() if e["tags"].get("document_id") == str(doc_id)]
    assert [(e["tags"]["outcome"], e["tags"]["task"]) for e in ours] == [("task_failed", "stalled")]
    admin_sql.execute(
        "UPDATE procrastinate_jobs SET status = 'failed' WHERE args->>'document_id' = %s",
        (str(doc_id),),
    )
