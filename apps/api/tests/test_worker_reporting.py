"""Follow-up 151: the worker's runner reports a dead stage through the runner's public `on_dead`
hook (no override of a private method), and every periodic maintenance task that raises out of
itself is reported with `capture_task_failure` and raised again. No database: the maintenance
functions and `queue.register_periodic` are fakes (the runner's own path, against Postgres, is
`test_observability.py::test_a_dead_stage_is_reported_once_and_a_retry_never`)."""

from collections.abc import Awaitable, Callable

import pytest

from intake_api import maintenance, observability, queue, worker
from intake_api.stages import StageRunner


async def _no_work(job: object) -> object:
    raise AssertionError("never run")


def test_the_worker_runner_reports_dead_through_its_public_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "_record_failure" not in vars(worker.ReportingStageRunner)
    runner = worker.ReportingStageRunner("parse", _no_work, object())  # type: ignore[arg-type]
    assert runner.on_dead is not None
    reported: list[BaseException] = []
    # Looked up when called: a replaced `capture_dead` is the one used.
    monkeypatch.setattr(observability, "capture_dead", reported.append)
    error = TimeoutError("x")
    runner._report_dead(error)
    assert reported == [error]


def test_a_hook_given_to_the_worker_runner_is_kept() -> None:
    seen: list[BaseException] = []
    runner = worker.ReportingStageRunner(
        "parse",
        _no_work,  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        on_dead=seen.append,
    )
    assert runner.on_dead == seen.append
    # The plain runner still has none: only the worker reports.
    assert StageRunner("parse", _no_work, object()).on_dead is None  # type: ignore[arg-type]


def _registered(
    monkeypatch: pytest.MonkeyPatch, *, inventory: object | None = None
) -> dict[str, Callable[[], Awaitable[object]]]:
    tasks: dict[str, Callable[[], Awaitable[object]]] = {}
    monkeypatch.setattr(
        queue,
        "register_periodic",
        lambda app, name, cron, run: tasks.__setitem__(name, run),
    )
    worker.register_maintenance(
        object(),  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        inventory=inventory,  # type: ignore[arg-type]
    )
    return tasks


@pytest.mark.parametrize(
    ("task", "function"),
    [
        ("sweep", "sweep"),
        ("stalled", "handle_stalled"),
        ("cleanup", "cleanup"),
        ("queue_age", "queue_age"),
        ("rate_limits", "prune_rate_limits"),
        ("orphans", "sweep_orphan_buckets"),
    ],
)
async def test_a_periodic_task_that_raises_is_reported_and_raised_again(
    monkeypatch: pytest.MonkeyPatch, task: str, function: str
) -> None:
    error = RuntimeError("database went away")

    async def broken(*args: object, **kwargs: object) -> None:
        raise error

    reported: list[tuple[BaseException, str]] = []
    monkeypatch.setattr(maintenance, function, broken)
    monkeypatch.setattr(
        observability, "capture_task_failure", lambda exc, name: reported.append((exc, name))
    )
    tasks = _registered(monkeypatch, inventory=object())
    with pytest.raises(RuntimeError) as raised:
        await tasks[task]()
    assert raised.value is error
    assert reported == [(error, task)]


async def test_a_periodic_task_that_succeeds_reports_nothing_and_keeps_its_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fine(sessions: object) -> list[str]:
        return ["ok"]

    reported: list[object] = []
    monkeypatch.setattr(maintenance, "queue_age", fine)
    monkeypatch.setattr(
        observability, "capture_task_failure", lambda exc, name: reported.append(name)
    )
    tasks = _registered(monkeypatch)
    assert "orphans" not in tasks  # no inventory: no orphan sweep scheduled
    assert await tasks["queue_age"]() == ["ok"]
    assert reported == []


async def test_a_failure_streak_is_reported_once_until_a_pass_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # sweep, stalled and queue_age run every minute: a persistent fault must not send an event
    # a minute (Sentry's free plan, and the process's hourly cap shared with dead stages).
    outcomes = iter(["fail", "fail", "fail", "ok", "fail", "fail"])

    async def flaky(sessions: object) -> str:
        if next(outcomes) == "fail":
            raise RuntimeError("missing grant")
        return "ok"

    reported: list[str] = []
    monkeypatch.setattr(maintenance, "queue_age", flaky)
    monkeypatch.setattr(
        observability, "capture_task_failure", lambda exc, name: reported.append(name)
    )
    run = _registered(monkeypatch)["queue_age"]
    for _ in range(3):
        with pytest.raises(RuntimeError):
            await run()
    assert reported == ["queue_age"]  # three failures in a row: one report
    assert await run() == "ok"
    for _ in range(2):
        with pytest.raises(RuntimeError):
            await run()
    assert reported == ["queue_age", "queue_age"]  # a new streak after a success


async def test_each_task_keeps_its_own_streak(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("x")

    reported: list[str] = []
    monkeypatch.setattr(maintenance, "queue_age", broken)
    monkeypatch.setattr(maintenance, "sweep", broken)
    monkeypatch.setattr(
        observability, "capture_task_failure", lambda exc, name: reported.append(name)
    )
    tasks = _registered(monkeypatch)
    for name in ("queue_age", "sweep", "queue_age", "sweep"):
        with pytest.raises(RuntimeError):
            await tasks[name]()
    assert reported == ["queue_age", "sweep"]


async def test_a_report_that_fails_keeps_the_tasks_own_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    error = RuntimeError("the task's own fault")

    async def broken(sessions: object) -> None:
        raise error

    def capture(exc: BaseException, name: str) -> None:
        raise ValueError("sentry broke")

    monkeypatch.setattr(maintenance, "queue_age", broken)
    monkeypatch.setattr(observability, "capture_task_failure", capture)
    with caplog.at_level("WARNING", logger=worker.__name__), pytest.raises(RuntimeError) as raised:
        await _registered(monkeypatch)["queue_age"]()
    assert raised.value is error
    assert "task-failure report failed (ValueError)" in caplog.text


async def test_a_cancelled_task_is_not_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    async def cancelled(sessions: object) -> None:
        raise asyncio.CancelledError

    reported: list[object] = []
    monkeypatch.setattr(maintenance, "queue_age", cancelled)
    monkeypatch.setattr(
        observability, "capture_task_failure", lambda exc, name: reported.append(name)
    )
    with pytest.raises(asyncio.CancelledError):
        await _registered(monkeypatch)["queue_age"]()
    assert reported == []
