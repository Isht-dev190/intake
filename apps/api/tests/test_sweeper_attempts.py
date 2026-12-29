"""S2.1: each stage's own retry policy (follow-ups 93, 265: the worker, the stalled-job handler
and the sweeper use the same one) and the dead mark the sweeper and the stalled-job handler leave
whatever the stage's last run was (follow-up 140). A stage's attempts count from its last `dead` run
(`stages.attempts_used`), so a stage the sweeper kills must end with its last attempt `dead`, or
an operator's retry starts from the old count and its first transient failure is final. Against
real Postgres and Procrastinate."""

import random
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import psycopg
import pytest

from intake_api import maintenance, queue, worker
from intake_api.dbadmin import libpq_dsn
from intake_api.deliver import DeliverStage
from intake_api.queue import JobInfo, RetryPolicy
from intake_api.stages import StageJob, StageResult, StageRunner
from intake_api.tenancy import tenant_session
from tests.conftest import TENANT_A, ClientFor, Db, SessionsFor, api_settings, service_settings
from tests.test_queue import NO_WAIT, _doc, _fake_stalled, _jobs, _runs, new_doc  # noqa: F401

NewDoc = Callable[..., Awaitable[UUID]]
MAX = NO_WAIT.max_attempts


# -- per-stage policies (follow-up 93) -------------------------------------------------------


def test_each_stage_has_its_own_retry_policy() -> None:
    for stage in ("parse", "extract", "validate"):
        policy = queue.retry_policy(stage)
        assert (policy.max_attempts, policy.base_s, policy.cap_s) == (5, 2.0, 300.0)
        assert policy.longest_wait_s() == 30.0  # 2 + 4 + 8 + 16, the 1.3 window
    deliver = queue.retry_policy("deliver")
    assert (deliver.max_attempts, deliver.base_s, deliver.cap_s) == (10, 5.0, 1800.0)
    assert deliver.longest_wait_s() == 2555.0  # 5 + 10 + ... + 1280: no wait reaches the cap
    assert max(deliver.wait_s(9) for _ in range(500)) <= 1280
    assert max(deliver.wait_s(12) for _ in range(500)) <= 1800  # capped
    assert deliver.will_retry(TimeoutError(), 9)
    assert not deliver.will_retry(TimeoutError(), 10)
    # A new instance each call: workers never share one jitter source.
    assert queue.retry_policy("deliver").rng is not queue.retry_policy("deliver").rng
    assert RetryPolicy().longest_wait_s() == 30.0


def test_the_deliver_schedule_rarely_ends_within_five_minutes() -> None:
    """The figure ADR 0015's amendment and `queue._STAGE_RETRY` quote (a computation, not a
    measurement): 200,000 draws of deliver's nine full-jitter waits, seed 1, and how many total
    under 300 s, so that a delivery would be buried inside a 5-minute outage. A change to the
    deliver numbers fails here until the quoted figure is regenerated."""
    deliver = queue.retry_policy("deliver")
    seeded = RetryPolicy(
        max_attempts=deliver.max_attempts,
        base_s=deliver.base_s,
        cap_s=deliver.cap_s,
        rng=random.Random(1),
    )
    draws = 200_000
    under = sum(
        1
        for _ in range(draws)
        if sum(seeded.wait_s(a) for a in range(1, seeded.max_attempts)) < 300
    )
    assert under == 562  # 0.281 %


def test_an_unknown_stage_has_no_retry_policy() -> None:
    with pytest.raises(ValueError, match="unknown stage"):
        queue.retry_policy("review")


def _runs_rows(
    admin: psycopg.Connection, doc_id: UUID, stage: str, outcomes: list[tuple[str, str | None]]
) -> None:
    for attempt, (outcome, error) in enumerate(outcomes, start=1):
        admin.execute(
            "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt,"
            " outcome, error_class, finished_at)"
            " VALUES (%s, %s, 1, %s, %s, %s, %s, now() - interval '2 hours')",
            (TENANT_A, doc_id, stage, attempt, outcome, error),
        )


def _lost(admin: psycopg.Connection, doc_id: UUID, position: str, status: str) -> None:
    """The document waits at `position` with no live job, past the sweeper's grace."""
    admin.execute("DELETE FROM procrastinate_jobs WHERE args->>'document_id' = %s", (str(doc_id),))
    stage = {"received": "parse", "accepted": "deliver"}[position]
    admin.execute(
        "UPDATE documents SET position = %s, stage_status = %s, failed_stage = %s,"
        " updated_at = now() - interval '1 hour' WHERE id = %s",
        (position, status, None if status == "ok" else stage, doc_id),
    )


async def test_the_sweeper_caps_each_stage_by_its_own_policy(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    """With no override the sweeper uses the stage's own cap, as its worker's runner does: 5
    lost deliver attempts are requeued (deliver has 10), 5 lost parse attempts are dead, and 10
    lost deliver attempts are dead."""
    deliver_left, deliver_spent, parse_spent = await new_doc(), await new_doc(), await new_doc()
    for doc_id, stage, runs, error in (
        (deliver_left, "deliver", 5, "DeliveryFailed"),
        (deliver_spent, "deliver", 10, "DeliveryFailed"),
        (parse_spent, "parse", 5, "TimeoutError"),
    ):
        _runs_rows(admin_sql, doc_id, stage, [("retrying", error)] * runs)
        _lost(admin_sql, doc_id, "accepted" if stage == "deliver" else "received", "retrying")
    await maintenance.sweep(sessions_for("maintenance"), grace_s=60)
    assert _doc(admin_sql, deliver_left) == ("accepted", "retrying", "deliver", 1)
    assert [(j[0], j[2]) for j in _jobs(admin_sql, deliver_left)] == [("deliver", "todo")]
    assert _doc(admin_sql, deliver_spent) == ("accepted", "dead", "deliver", 1)
    assert _doc(admin_sql, parse_spent) == ("received", "dead", "parse", 1)
    # A requeue never touches the runs; a kill marks only the last one.
    assert {r[3] for r in _runs(admin_sql, deliver_left)} == {"retrying"}
    assert [r[3] for r in _runs(admin_sql, deliver_spent)] == ["retrying"] * 9 + ["dead"]


# -- the sweeper's dead mark (follow-up 140) ---------------------------------------------------


def _flaky(seen: list[int]) -> Callable[[StageJob], Awaitable[StageResult]]:
    async def work(job: StageJob) -> StageResult:
        seen.append(job.run_attempt)
        raise TimeoutError("still down")

    return work


async def _retry_once(
    client_for: ClientFor, sessions_for: SessionsFor, admin: psycopg.Connection, doc_id: UUID
) -> list[int]:
    """An operator's retry, then one transiently failing run of the retried stage; returns the
    attempt numbers that run saw."""
    admin.execute("DELETE FROM procrastinate_jobs WHERE args->>'document_id' = %s", (str(doc_id),))
    async with client_for(api_settings()) as client:
        response = await client.post(f"/documents/{doc_id}/retry", json={"generation": 1})
    assert response.status_code == 200, response.text
    seen: list[int] = []
    runner = StageRunner("parse", _flaky(seen), sessions_for("parse_driver"), NO_WAIT)
    with pytest.raises(TimeoutError):
        await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1)
    return seen


@pytest.mark.parametrize("stale", ["succeeded", "duplicate", "superseded"])
async def test_a_stage_the_sweeper_killed_after_a_stale_run_retries_with_fresh_attempts(
    stale: str,
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    """Follow-up 140: the stage's last attempt ended in an outcome that is not a failure, yet the
    document still waits at the stage (a stale run). The sweeper kills the stage once its
    attempts are used up; before the fix it marked only a `retrying` or `running` last run, so
    the retry started at attempt MAX + 1 and went dead on its first transient failure."""
    doc_id = await new_doc()
    _runs_rows(admin_sql, doc_id, "parse", [("retrying", "TimeoutError")] * (MAX - 1))
    admin_sql.execute(
        "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt, outcome,"
        " finished_at) VALUES (%s, %s, 1, 'parse', %s, %s, now() - interval '2 hours')",
        (TENANT_A, doc_id, MAX, stale),
    )
    finished = admin_sql.execute(
        "SELECT finished_at FROM stage_runs WHERE document_id = %s AND attempt = %s",
        (doc_id, MAX),
    ).fetchone()
    _lost(admin_sql, doc_id, "received", "ok")
    report = await maintenance.sweep(sessions_for("maintenance"), grace_s=60, max_attempts=MAX)
    assert report.marked_dead >= 1
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)
    # The stale run is history and stays as it was, finish time included (fixer review of
    # 2026-12-27: `GET /runs/summary` counts it); a marker run after it carries the mark.
    assert _runs(admin_sql, doc_id)[-2:] == [
        (1, "parse", MAX, stale, None),
        (1, "parse", MAX + 1, "dead", "SweptDead"),
    ]
    assert (
        admin_sql.execute(
            "SELECT finished_at FROM stage_runs WHERE document_id = %s AND attempt = %s",
            (doc_id, MAX),
        ).fetchone()
        == finished
    )

    assert await _retry_once(client_for, sessions_for, admin_sql, doc_id) == [1]
    assert _doc(admin_sql, doc_id) == ("received", "retrying", "parse", 1)
    assert _runs(admin_sql, doc_id)[-1] == (1, "parse", MAX + 2, "retrying", "TimeoutError")


async def test_a_failed_job_after_a_stale_success_is_killed_with_the_mark(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    """The other way the sweeper kills a stage: its latest job ended failed with attempts left.
    The last run was a stale success; it carries the mark, so the retry starts again at 1."""
    doc_id = await new_doc()
    _runs_rows(admin_sql, doc_id, "parse", [("retrying", "TimeoutError"), ("succeeded", None)])
    admin_sql.execute(
        "UPDATE procrastinate_jobs SET status = 'failed' WHERE args->>'document_id' = %s",
        (str(doc_id),),
    )
    admin_sql.execute(
        "UPDATE documents SET updated_at = now() - interval '1 hour' WHERE id = %s", (doc_id,)
    )
    await maintenance.sweep(sessions_for("maintenance"), grace_s=60, max_attempts=MAX)
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)
    assert [r[3:] for r in _runs(admin_sql, doc_id)] == [
        ("retrying", "TimeoutError"),
        ("succeeded", None),
        ("dead", "SweptDead"),
    ]
    assert await _retry_once(client_for, sessions_for, admin_sql, doc_id) == [1]


async def test_an_already_dead_last_run_is_left_as_it_is(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    """Negative: a manual retry whose job failed before it recorded a run. The last run is the
    old `dead` mark; the sweeper kills the stage again and changes no run."""
    doc_id = await new_doc()
    _runs_rows(
        admin_sql,
        doc_id,
        "parse",
        [("retrying", "TimeoutError")] * (MAX - 1) + [("dead", "TimeoutError")],
    )
    before = admin_sql.execute(
        "SELECT attempt, outcome, error_class, finished_at FROM stage_runs"
        " WHERE document_id = %s ORDER BY attempt",
        (doc_id,),
    ).fetchall()
    # The retried stage's job (from `new_doc`) ended failed without a run.
    admin_sql.execute(
        "UPDATE procrastinate_jobs SET status = 'failed' WHERE args->>'document_id' = %s",
        (str(doc_id),),
    )
    admin_sql.execute(
        "UPDATE documents SET updated_at = now() - interval '1 hour' WHERE id = %s", (doc_id,)
    )
    await maintenance.sweep(sessions_for("maintenance"), grace_s=60, max_attempts=MAX)
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)
    after = admin_sql.execute(
        "SELECT attempt, outcome, error_class, finished_at FROM stage_runs"
        " WHERE document_id = %s ORDER BY attempt",
        (doc_id,),
    ).fetchall()
    assert after == before
    assert await _retry_once(client_for, sessions_for, admin_sql, doc_id) == [1]


async def test_a_deferred_run_after_the_last_attempt_is_never_relabelled(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    """Negative: a `waiting` stage whose scheduled job vanished, attempts used up. The mark goes
    on the last attempt; the deferral after it stays `deferred` (not an attempt)."""
    doc_id = await new_doc()
    _runs_rows(
        admin_sql,
        doc_id,
        "parse",
        [("retrying", "TimeoutError")] * MAX + [("deferred", "ProviderPaused")],
    )
    _lost(admin_sql, doc_id, "received", "waiting")
    await maintenance.sweep(sessions_for("maintenance"), grace_s=60, max_attempts=MAX)
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)
    assert [r[3:] for r in _runs(admin_sql, doc_id)][-2:] == [
        ("dead", "TimeoutError"),
        ("deferred", "ProviderPaused"),
    ]


async def test_a_requeued_stage_keeps_its_runs(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    """Negative: with attempts left the sweeper requeues and writes no mark, even on a stale
    success, so the next attempt still counts after it."""
    doc_id = await new_doc()
    _runs_rows(admin_sql, doc_id, "parse", [("retrying", "TimeoutError"), ("succeeded", None)])
    _lost(admin_sql, doc_id, "received", "ok")
    await maintenance.sweep(sessions_for("maintenance"), grace_s=60, max_attempts=MAX)
    assert _doc(admin_sql, doc_id) == ("received", "ok", None, 1)
    assert [j[2] for j in _jobs(admin_sql, doc_id)] == ["todo"]
    assert [r[3] for r in _runs(admin_sql, doc_id)] == ["retrying", "succeeded"]


async def test_a_stalled_job_that_died_before_its_run_leaves_a_dead_mark(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    client_for: ClientFor,
    db: Db,
    admin_sql: psycopg.Connection,
) -> None:
    """Follow-up 140 in `maintenance._handle_stalled_job`: its job stalled on the last attempt
    before its stage run committed, so no run is `running`. The handler marks the stage's last
    recorded attempt as the sweeper does, so a manual retry starts again at attempt 1."""
    doc_id = await new_doc()
    _runs_rows(admin_sql, doc_id, "parse", [("retrying", "TimeoutError")] * (MAX - 1))
    _fake_stalled(admin_sql, doc_id, attempts=MAX - 1)
    app = queue.create_app(libpq_dsn(db.url("maintenance")))
    async with app.open_async():
        await maintenance.handle_stalled(
            app, sessions_for("maintenance"), NO_WAIT, seconds_since_heartbeat=60
        )
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)
    assert await _retry_once(client_for, sessions_for, admin_sql, doc_id) == [1]
    assert [r[3:] for r in _runs(admin_sql, doc_id)][MAX - 2] == ("dead", "TimeoutError")


async def test_a_stalled_job_after_a_stale_success_gets_a_marker_run(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
) -> None:
    """Negative: the stalled-job handler never rewrites a finished run either. Its last
    recorded attempt is a stale success; it stays, and a `SweptDead` marker follows it."""
    doc_id = await new_doc()
    _runs_rows(
        admin_sql,
        doc_id,
        "parse",
        [("retrying", "TimeoutError")] * (MAX - 2) + [("succeeded", None)],
    )
    _fake_stalled(admin_sql, doc_id, attempts=MAX - 1)
    app = queue.create_app(libpq_dsn(db.url("maintenance")))
    async with app.open_async():
        await maintenance.handle_stalled(
            app, sessions_for("maintenance"), NO_WAIT, seconds_since_heartbeat=60
        )
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)
    assert [r[2:] for r in _runs(admin_sql, doc_id)][-2:] == [
        (MAX - 1, "succeeded", None),
        (MAX, "dead", "SweptDead"),
    ]


# -- one policy per stage everywhere (follow-up 265) -------------------------------------------


async def _stalled_at(
    admin: psycopg.Connection,
    sessions_for: SessionsFor,
    doc_id: UUID,
    stage: str,
    runs: int,
) -> None:
    """The document waits at `stage`'s start; its job is taken by a dead worker after `runs`
    attempts, the last one still `running`."""
    if stage == "deliver":
        admin.execute(
            "DELETE FROM procrastinate_jobs WHERE args->>'document_id' = %s", (str(doc_id),)
        )
        admin.execute("UPDATE documents SET position = 'accepted' WHERE id = %s", (doc_id,))
        async with tenant_session(sessions_for("api"), TENANT_A) as session, session.begin():
            await queue.enqueue(session, "deliver", doc_id, 1)
    _runs_rows(admin, doc_id, stage, [("retrying", "TimeoutError")] * (runs - 1))
    admin.execute(
        "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt)"
        " VALUES (%s, %s, 1, %s, %s)",
        (TENANT_A, doc_id, stage, runs),
    )
    _fake_stalled(admin, doc_id, attempts=runs - 1)


async def test_the_stalled_handler_caps_each_stage_by_its_own_policy(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    db: Db,
    admin_sql: psycopg.Connection,
) -> None:
    """With no override the handler uses the stage's own policy, as its worker's runner and the
    sweeper do: a stalled deliver job on its 5th attempt is retried (deliver has 10), a stalled
    parse job on its 5th is the last (parse has 5) and its stage goes dead."""
    deliver_doc, parse_doc = await new_doc(), await new_doc()
    await _stalled_at(admin_sql, sessions_for, deliver_doc, "deliver", 5)
    await _stalled_at(admin_sql, sessions_for, parse_doc, "parse", 5)
    app = queue.create_app(libpq_dsn(db.url("maintenance")))
    async with app.open_async():
        assert (
            await maintenance.handle_stalled(
                app, sessions_for("maintenance"), seconds_since_heartbeat=60
            )
            >= 2
        )
    assert _doc(admin_sql, deliver_doc)[:2] == ("accepted", "ok")
    assert [(j[0], j[2]) for j in _jobs(admin_sql, deliver_doc)] == [("deliver", "todo")]
    assert _doc(admin_sql, parse_doc) == ("received", "dead", "parse", 1)
    assert [j[2] for j in _jobs(admin_sql, parse_doc)] == ["failed"]


async def test_the_deliver_stage_work_gets_the_deliver_policy(sessions_for: SessionsFor) -> None:
    """Deliver buries its rows when its runner won't retry, so its policy must be the runner's:
    without one passed in, `stage_work` gives it the deliver stage's own."""
    async with worker.stage_work(
        "deliver", service_settings("deliver"), sessions_for("deliver")
    ) as work:
        assert isinstance(work, DeliverStage)
        assert work.policy.max_attempts == queue.retry_policy("deliver").max_attempts == 10


@pytest.mark.parametrize("stage", ["parse", "deliver"])
async def test_a_stage_worker_runs_with_its_stage_policy(
    stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`worker.run` gives the runner, the queue's retry and the stage work one policy, the
    stage's own (follow-up 265). Nothing connects: settings, the stage work and the worker loop
    are stand-ins."""
    seen: dict[str, Any] = {}

    @asynccontextmanager
    async def fake_work(
        name: str, settings: object, sessions: object, policy: RetryPolicy | None = None
    ) -> AsyncIterator[Callable[[StageJob], Awaitable[StageResult]]]:
        seen["work"] = policy

        async def work(job: StageJob) -> StageResult:
            raise AssertionError("never called")

        yield work

    def fake_register(app: object, name: str, runner: StageRunner, policy: RetryPolicy) -> None:
        seen["runner"], seen["queue"] = runner.policy, policy

    async def no_worker(app: object, queues: list[str], concurrency: int) -> None:
        seen["queues"] = queues

    monkeypatch.setattr(
        worker,
        "load_settings",
        lambda role: SimpleNamespace(
            log_format="text", database_url="postgresql+psycopg://nobody@127.0.0.1:1/none"
        ),
    )
    monkeypatch.setattr(worker.logs, "configure", lambda *a, **k: None)
    monkeypatch.setattr(worker.observability, "init", lambda *a, **k: None)
    monkeypatch.setattr(worker, "stage_work", fake_work)
    monkeypatch.setattr(worker.queue, "register_stage", fake_register)
    monkeypatch.setattr(worker.queue, "run_worker", no_worker)
    await worker.run(stage, 1)
    assert seen["queues"] == [stage]
    assert seen["work"] is seen["runner"] is seen["queue"]
    expected = queue.retry_policy(stage)
    assert (seen["runner"].max_attempts, seen["runner"].base_s, seen["runner"].cap_s) == (
        expected.max_attempts,
        expected.base_s,
        expected.cap_s,
    )


async def test_the_maintenance_worker_schedules_the_backlog_ages_and_per_stage_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Follow-up 257: the `queue_age` periodic task runs `maintenance.queue_age` (the stage alert
    and the IMAP and Sheets backlogs), and `sweep` and `stalled` run with no override, so each
    stage is capped by its own policy. Follow-up 540: `rate_limits` prunes ended rate-limit
    counters on `maintenance.RATE_LIMIT_CRON` (the runbook's "hourly at :41"). Follow-up 174:
    `drive_revokes` ends every tenant's queued Drive revokes past their deadline every 5
    minutes (the deadline is on each row, migration 0034). Follow-up 168: `sheets_revokes`
    prunes finished Sheets revokes hourly at :53 with the 30-day keep and the 10 000-row cap."""
    tasks: dict[str, Callable[[], Awaitable[object]]] = {}
    crons: dict[str, str] = {}
    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(
        worker.queue,
        "register_periodic",
        lambda app, name, cron, run: (tasks.__setitem__(name, run), crons.__setitem__(name, cron)),
    )

    async def fake_queue_age(sessions: object) -> list[object]:
        calls.append(("queue_age", sessions))
        return []

    async def fake_sweep(sessions: object, **kwargs: object) -> None:
        calls.append(("sweep", kwargs.get("max_attempts")))

    async def fake_stalled(app: object, sessions: object, policy: object = None) -> int:
        calls.append(("stalled", policy))
        return 0

    async def fake_prune(sessions: object) -> int:
        calls.append(("rate_limits", sessions))
        return 0

    async def fake_expire(sessions: object) -> list[object]:
        calls.append(("drive_revokes", sessions))
        return []

    async def fake_prune_revokes(
        sessions: object,
        keep_s: int = worker.maintenance.SHEETS_REVOKE_KEEP_S,
        max_rows: int = worker.maintenance.SHEETS_REVOKE_PRUNE_MAX_ROWS,
    ) -> int:
        calls.append(("sheets_revokes", (sessions, keep_s, max_rows)))
        return 0

    monkeypatch.setattr(worker.maintenance, "queue_age", fake_queue_age)
    monkeypatch.setattr(worker.maintenance, "prune_rate_limits", fake_prune)
    monkeypatch.setattr(worker.maintenance, "sweep", fake_sweep)
    monkeypatch.setattr(worker.maintenance, "handle_stalled", fake_stalled)
    monkeypatch.setattr(worker.maintenance, "expire_drive_revokes", fake_expire)
    monkeypatch.setattr(worker.maintenance, "prune_sheets_revokes", fake_prune_revokes)
    sessions = object()
    worker.register_maintenance(object(), sessions)  # type: ignore[arg-type]
    assert set(tasks) == {
        "sweep",
        "stalled",
        "cleanup",
        "queue_age",
        "rate_limits",
        "drive_revokes",
        "sheets_revokes",
    }
    assert crons["rate_limits"] == worker.maintenance.RATE_LIMIT_CRON == "41 * * * *"
    assert crons["drive_revokes"] == worker.maintenance.DRIVE_REVOKE_EXPIRY_CRON == "*/5 * * * *"
    assert crons["sheets_revokes"] == worker.maintenance.SHEETS_REVOKE_PRUNE_CRON == "53 * * * *"
    for name in ("queue_age", "sweep", "stalled", "rate_limits", "drive_revokes", "sheets_revokes"):
        await tasks[name]()
    assert calls == [
        ("queue_age", sessions),
        ("sweep", None),
        ("stalled", None),
        ("rate_limits", sessions),
        ("drive_revokes", sessions),
        ("sheets_revokes", (sessions, 30 * 86_400, 10_000)),
    ]
