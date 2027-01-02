"""Free probes (follow-up 118; proposed ADR 0015 amendment of 2026-12-29, off by default): a
probe of a paused provider whose call fails transiently defers its document to the next pause's
end instead of using an attempt, a bounded number of times per generation. Real Postgres and
object store, scripted providers only: no model is called."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api import worker
from intake_api.blobstore import S3BlobStore
from intake_api.containment import (
    PROBE_FAILED,
    RESUME_JITTER_S,
    ProviderPauses,
    Ticket,
    backoff_s,
)
from intake_api.extract import ExtractStage, free_probes_used, spent_today
from intake_api.providers import (
    Completion,
    FakeProvider,
    ModelRequest,
    ProviderConfig,
    ProviderRouter,
    ProviderUnavailableError,
    SpendGuard,
    fake_config,
)
from intake_api.queue import JobInfo
from intake_api.settings import Settings
from intake_api.stages import Outcome, StageRunner, attempts_used
from intake_api.tenancy import tenant_session
from tests.conftest import TENANT_A, SessionsFor, service_settings
from tests.test_containment import (  # noqa: F401 (fixtures)
    _extract_runs,
    _name,
    _pause,
    _row,
    _unavailable,
    extract_sessions,
)
from tests.test_deferral import _run_as_worker
from tests.test_extract import GOOD, Parsed, parsed  # noqa: F401 (fixture)
from tests.test_parse import new_upload, runner_for  # noqa: F401 (fixtures)
from tests.test_queue import NO_WAIT, _doc, new_doc  # noqa: F401 (fixture)

pytestmark = pytest.mark.anyio

Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
def free_stage(
    extract_sessions: Sessions,  # noqa: F811
    store_for: Callable[[str], S3BlobStore],
) -> Callable[..., StageRunner]:
    def make(
        provider: Any, *, free_probes: int, pauses: ProviderPauses | None = None
    ) -> StageRunner:
        stage = ExtractStage(
            store_for("extract"),
            ProviderRouter([provider]),
            SpendGuard(
                per_run_cap_usd=0,  # type: ignore[arg-type]
                per_day_cap_usd=0,  # type: ignore[arg-type]
                spent_today=spent_today(extract_sessions),
            ),
            extract_sessions,
            pipeline_version="test",
            pauses=pauses or ProviderPauses(extract_sessions),
            free_probes=free_probes,
        )
        # NO_WAIT: 3 attempts, no backoff.
        return StageRunner("extract", stage, extract_sessions, NO_WAIT)

    return make


def _end_pause(admin: psycopg.Connection, provider: str) -> None:
    """The pause the last failed probe set has run out: the next caller probes."""
    admin.execute(
        "UPDATE provider_pauses SET paused_until = now() - interval '1 second' WHERE provider = %s",
        (provider,),
    )


def _todo_job(admin: psycopg.Connection, doc_id: UUID) -> Any:
    return admin.execute(
        "SELECT scheduled_at FROM procrastinate_jobs WHERE args->>'document_id' = %s"
        " AND queue_name = 'extract' AND status = 'todo'",
        (str(doc_id),),
    ).fetchone()


async def _step(runner: StageRunner, admin: psycopg.Connection, doc_id: UUID) -> Outcome:
    """One extract run: the document's waiting job if a deferral left one, else as a queue
    retry of the failed job would run it."""
    if _todo_job(admin, doc_id) is not None:
        return await _run_as_worker(runner, admin, doc_id)
    return await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1)


async def _used(sessions: Sessions, doc_id: UUID) -> tuple[int, int]:
    """(attempts used, free probes used) at generation 1."""
    async with tenant_session(sessions, TENANT_A) as session, session.begin():
        return (
            await attempts_used(session, doc_id, 1, "extract"),
            await free_probes_used(session, doc_id, 1),
        )


# -- the setting -------------------------------------------------------------------------------


def test_free_probes_are_off_by_default_as_adr_0015_decides() -> None:
    assert Settings.model_fields["extract_free_probes"].default == 0
    assert ExtractStage.__dataclass_fields__["free_probes"].default == 0


async def test_a_negative_number_of_free_probes_is_refused(
    extract_sessions: Sessions,  # noqa: F811
) -> None:
    with pytest.raises(ValidationError):
        Settings(extract_free_probes=-1)
    with pytest.raises(ValueError, match="free_probes"):
        ExtractStage(
            None,  # type: ignore[arg-type]
            ProviderRouter([FakeProvider(fake_config(_name()), [])]),
            None,  # type: ignore[arg-type]
            extract_sessions,
            free_probes=-1,
        )


# -- off: unchanged ----------------------------------------------------------------------------


async def test_with_free_probes_off_a_failed_probe_is_an_attempt(
    parsed: Parsed,  # noqa: F811
    free_stage: Callable[..., StageRunner],
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    name = _name()
    doc = await parsed()
    _pause(admin_sql, name, -1)
    fake = FakeProvider(fake_config(name), [_unavailable(name)])
    runner = free_stage(fake, free_probes=0)
    with pytest.raises(ProviderUnavailableError):
        await _step(runner, admin_sql, doc)
    assert _doc(admin_sql, doc) == ("parsed", "retrying", "extract", 1)
    assert await _used(extract_sessions, doc) == (1, 0)
    assert _row(admin_sql, name)["pauses"] == 2  # type: ignore[index]


# -- on ----------------------------------------------------------------------------------------


async def test_a_document_survives_failed_probes_then_extracts_when_the_provider_returns(
    parsed: Parsed,  # noqa: F811
    free_stage: Callable[..., StageRunner],
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """More failed probes than the document has attempts (NO_WAIT: 3), none of them an attempt:
    without free probes this document would be dead after the third."""
    name, probes = _name(), 4
    doc = await parsed()
    _pause(admin_sql, name, -1)
    fake = FakeProvider(fake_config(name), [_unavailable(name) for _ in range(probes)] + [GOOD])
    runner = free_stage(fake, free_probes=probes)
    for i in range(probes):
        assert await _step(runner, admin_sql, doc) is Outcome.DEFERRED
        assert _doc(admin_sql, doc) == ("parsed", "waiting", "extract", 1)
        assert _extract_runs(admin_sql, doc)[-1][1:] == ("deferred", PROBE_FAILED)
        assert await _used(extract_sessions, doc) == (0, i + 1)
        row = _row(admin_sql, name)
        # The pause still backs off: each failed probe is the next pause in a row.
        assert row is not None and row["pauses"] == i + 2 and row["probe_token"] is None
        wait = (row["paused_until"] - row["now"]).total_seconds()
        assert backoff_s(i + 2) - 5 <= wait <= backoff_s(i + 2)
        # Rescheduled for the new pause's end, plus jitter.
        job = _todo_job(admin_sql, doc)
        assert job is not None
        late = job[0] - row["paused_until"]
        assert timedelta(0) <= late <= timedelta(seconds=RESUME_JITTER_S)
        _end_pause(admin_sql, name)
    assert await _step(runner, admin_sql, doc) is Outcome.SUCCEEDED
    assert _doc(admin_sql, doc)[1] == "ok"
    # Every probe was a real call, recorded; the success cleared the pause.
    assert len(fake.requests) == probes + 1
    assert _row(admin_sql, name)["paused_until"] is None  # type: ignore[index]
    assert await _used(extract_sessions, doc) == (1, probes)


async def test_the_bound_stops_a_document_probing_for_ever(
    parsed: Parsed,  # noqa: F811
    free_stage: Callable[..., StageRunner],
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """Negative: a provider that never comes back. After its free probes each failed probe is
    an attempt again, and the document goes dead after its attempts (NO_WAIT: 3)."""
    name, free = _name(), 2
    doc = await parsed()
    _pause(admin_sql, name, -1)
    fake = FakeProvider(fake_config(name), [_unavailable(name) for _ in range(20)])
    runner = free_stage(fake, free_probes=free)
    for _ in range(free):
        assert await _step(runner, admin_sql, doc) is Outcome.DEFERRED
        _end_pause(admin_sql, name)
    for attempt in range(1, NO_WAIT.max_attempts + 1):
        with pytest.raises(ProviderUnavailableError):
            await _step(runner, admin_sql, doc)
        _end_pause(admin_sql, name)
        if attempt < NO_WAIT.max_attempts:
            assert _doc(admin_sql, doc)[1] == "retrying"
            assert await _used(extract_sessions, doc) == (attempt, free)
    assert _doc(admin_sql, doc) == ("parsed", "dead", "extract", 1)
    assert len(fake.requests) == free + NO_WAIT.max_attempts
    outcomes = [r[1:] for r in _extract_runs(admin_sql, doc)]
    assert outcomes.count(("deferred", PROBE_FAILED)) == free
    # The dead mark starts the count again: a manual retry would get a fresh set.
    assert await _used(extract_sessions, doc) == (0, 0)


async def test_a_429_on_a_probe_defers_as_before_and_uses_no_free_probe(
    parsed: Parsed,  # noqa: F811
    free_stage: Callable[..., StageRunner],
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    name = _name()
    doc = await parsed()
    _pause(admin_sql, name, -1)
    fake = FakeProvider(fake_config(name), [_unavailable(name, status=429, retry_after=120)])
    runner = free_stage(fake, free_probes=3)
    assert await _step(runner, admin_sql, doc) is Outcome.DEFERRED
    assert _extract_runs(admin_sql, doc)[-1][1:] == ("deferred", "ProviderUnavailableError")
    assert await _used(extract_sessions, doc) == (0, 0)


async def test_a_failure_that_is_not_the_probe_is_still_an_attempt(
    parsed: Parsed,  # noqa: F811
    free_stage: Callable[..., StageRunner],
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """Negative: only a probe is free. A failure with the provider not paused (one that counts
    towards a pause) keeps its normal handling."""
    name = _name()
    doc = await parsed()
    fake = FakeProvider(fake_config(name), [_unavailable(name)])
    runner = free_stage(fake, free_probes=3)
    with pytest.raises(ProviderUnavailableError):
        await _step(runner, admin_sql, doc)
    assert _doc(admin_sql, doc)[1] == "retrying"
    assert await _used(extract_sessions, doc) == (1, 0)


class _BrokenPauses(ProviderPauses):
    async def failed(self, ticket: Ticket, exc: ProviderUnavailableError) -> None:
        raise RuntimeError("bookkeeping down")


async def test_when_the_pause_cannot_record_the_failure_the_probe_is_an_attempt(
    parsed: Parsed,  # noqa: F811
    free_stage: Callable[..., StageRunner],
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """Negative: no new pause end known, so no deferral; the conservative side is an attempt."""
    name = _name()
    doc = await parsed()
    _pause(admin_sql, name, -1)
    fake = FakeProvider(fake_config(name), [_unavailable(name)])
    runner = free_stage(fake, free_probes=3, pauses=_BrokenPauses(extract_sessions))
    with pytest.raises(ProviderUnavailableError):
        await _step(runner, admin_sql, doc)
    assert _doc(admin_sql, doc)[1] == "retrying"
    assert await _used(extract_sessions, doc) == (1, 0)


async def test_a_success_wakes_a_document_deferred_by_a_free_probe(
    parsed: Parsed,  # noqa: F811
    free_stage: Callable[..., StageRunner],
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    name = _name()
    doc = await parsed()
    _pause(admin_sql, name, -1, pauses=6)  # the next pause is long: backoff_s(7)
    fake = FakeProvider(fake_config(name), [_unavailable(name)])
    pauses = ProviderPauses(extract_sessions)
    runner = free_stage(fake, free_probes=1, pauses=pauses)
    assert await _step(runner, admin_sql, doc) is Outcome.DEFERRED
    before = _todo_job(admin_sql, doc)[0]
    # Another caller's success clears the pause (say the provider answered a later call).
    await pauses.answered(Ticket(name), cap=1)
    after = _todo_job(admin_sql, doc)[0]
    assert after < before
    assert (before - after).total_seconds() > backoff_s(7) - 2 * RESUME_JITTER_S


# -- review fixes (wave 17): cases the first tests left open ---------------------------------


@dataclass
class _TakenOverDuringTheCall:
    """A probe whose lease another caller takes over while its call runs (as after a call that
    outlived the lease), then fails: the scripted takeover writes a new probe token."""

    config: ProviderConfig
    admin: psycopg.Connection
    token: UUID = field(default_factory=uuid4)
    requests: list[ModelRequest] = field(default_factory=list)

    async def complete(self, request: ModelRequest) -> Completion:
        self.requests.append(request)
        self.admin.execute(
            "UPDATE provider_pauses SET probe_token = %s, probe_until = now() + interval '5 min'"
            " WHERE provider = %s",
            (self.token, self.config.name),
        )
        raise _unavailable(self.config.name)


async def test_a_probe_whose_lease_was_taken_over_is_an_attempt_when_it_fails(
    parsed: Parsed,  # noqa: F811
    free_stage: Callable[..., StageRunner],
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """Negative: by the time its call fails the ticket is no longer the probe (`failed` returns
    None), so no free probe is used even with some left; the new holder keeps its lease."""
    name = _name()
    doc = await parsed()
    _pause(admin_sql, name, -1)
    provider = _TakenOverDuringTheCall(fake_config(name), admin_sql)
    runner = free_stage(provider, free_probes=3)
    with pytest.raises(ProviderUnavailableError):
        await _step(runner, admin_sql, doc)
    assert len(provider.requests) == 1
    assert _doc(admin_sql, doc) == ("parsed", "retrying", "extract", 1)
    assert await _used(extract_sessions, doc) == (1, 0)
    assert PROBE_FAILED not in [r[2] for r in _extract_runs(admin_sql, doc)]
    row = _row(admin_sql, name)
    assert row is not None and row["probe_token"] == provider.token


async def test_a_failed_probe_with_no_http_status_is_a_free_probe(
    parsed: Parsed,  # noqa: F811
    free_stage: Callable[..., StageRunner],
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """A timeout or connection failure has no status (None, not 429): it is a free probe."""
    name = _name()
    doc = await parsed()
    _pause(admin_sql, name, -1)
    fake = FakeProvider(fake_config(name), [_unavailable(name, status=None)])
    runner = free_stage(fake, free_probes=1)
    assert await _step(runner, admin_sql, doc) is Outcome.DEFERRED
    assert _extract_runs(admin_sql, doc)[-1][1:] == ("deferred", PROBE_FAILED)
    assert await _used(extract_sessions, doc) == (0, 1)
    row = _row(admin_sql, name)
    assert row is not None and row["pauses"] == 2 and row["last_status"] is None


@pytest.mark.parametrize("free", [0, 5])
async def test_the_extract_worker_builds_its_stage_with_the_setting(
    sessions_for: SessionsFor, monkeypatch: pytest.MonkeyPatch, free: int
) -> None:
    """`INTAKE_EXTRACT_FREE_PROBES` reaches the stage the worker runs (scripted provider; no
    provider keys are loaded)."""
    name = _name()
    monkeypatch.setattr(worker, "load_provider_settings", lambda _service: object())
    monkeypatch.setattr(
        worker, "load_providers", lambda _settings: [FakeProvider(fake_config(name), [])]
    )
    monkeypatch.setattr(
        worker,
        "spend_guard",
        lambda _settings, spent: SpendGuard(
            per_run_cap_usd=Decimal(0), per_day_cap_usd=Decimal(0), spent_today=spent
        ),
    )
    settings = service_settings("extract", extract_mode="image", extract_free_probes=free)
    async with worker.stage_work("extract", settings, sessions_for("extract")) as work:
        assert isinstance(work, ExtractStage)
        assert work.free_probes == free
