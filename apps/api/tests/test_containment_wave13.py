"""Containment follow-ups of wave 13 (S2.3, ADR 0015): the slot lease heartbeat (follow-up 179),
waking the documents waiting on a pause (178), the spend hold kept until the end of its UTC day
(213, migration 0027), the per-run cap kept for the worker's life as ADR 0015 says (177 stays
open) and the Retry-After header on a per-day quota (314). Real Postgres, scripted providers
only: no model is called."""

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import format_datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api.blobstore import S3BlobStore
from intake_api.containment import (
    PROBE_LEASE_S,
    QUOTA_WAIT_DEFAULT_S,
    SLOT_LEASE_S,
    SLOT_RENEW_S,
    WAKE_JITTER_S,
    WAKE_STEP_S,
    ProviderBulkhead,
    ProviderPauses,
    Ticket,
    quota_pause_s,
)
from intake_api.extract import SPEND_HOLD_S, DatabaseSpend, ExtractStage, spent_today
from intake_api.providers import (
    MAX_RETRY_AFTER_S,
    FakeProvider,
    ProviderRouter,
    ProviderUnavailableError,
    SpendGuard,
    _quota_details,
    _retry_after,
    fake_config,
)
from intake_api.queue import Deferred
from intake_api.stages import Outcome, StageRunner
from tests.test_containment import (  # noqa: F401 (fixtures)
    RECORDED_DAILY_429,
    GatedProvider,
    _extract_runs,
    _name,
    _pause,
    _run,
    extract_sessions,
    pauses,
    stage_for,
)
from tests.test_deferral import _run_as_worker
from tests.test_extract import GOOD, Parsed, parsed  # noqa: F401 (fixture)
from tests.test_parse import new_upload, runner_for  # noqa: F401 (fixtures)
from tests.test_providers import gemini, request
from tests.test_queue import NO_WAIT, new_doc  # noqa: F401 (fixture)

pytestmark = pytest.mark.anyio

Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture(autouse=True)
def _no_spend_hold_left_behind(admin_sql: psycopg.Connection) -> Iterator[None]:
    """Holds now last the day: one left behind would make every later $0-cap test defer."""
    admin_sql.execute("DELETE FROM model_spend_reservations")
    yield
    admin_sql.execute("DELETE FROM model_spend_reservations")


@pytest.fixture
def no_waiting_extract_jobs(admin_sql: psycopg.Connection) -> None:
    """Earlier tests leave extract jobs scheduled ahead; the wake goes soonest first, so they
    would take the stagger's first places. Cancel them (their tests are over)."""
    admin_sql.execute(
        "UPDATE procrastinate_jobs SET status = 'cancelled' WHERE queue_name = 'extract'"
        " AND status = 'todo' AND scheduled_at IS NOT NULL"
    )


def _lease(admin: psycopg.Connection, provider: str) -> tuple[Any, ...] | None:
    return admin.execute(
        "SELECT lease_token, lease_until, now() FROM provider_slots"
        " WHERE provider = %s AND slot = 0",
        (provider,),
    ).fetchone()


def _scheduled(admin: psycopg.Connection, doc_id: UUID) -> datetime:
    row = admin.execute(
        "SELECT scheduled_at FROM procrastinate_jobs WHERE args->>'document_id' = %s"
        " AND queue_name = 'extract' AND status = 'todo'",
        (str(doc_id),),
    ).fetchone()
    assert row is not None
    return row[0]  # type: ignore[no-any-return]


def _db_now(admin: psycopg.Connection) -> datetime:
    row = admin.execute("SELECT now()").fetchone()
    assert row is not None
    return row[0]  # type: ignore[no-any-return]


# -- 179: the slot lease heartbeat -------------------------------------------------------------


def test_a_slot_lease_is_short_and_renewed_well_before_it_ends() -> None:
    """The first values: a lease well under the 300 s stage timeout, three beats per lease."""
    assert SLOT_LEASE_S < PROBE_LEASE_S  # the stage timeout, the lease's old length
    assert 3 * SLOT_RENEW_S <= SLOT_LEASE_S


@pytest.mark.parametrize(("lease_s", "renew_s"), [(1.0, 1.0), (1.0, 2.0), (1.0, 0.0)])
def test_a_renewal_after_the_lease_ends_is_refused(lease_s: float, renew_s: float) -> None:
    with pytest.raises(ValueError, match="renewed"):
        ProviderBulkhead(lease_s=lease_s, renew_s=renew_s)


async def test_a_held_slot_is_renewed_while_the_call_runs(
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    config = replace(fake_config(_name()), max_concurrency=1)
    bulkhead = ProviderBulkhead(lease_s=0.8, renew_s=0.2)
    async with bulkhead.slot(config, extract_sessions):
        first = _lease(admin_sql, config.name)
        assert first is not None
        # Past the first lease's end: only the heartbeat keeps it live.
        await asyncio.sleep(1.3)
        later = _lease(admin_sql, config.name)
        assert later is not None
        assert later[0] == first[0] and later[1] > first[1] and later[1] > later[2]
        # Another process still can't take it.
        with pytest.raises(Deferred) as busy:
            async with ProviderBulkhead(wait_s=0.2, poll_s=0.05).slot(config, extract_sessions):
                pytest.fail("took a slot whose lease the heartbeat keeps live")
        assert busy.value.reason == "ProviderBusy"
    assert _lease(admin_sql, config.name)[:2] == (None, None)  # type: ignore[index]
    for _ in range(100):  # the cancelled beat ends at its next await
        if not bulkhead._beats:
            break
        await asyncio.sleep(0.02)
    assert not bulkhead._beats  # the beat ended with the slot


async def test_a_dead_workers_slot_frees_itself_within_the_short_lease(
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """Negative (follow-up 179): a process killed mid-call stops renewing and never frees its
    slot; another process gets it once the short lease runs out, not after the stage timeout."""
    config = replace(fake_config(_name()), max_concurrency=1)
    dead = ProviderBulkhead(lease_s=0.6, renew_s=0.2)

    async def never_freed(sessions: Sessions, lease: Any) -> None:
        return None

    dead._free = never_freed  # type: ignore[method-assign]
    async with dead.slot(config, extract_sessions):
        for beat in list(dead._beats):  # the process dies: no more beats
            beat.cancel()
        await asyncio.sleep(0)
    started = asyncio.get_running_loop().time()
    async with ProviderBulkhead(wait_s=3, poll_s=0.05).slot(config, extract_sessions):
        waited = asyncio.get_running_loop().time() - started
    assert waited < 1.5


async def test_a_lease_taken_over_stops_the_heartbeat_and_is_left_alone(
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Negative: a lease that ran out and was taken over is never renewed by its old holder."""
    config = replace(fake_config(_name()), max_concurrency=1)
    bulkhead = ProviderBulkhead(lease_s=0.8, renew_s=0.15)
    other = uuid4()
    with caplog.at_level(logging.WARNING, logger="intake_api.containment"):
        async with bulkhead.slot(config, extract_sessions):
            admin_sql.execute(
                "UPDATE provider_slots SET lease_token = %s, lease_until = now() + interval"
                " '10 minutes' WHERE provider = %s AND slot = 0",
                (other, config.name),
            )
            before = _lease(admin_sql, config.name)
            await asyncio.sleep(0.5)
            after = _lease(admin_sql, config.name)
            assert before is not None and after is not None
            assert (after[0], after[1]) == (other, before[1])
            assert not bulkhead._beats  # the heartbeat stopped
    assert "provider slot lease lost" in caplog.text
    # The free on the way out matches the old token only: the new holder keeps its lease.
    assert _lease(admin_sql, config.name)[0] == other  # type: ignore[index]


async def test_a_failed_renewal_is_tried_again(
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Negative: the first two beats can't reach the database; the third renews the lease."""
    config = replace(fake_config(_name()), max_concurrency=1)
    bulkhead = ProviderBulkhead(lease_s=2.0, renew_s=0.15)
    opened = {"n": 0}

    def flaky() -> Any:
        opened["n"] += 1
        if opened["n"] in (2, 3):  # 1 is the lease itself; 2 and 3 are the first two beats
            raise ConnectionError("synthetic database blip")
        return extract_sessions()

    with caplog.at_level(logging.WARNING, logger="intake_api.containment"):
        async with bulkhead.slot(config, flaky):  # type: ignore[arg-type]
            first = _lease(admin_sql, config.name)
            await asyncio.sleep(0.6)
            later = _lease(admin_sql, config.name)
    assert first is not None and later is not None
    assert later[0] == first[0] and later[1] > first[1]
    assert caplog.text.count("provider slot renewal failed (ConnectionError)") == 2
    assert _lease(admin_sql, config.name)[:2] == (None, None)  # type: ignore[index]


# -- 178: waking the waiting documents ---------------------------------------------------------


async def test_a_probe_success_wakes_the_documents_waiting_on_it(
    no_waiting_extract_jobs: None,
    parsed: Parsed,  # noqa: F811
    stage_for: Callable[..., StageRunner],  # noqa: F811
    pauses: Callable[[], ProviderPauses],  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    gated = GatedProvider(fake_config(_name()))
    docs = [await parsed() for _ in range(3)]
    _pause(admin_sql, gated.config.name, -1)
    runner = stage_for(gated, pauses=pauses())
    probe = asyncio.create_task(_run(runner, docs[0]))
    for _ in range(200):
        if gated.calls == 1:
            break
        await asyncio.sleep(0.05)
    assert gated.calls == 1
    for doc in docs[1:]:
        assert await _run_as_worker(runner, admin_sql, doc) is Outcome.DEFERRED
    before = {doc: _scheduled(admin_sql, doc) for doc in docs[1:]}
    gated.gate.set()
    assert await probe is Outcome.SUCCEEDED
    # The wake runs after the stage's work returned (follow-up 472).
    assert isinstance(runner.work, ExtractStage)
    await runner.work.settle()
    now = _db_now(admin_sql)
    for doc in docs[1:]:
        woken = _scheduled(admin_sql, doc)
        # No cap: all in the first step, within the jitter, and earlier than the lease's end.
        assert woken < before[doc]
        assert (woken - now).total_seconds() <= WAKE_JITTER_S
        assert [r[1:] for r in _extract_runs(admin_sql, doc)] == [("deferred", "ProviderPaused")]
    # Woken, a document runs and calls: the pause is over.
    assert await _run_as_worker(runner, admin_sql, docs[1]) is Outcome.SUCCEEDED


async def test_waking_is_staggered_by_the_providers_cap(
    no_waiting_extract_jobs: None,
    parsed: Parsed,  # noqa: F811
    stage_for: Callable[..., StageRunner],  # noqa: F811
    pauses: Callable[[], ProviderPauses],  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """A cap of 1: one document per `WAKE_STEP_S`, not a herd. A pause of 10 min, cleared by a
    success: each is woken no later than its own schedule."""
    config = replace(fake_config(_name()), max_concurrency=1)
    docs = [await parsed() for _ in range(3)]
    _pause(admin_sql, config.name, 600)
    p = pauses()
    runner = stage_for(GatedProvider(config), pauses=p)
    for doc in docs:
        assert await _run_as_worker(runner, admin_sql, doc) is Outcome.DEFERRED
    await p.answered(Ticket(config.name), config.max_concurrency)
    now = _db_now(admin_sql)
    offsets = sorted((_scheduled(admin_sql, doc) - now).total_seconds() for doc in docs)
    for i, offset in enumerate(offsets):
        assert i * WAKE_STEP_S - 1 <= offset <= i * WAKE_STEP_S + WAKE_JITTER_S, offsets


async def test_only_documents_waiting_on_a_pause_are_woken_and_only_when_one_clears(
    no_waiting_extract_jobs: None,
    parsed: Parsed,  # noqa: F811
    stage_for: Callable[..., StageRunner],  # noqa: F811
    pauses: Callable[[], ProviderPauses],  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """Negative: a document deferred by a spend cap keeps its schedule, and a success that clears
    no pause wakes nothing."""
    name = _name()
    p = pauses()
    capped, waiting = await parsed(), await parsed()
    admin_sql.execute(
        "INSERT INTO model_spend_reservations (amount_usd, expires_at)"
        " VALUES (0.01, now() + interval '5 minutes')"
    )
    fake = FakeProvider(fake_config(name), [GOOD])
    assert await _run_as_worker(stage_for(fake, pauses=p), admin_sql, capped) is Outcome.DEFERRED
    assert _extract_runs(admin_sql, capped)[-1][1:] == ("deferred", "SpendCapReached")
    admin_sql.execute("DELETE FROM model_spend_reservations")
    _pause(admin_sql, name, 600)
    assert await _run_as_worker(stage_for(fake, pauses=p), admin_sql, waiting) is Outcome.DEFERRED
    capped_at, waiting_at = _scheduled(admin_sql, capped), _scheduled(admin_sql, waiting)
    # A healthy provider's success (a provider with no pause) wakes nothing.
    await p.answered(Ticket(_name()))
    assert (_scheduled(admin_sql, capped), _scheduled(admin_sql, waiting)) == (
        capped_at,
        waiting_at,
    )
    assert await p.wake_waiters(name) == 1
    assert _scheduled(admin_sql, capped) == capped_at
    assert _scheduled(admin_sql, waiting) < waiting_at


async def test_a_failed_wake_never_changes_the_calls_outcome(
    pauses: Callable[[], ProviderPauses],  # noqa: F811
    admin_sql: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    name, p = _name(), pauses()
    _pause(admin_sql, name, 600)

    async def broken(provider: str, cap: int | None = None) -> int:
        raise RuntimeError("synthetic")

    monkeypatch.setattr(p, "wake_waiters", broken)
    with caplog.at_level(logging.WARNING, logger="intake_api.containment"):
        await p.answered(Ticket(name))
    assert "waking the documents waiting on the provider failed (RuntimeError)" in caplog.text
    row = admin_sql.execute(
        "SELECT paused_until FROM provider_pauses WHERE provider = %s", (name,)
    ).fetchone()
    assert row == (None,)  # the pause is still cleared


# -- 213: a hold not settled lasts its UTC day -------------------------------------------------


def _next_utc_midnight(admin: psycopg.Connection) -> datetime:
    row = admin.execute(
        "SELECT (date_trunc('day', now() AT TIME ZONE 'UTC') + interval '1 day') AT TIME ZONE 'UTC'"
    ).fetchone()
    assert row is not None
    return row[0]  # type: ignore[no-any-return]


async def test_a_hold_not_settled_lasts_until_the_end_of_its_utc_day(
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    held = await DatabaseSpend(extract_sessions).reserve(Decimal("0.40"), Decimal("1"))
    assert held is not None
    row = admin_sql.execute(
        "SELECT created_at, expires_at FROM model_spend_reservations WHERE id = %s", (held,)
    ).fetchone()
    assert row is not None
    created, expires = row
    assert expires == max(created + timedelta(seconds=SPEND_HOLD_S), _next_utc_midnight(admin_sql))
    # Past the old 600 s expiry it still counts: $0.40 held, so $0.70 more doesn't fit in $1.
    admin_sql.execute(
        "UPDATE model_spend_reservations SET created_at = created_at - interval '11 minutes'"
        " WHERE id = %s",
        (held,),
    )
    assert await DatabaseSpend(extract_sessions).reserve(Decimal("0.70"), Decimal("1")) is None


async def test_a_hold_from_a_day_that_has_ended_no_longer_counts(
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """Negative: yesterday's unsettled hold expired at midnight; the next reservation drops it."""
    admin_sql.execute(
        "INSERT INTO model_spend_reservations (amount_usd, created_at, expires_at)"
        " VALUES (0.90, now() - interval '1 day', now() - interval '1 second')"
    )
    held = await DatabaseSpend(extract_sessions).reserve(Decimal("0.50"), Decimal("1"))
    assert held is not None
    assert admin_sql.execute("SELECT count(*) FROM model_spend_reservations").fetchone() == (1,)


def test_a_hold_longer_than_a_day_and_an_hour_is_refused(admin_sql: psycopg.Connection) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        admin_sql.execute(
            "INSERT INTO model_spend_reservations (amount_usd, expires_at)"
            " VALUES (0, now() + interval '2 days')"
        )


def _priced(name: str, per_1k: str = "0.001") -> Any:
    return replace(fake_config(name), cost_per_1k_input_usd=Decimal(per_1k))


def _stage(
    sessions: Sessions,
    store: S3BlobStore,
    provider: Any,
    guard: SpendGuard,
) -> tuple[ExtractStage, StageRunner]:
    stage = ExtractStage(
        store,
        ProviderRouter([provider]),
        guard,
        sessions,
        pipeline_version="test",
        bulkhead=ProviderBulkhead(),
    )
    return stage, StageRunner("extract", stage, sessions, NO_WAIT)


async def test_a_cut_off_call_keeps_its_hold_and_charges_its_estimate_to_the_run(
    parsed: Parsed,  # noqa: F811
    extract_sessions: Sessions,  # noqa: F811
    store_for: Callable[[str], S3BlobStore],
    admin_sql: psycopg.Connection,
) -> None:
    """Follow-up 213: the stage timeout (or shutdown) cuts a priced call off. Its cost is
    unknown, so its estimate stays held in Postgres until the day ends and is charged to the
    per-run total."""
    doc_id = await parsed()
    gated = GatedProvider(_priced(_name()))
    guard = SpendGuard(
        per_run_cap_usd=Decimal(100),
        per_day_cap_usd=Decimal(100),
        spent_today=spent_today(extract_sessions),
    )
    _, runner = _stage(extract_sessions, store_for("extract"), gated, guard)
    task = asyncio.create_task(_run(runner, doc_id))
    for _ in range(200):
        if gated.calls == 1:
            break
        await asyncio.sleep(0.05)
    assert gated.calls == 1
    held = admin_sql.execute("SELECT amount_usd FROM model_spend_reservations").fetchall()
    assert len(held) == 1 and held[0][0] > 0
    task.cancel()
    with contextlib.suppress(BaseException):
        await task
    assert guard.run_held_usd == 0
    assert guard.run_spent_usd == held[0][0]
    rows = admin_sql.execute(
        "SELECT amount_usd, expires_at >= %s FROM model_spend_reservations",
        (_next_utc_midnight(admin_sql),),
    ).fetchall()
    assert rows == [(held[0][0], True)]


async def test_a_recorded_error_reply_charges_nothing_and_drops_its_hold(
    parsed: Parsed,  # noqa: F811
    extract_sessions: Sessions,  # noqa: F811
    store_for: Callable[[str], S3BlobStore],
    admin_sql: psycopg.Connection,
) -> None:
    """Negative: a provider error is recorded (no cost, the provider billed nothing), so it is
    neither held nor charged."""
    doc_id = await parsed()
    fake = FakeProvider(_priced(_name()), [ProviderUnavailableError("x", "HTTP 503", status=503)])
    guard = SpendGuard(
        per_run_cap_usd=Decimal(100),
        per_day_cap_usd=Decimal(100),
        spent_today=spent_today(extract_sessions),
    )
    _, runner = _stage(extract_sessions, store_for("extract"), fake, guard)
    with pytest.raises(ProviderUnavailableError):  # the queue's retry takes it from here
        await _run(runner, doc_id)
    assert (guard.run_held_usd, guard.run_spent_usd) == (Decimal(0), Decimal(0))
    assert admin_sql.execute("SELECT count(*) FROM model_spend_reservations").fetchone() == (0,)


# -- 177: the per-run cap spans the worker's life (ADR 0015) ---------------------------------


async def test_the_per_run_cap_is_not_reset_by_a_new_day(
    parsed: Parsed,  # noqa: F811
    extract_sessions: Sessions,  # noqa: F811
    store_for: Callable[[str], S3BlobStore],
    admin_sql: psycopg.Connection,
) -> None:
    """ADR 0015 (amendment of 2026-12-24): midnight resets only the per-day total; the per-run
    cap spans the extract worker's life, so a document it deferred defers again on every resume
    until the worker restarts. Wave 13 had reset it per UTC day without an ADR change (fixer
    review, High); this pins the accepted behaviour until the maintainer decides 177."""
    doc_id = await parsed()
    fake = FakeProvider(_priced(_name()), [GOOD])
    guard = SpendGuard(
        per_run_cap_usd=Decimal("0.05"),
        per_day_cap_usd=Decimal(100),
        spent_today=spent_today(extract_sessions),
    )
    stage, runner = _stage(extract_sessions, store_for("extract"), fake, guard)
    guard.run_spent_usd = Decimal("0.05")  # this run's cap is used up
    assert await _run(runner, doc_id) is Outcome.DEFERRED
    assert await _run(runner, doc_id) is Outcome.DEFERRED  # a later resume, any day
    assert fake.requests == []
    assert guard.run_spent_usd == Decimal("0.05")
    assert not hasattr(stage, "_open_run_window")
    # Its own class, apart from the per-day cap (follow-up 58).
    assert [r[1:] for r in _extract_runs(admin_sql, doc_id)] == [
        ("deferred", "RunSpendCapReached"),
        ("deferred", "RunSpendCapReached"),
    ]


# -- 314: Retry-After on a per-day quota -------------------------------------------------------


def _response(value: str) -> httpx.Response:
    return httpx.Response(429, headers={"retry-after": value})


def test_retry_after_reads_seconds_and_http_dates() -> None:
    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    assert _retry_after(_response("120"), now) == 120.0
    assert (
        _retry_after(_response(format_datetime(now + timedelta(hours=2), usegmt=True)), now)
        == 7200.0
    )
    assert _retry_after(_response("Mon, 28 Dec 2026 13:00:00 -0000"), now) == 3600.0
    # A date already past: retry now.
    assert _retry_after(_response(format_datetime(now - timedelta(hours=1), usegmt=True)), now) == 0
    # Longer than a day: the longest kept, not dropped (it fell back to the 15 min default).
    assert _retry_after(_response("200000"), now) == MAX_RETRY_AFTER_S


@pytest.mark.parametrize("value", ["", "soon", "-5", "inf", "nan", "Mon, 99 Foo 2026"])
def test_an_unreadable_retry_after_is_none(value: str) -> None:
    assert _retry_after(_response(value)) is None


async def test_a_daily_quota_429_with_a_short_retry_after_header_pauses_like_its_body_delay(
    pauses: Callable[[], ProviderPauses],  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """Follow-up 314: the recorded per-day body (RetryInfo 76552 s) with a scripted 60 s header,
    through the real Gemini client: the pause lasts the body's delay, not 60 s; a header alone
    on a per-day quota is floored to the 15 min default (scripted replies only)."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json=RECORDED_DAILY_429, headers={"retry-after": "60"})

    with pytest.raises(ProviderUnavailableError) as caught:
        await gemini(handler).complete(request())
    assert caught.value.retry_after_s == 60.0
    assert quota_pause_s(caught.value) == 76552.0
    ids, _ = _quota_details(json.dumps(RECORDED_DAILY_429).encode())
    header_only = ProviderUnavailableError("x", "429", status=429, retry_after_s=60, quota_ids=ids)
    assert quota_pause_s(header_only) == QUOTA_WAIT_DEFAULT_S
    name, p = _name(), pauses()
    await p.failed(await p.admit(name), replace_provider(header_only, name))
    row = admin_sql.execute(
        "SELECT paused_until - now() FROM provider_pauses WHERE provider = %s", (name,)
    ).fetchone()
    assert row is not None
    assert QUOTA_WAIT_DEFAULT_S - 5 <= row[0].total_seconds() <= QUOTA_WAIT_DEFAULT_S


def replace_provider(exc: ProviderUnavailableError, provider: str) -> ProviderUnavailableError:
    return ProviderUnavailableError(
        provider,
        "429",
        status=exc.status,
        retry_after_s=exc.retry_after_s,
        quota_ids=exc.quota_ids,
        retry_delay_s=exc.retry_delay_s,
    )
