"""Follow-up 830: inside the `stalled` task, a job whose handling fails is reported once per
failure streak of its job ID, as `worker.reported_task` reports a periodic task, not once a
pass. The unit tests fake the queue listings; the last test runs against Postgres and Sentry's
test transport, as the single-pass test in `test_sweep_c.py` does."""

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest

from intake_api import maintenance, observability, queue
from intake_api.dbadmin import libpq_dsn
from tests.conftest import TENANT_A, Db, SessionsFor
from tests.test_observability import start
from tests.test_queue import NO_WAIT, _fake_stalled, new_doc  # noqa: F401 (fixture)


@pytest.fixture(autouse=True)
def _sentry_reset() -> Any:
    yield
    observability.reset_for_tests()


class _App:
    """Stands in for the queue app: the streaks are kept per app."""


def _stage_job(job_id: int) -> queue.StalledJob:
    return queue.StalledJob(
        job_id=job_id,
        stage="parse",
        tenant_id=TENANT_A,
        document_id=uuid4(),
        generation=1,
        attempts=0,
    )


class _Fake:
    """The stalled jobs listed on the next pass, and which of them fail to be handled."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.maintenance_jobs: list[int] = []
        self.stage_jobs: list[queue.StalledJob] = []
        self.broken: set[int] = set()
        self.listing_fails = False
        self.reported: list[str] = []

        async def stalled_maintenance_jobs(app: object, seconds: float) -> list[int]:
            return list(self.maintenance_jobs)

        async def stalled_jobs(app: object, seconds: float) -> list[queue.StalledJob]:
            if self.listing_fails:
                raise RuntimeError("database went away")
            return list(self.stage_jobs)

        async def stalled_export_jobs(app: object, seconds: float) -> list[queue.StalledExport]:
            return []  # 6.6: none here (tests/test_exports.py covers them)

        async def fail_stalled(app: object, job_id: int) -> None:
            if job_id in self.broken:
                raise RuntimeError("not ended")

        async def handle(app: object, sessions: object, policy: object, job: Any) -> None:
            if job.job_id in self.broken:
                raise RuntimeError("handler down")

        def capture(exc: BaseException, task: str) -> None:
            self.reported.append(task)

        monkeypatch.setattr(queue, "stalled_maintenance_jobs", stalled_maintenance_jobs)
        monkeypatch.setattr(queue, "stalled_jobs", stalled_jobs)
        monkeypatch.setattr(queue, "stalled_export_jobs", stalled_export_jobs)
        monkeypatch.setattr(queue, "fail_stalled", fail_stalled)
        monkeypatch.setattr(maintenance, "_handle_stalled_job", handle)
        monkeypatch.setattr(observability, "capture_task_failure", capture)


async def _pass(app: object) -> int:
    return await maintenance.handle_stalled(app, object(), NO_WAIT)  # type: ignore[arg-type]


async def test_a_job_failing_pass_after_pass_is_reported_once_until_it_stops_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, app = _Fake(monkeypatch), _App()
    fake.stage_jobs, fake.broken = [_stage_job(7)], {7}
    for _ in range(3):
        assert await _pass(app) == 0
    assert len(fake.reported) == 1  # three failing passes on job 7: one report
    fake.broken = set()
    assert await _pass(app) == 1  # handled: its streak ends
    fake.broken = {7}
    await _pass(app)
    await _pass(app)
    assert len(fake.reported) == 2  # a new streak after a pass it did not fail


async def test_a_job_missing_from_a_pass_starts_a_new_streak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, app = _Fake(monkeypatch), _App()
    fake.stage_jobs, fake.broken = [_stage_job(7)], {7}
    await _pass(app)
    fake.stage_jobs = []  # no longer stalled (its worker came back)
    await _pass(app)
    fake.stage_jobs = [_stage_job(7)]
    await _pass(app)
    assert len(fake.reported) == 2


async def test_each_job_keeps_its_own_streak(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, app = _Fake(monkeypatch), _App()
    fake.maintenance_jobs = [3]
    fake.stage_jobs = [_stage_job(7)]
    fake.broken = {3, 7}
    await _pass(app)
    assert len(fake.reported) == 2  # the maintenance job and the stage job, one each
    fake.stage_jobs = [_stage_job(7), _stage_job(8)]
    fake.broken = {3, 7, 8}
    await _pass(app)
    assert len(fake.reported) == 3  # only job 8 is new
    assert set(fake.reported) == {"stalled"}


async def test_a_pass_that_raises_keeps_the_streaks_it_began_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, app = _Fake(monkeypatch), _App()
    fake.stage_jobs, fake.broken = [_stage_job(7)], {7}
    await _pass(app)
    fake.listing_fails = True  # `worker.reported_task` reports this one, not the job
    with pytest.raises(RuntimeError):
        await _pass(app)
    fake.listing_fails = False
    await _pass(app)
    assert len(fake.reported) == 1  # job 7's streak never ended


async def test_each_app_keeps_its_own_streaks(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Fake(monkeypatch)
    fake.stage_jobs, fake.broken = [_stage_job(7)], {7}
    first, second = _App(), _App()
    await _pass(first)
    await _pass(second)
    await _pass(first)
    assert len(fake.reported) == 2


async def test_two_failing_passes_on_one_stalled_job_send_one_event(
    new_doc: Callable[..., Awaitable[UUID]],  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before the fix each pass sent one: up to 60 an hour for one job, from a cap that
    dead-stage reports share."""
    transport = start("worker")
    doc_id = await new_doc()
    _fake_stalled(admin_sql, doc_id, attempts=0)

    async def broken(*args: object) -> None:
        raise RuntimeError("handler down")

    monkeypatch.setattr(maintenance, "_handle_stalled_job", broken)
    app = queue.create_app(libpq_dsn(db.url("maintenance")))
    try:
        async with app.open_async():
            for _ in range(2):
                await maintenance.handle_stalled(
                    app, sessions_for("maintenance"), NO_WAIT, seconds_since_heartbeat=60
                )
        ours = [e for e in transport.events() if e["tags"].get("document_id") == str(doc_id)]
        assert [(e["tags"]["outcome"], e["tags"]["task"]) for e in ours] == [
            ("task_failed", "stalled")
        ]
    finally:
        # Left `doing`, it would be stalled for the next test's handler.
        admin_sql.execute(
            "UPDATE procrastinate_jobs SET status = 'failed' WHERE args->>'document_id' = %s",
            (str(doc_id),),
        )
