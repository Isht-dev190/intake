"""Provider containment across processes (S2.3, ADR 0015; migration 0022): the bulkhead's slot
leases shared by every extract worker (follow-up 104), waiting out a probe's lease (107), the
per-day spend hold (38) and the provider state the API reads (105). Real Postgres, scripted
providers only: no model is called. Two "processes" are two bulkheads or two guards with their
own in-process state over the same database."""

import asyncio
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api.containment import (
    PROBE_JITTER_S,
    PROBE_LEASE_S,
    ProviderBulkhead,
    ProviderPauses,
    call_lease_s,
    degrades,
    probe_lease_s,
    provider_states,
)
from intake_api.extract import DatabaseSpend, ExtractStage
from intake_api.providers import (
    FakeProvider,
    SpendCapReached,
    SpendGuard,
    SpendReservation,
    fake_config,
)
from intake_api.queue import Deferred
from intake_api.stages import Outcome, StageRunner
from tests.conftest import SessionsFor
from tests.test_containment import (  # noqa: F401 (fixtures)
    GatedProvider,
    _extract_runs,
    _name,
    _pause,
    _row,
    _run,
    extract_sessions,
    pauses,
    stage_for,
)
from tests.test_deferral import _run_as_worker
from tests.test_extract import GOOD, Parsed, parsed  # noqa: F401 (fixture)
from tests.test_parse import new_upload, runner_for  # noqa: F401 (fixtures)
from tests.test_queue import new_doc  # noqa: F401 (fixture)

pytestmark = pytest.mark.anyio

Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture(autouse=True)
def _no_spend_hold_left_behind(admin_sql: psycopg.Connection) -> Iterator[None]:
    """A positive hold left behind would make every later extract test (caps at $0) defer."""
    yield
    admin_sql.execute("DELETE FROM model_spend_reservations")


def _capped(cap: int) -> GatedProvider:
    return GatedProvider(replace(fake_config(_name()), max_concurrency=cap))


def _leases(admin: psycopg.Connection, provider: str) -> list[tuple[Any, ...]]:
    return admin.execute(
        "SELECT slot, lease_token IS NOT NULL, lease_until > now() FROM provider_slots"
        " WHERE provider = %s ORDER BY slot",
        (provider,),
    ).fetchall()


# -- 104: one cap across processes ------------------------------------------------------------


async def test_two_processes_share_one_cap_through_slot_leases(
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    config = replace(fake_config(_name()), max_concurrency=2)
    one, two = ProviderBulkhead(wait_s=5), ProviderBulkhead(wait_s=0.6, poll_s=0.1, retry_s=30)
    held = asyncio.Event()
    done = asyncio.Event()

    async def hold() -> None:
        async with one.slot(config, extract_sessions):
            held.set()
            await done.wait()

    first = asyncio.create_task(hold())
    await held.wait()
    async with two.slot(config, extract_sessions):
        # One slot each: the other process's in-process semaphore has room for two, but the
        # database lease is the cap.
        assert _leases(admin_sql, config.name) == [(0, True, True), (1, True, True)]
        with pytest.raises(Deferred) as busy:
            async with two.slot(config, extract_sessions):
                pytest.fail("a third call got a slot under a cap of two")
    assert busy.value.reason == "ProviderBusy"
    # Released on the way out: the slot is free for anyone.
    assert _leases(admin_sql, config.name)[1] == (1, False, None)
    done.set()
    await first
    assert _leases(admin_sql, config.name) == [(0, False, None), (1, False, None)]


async def test_a_waiting_process_gets_the_slot_once_another_frees_it(
    extract_sessions: Sessions,  # noqa: F811
) -> None:
    config = replace(fake_config(_name()), max_concurrency=1)
    one, two = ProviderBulkhead(), ProviderBulkhead(wait_s=5, poll_s=0.05)
    release = asyncio.Event()

    async def hold() -> None:
        async with one.slot(config, extract_sessions):
            await release.wait()

    holder = asyncio.create_task(hold())
    await asyncio.sleep(0.2)
    asyncio.get_running_loop().call_later(0.3, release.set)
    started = asyncio.get_running_loop().time()
    async with two.slot(config, extract_sessions):
        assert asyncio.get_running_loop().time() - started >= 0.25
    await holder


async def test_a_dead_workers_slot_lease_expires(
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """Negative: a worker killed while holding its slot never releases it; the lease runs out."""
    config = replace(fake_config(_name()), max_concurrency=1)
    admin_sql.execute(
        "INSERT INTO provider_slots (provider, slot, lease_token, lease_until)"
        " VALUES (%s, 0, gen_random_uuid(), now() + interval '1 hour')",
        (config.name,),
    )
    with pytest.raises(Deferred):
        async with ProviderBulkhead(wait_s=0.3, poll_s=0.1).slot(config, extract_sessions):
            pytest.fail("took a slot whose lease is live")
    admin_sql.execute(
        "UPDATE provider_slots SET lease_until = now() - interval '1 second' WHERE provider = %s",
        (config.name,),
    )
    async with ProviderBulkhead(wait_s=0.3).slot(config, extract_sessions):
        assert _leases(admin_sql, config.name) == [(0, True, True)]


async def test_no_transaction_is_open_while_a_slot_is_held(
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    config = replace(fake_config(_name()), max_concurrency=1)
    async with ProviderBulkhead().slot(config, extract_sessions):
        open_ = admin_sql.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
            " AND usename = 'extract' AND state LIKE 'idle in transaction%%'"
        ).fetchone()
        assert open_ == (0,)


async def test_a_lowered_cap_never_uses_the_slots_past_it(
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    config = replace(fake_config(_name()), max_concurrency=3)
    async with ProviderBulkhead().slot(config, extract_sessions):
        pass
    lowered = replace(config, max_concurrency=1)
    async with ProviderBulkhead().slot(lowered, extract_sessions):
        assert [row[1] for row in _leases(admin_sql, config.name)] == [True, False, False]
        with pytest.raises(Deferred):
            async with ProviderBulkhead(wait_s=0.2, poll_s=0.05).slot(lowered, extract_sessions):
                pytest.fail("used a slot past the lowered cap")


async def test_a_slot_is_released_when_the_call_fails(
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    config = replace(fake_config(_name()), max_concurrency=1)
    with pytest.raises(RuntimeError):
        async with ProviderBulkhead().slot(config, extract_sessions):
            raise RuntimeError("the call failed")
    assert _leases(admin_sql, config.name) == [(0, False, None)]


async def test_through_the_stage_a_second_process_defers_on_the_shared_cap(
    parsed: Parsed,  # noqa: F811
    stage_for: Callable[..., StageRunner],  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    capped = _capped(1)
    first, second = await parsed(), await parsed()
    process_one = stage_for(capped, bulkhead=ProviderBulkhead())
    process_two = stage_for(capped, bulkhead=ProviderBulkhead(wait_s=0.3, poll_s=0.1))
    holder = asyncio.create_task(_run(process_one, first))
    for _ in range(100):
        if capped.in_flight == 1:
            break
        await asyncio.sleep(0.05)
    assert await _run(process_two, second) is Outcome.DEFERRED
    assert _extract_runs(admin_sql, second)[-1][1:] == ("deferred", "ProviderBusy")
    assert capped.calls == 1
    capped.gate.set()
    assert await holder is Outcome.SUCCEEDED
    assert await _run(process_two, second) is Outcome.SUCCEEDED


# -- 107: waiting out the probe ---------------------------------------------------------------


async def test_the_stage_takes_a_probe_lease_sized_to_one_call(
    pauses: Callable[[], ProviderPauses],  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    config = fake_config(_name())
    _pause(admin_sql, config.name, -1)
    p = pauses()
    ticket = await p.admit(config.name, probe_lease_s(config))
    row = _row(admin_sql, config.name)
    assert row is not None and ticket.probe is not None
    lease = (row["probe_until"] - row["now"]).total_seconds()
    assert probe_lease_s(config) - 5 <= lease <= probe_lease_s(config) < PROBE_LEASE_S
    # The call starts: the lease now ends one call's timeout (plus the report) from here.
    await p.calling(ticket, call_lease_s(config))
    row = _row(admin_sql, config.name)
    assert row is not None and row["probe_token"] == ticket.probe
    lease = (row["probe_until"] - row["now"]).total_seconds()
    assert call_lease_s(config) - 5 <= lease <= call_lease_s(config)
    # Everyone else waits for the lease's end, plus jitter, then finds the outcome.
    with pytest.raises(Deferred) as deferred:
        await p.admit(config.name, probe_lease_s(config))
    late = (deferred.value.until - row["probe_until"]).total_seconds()
    assert 0 <= late <= PROBE_JITTER_S


async def test_a_taken_over_probe_cannot_renew_the_new_lease(
    pauses: Callable[[], ProviderPauses],  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """Negative: a probe whose lease ran out and was taken over is no longer the probe."""
    name, p = _name(), pauses()
    _pause(admin_sql, name, -1)
    old = await p.admit(name, 30)
    admin_sql.execute(
        "UPDATE provider_pauses SET probe_until = now() - interval '1 second' WHERE provider = %s",
        (name,),
    )
    new = await p.admit(name, 30)
    before = _row(admin_sql, name)
    await p.calling(old, 200)
    after = _row(admin_sql, name)
    assert old.probe is None
    assert before is not None and after is not None
    assert (after["probe_token"], after["probe_until"]) == (new.probe, before["probe_until"])


@pytest.mark.parametrize("lease_s", [0, -1, PROBE_LEASE_S + 1])
async def test_a_probe_lease_out_of_bounds_is_refused(
    pauses: Callable[[], ProviderPauses],  # noqa: F811
    lease_s: float,
) -> None:
    with pytest.raises(ValueError, match="probe lease"):
        await pauses().admit(_name(), lease_s)


async def test_waiting_documents_defer_once_to_the_probes_lease_end(
    parsed: Parsed,  # noqa: F811
    stage_for: Callable[..., StageRunner],  # noqa: F811
    pauses: Callable[[], ProviderPauses],  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    gated = GatedProvider(fake_config(_name()))
    name = gated.config.name
    docs = [await parsed() for _ in range(3)]
    _pause(admin_sql, name, -1)
    runner = stage_for(gated, pauses=pauses())
    probe = asyncio.create_task(_run(runner, docs[0]))
    for _ in range(200):
        if gated.calls == 1:
            break
        await asyncio.sleep(0.05)
    assert gated.calls == 1
    row = _row(admin_sql, name)
    assert row is not None
    # The probe's call has started: its lease is one call's timeout plus the report.
    lease = (row["probe_until"] - row["now"]).total_seconds()
    assert lease <= call_lease_s(gated.config)
    for doc in docs[1:]:
        assert await _run_as_worker(runner, admin_sql, doc) is Outcome.DEFERRED
        assert [r[1:] for r in _extract_runs(admin_sql, doc)] == [("deferred", "ProviderPaused")]
        scheduled = admin_sql.execute(
            "SELECT scheduled_at FROM procrastinate_jobs WHERE args->>'document_id' = %s"
            " AND queue_name = 'extract' AND status = 'todo'",
            (str(doc),),
        ).fetchone()
        assert scheduled is not None
        late = (scheduled[0] - row["probe_until"]).total_seconds()
        assert 0 <= late <= PROBE_JITTER_S + 1
    gated.gate.set()
    assert await probe is Outcome.SUCCEEDED


# -- 38: the spend hold -----------------------------------------------------------------------


def _guard(sessions: Sessions, *, per_run: str = "10", per_day: str = "1") -> SpendGuard:
    return SpendGuard(
        per_run_cap_usd=Decimal(per_run),
        per_day_cap_usd=Decimal(per_day),
        spent_today=DatabaseSpend(sessions),
    )


async def _try(guard: SpendGuard, estimate: str) -> SpendReservation | None:
    try:
        return await guard.reserve(Decimal(estimate))
    except SpendCapReached:
        return None


async def test_concurrent_callers_in_separate_processes_cannot_pass_the_daily_cap(
    extract_sessions: Sessions,  # noqa: F811
) -> None:
    """Negative (follow-up 38): eight processes ask at once for $0.30 each under a $1 per-day cap.
    Check-then-call let every one through; the hold lets exactly three."""
    guards = [_guard(extract_sessions) for _ in range(8)]
    held = await asyncio.gather(*(_try(g, "0.30") for g in guards))
    passed = [(g, r) for g, r in zip(guards, held, strict=True) if r is not None]
    assert len(passed) == 3
    assert all(r.ledger_id is not None for _, r in passed)
    # Settling one (its call cost nothing in the end) lets the next caller in.
    guard, reservation = passed[0]
    await guard.settle(reservation, Decimal(0))
    late = await _try(guards[-1], "0.30")
    assert late is not None
    for g, r in [*passed[1:], (guards[-1], late)]:
        await g.settle(r, None)


async def test_concurrent_calls_in_one_process_cannot_pass_the_run_cap(
    extract_sessions: Sessions,  # noqa: F811
) -> None:
    """Negative: the per-run hold is taken before anything awaits, so two calls at once in one
    process can't both fit under a cap that has room for one."""
    guard = _guard(extract_sessions, per_run="1", per_day="100")
    held = await asyncio.gather(_try(guard, "0.60"), _try(guard, "0.60"))
    assert sum(r is not None for r in held) == 1
    [reservation] = [r for r in held if r is not None]
    assert guard.run_held_usd == Decimal("0.60")
    await guard.settle(reservation, Decimal("0.25"))
    await guard.settle(reservation, Decimal("0.25"))  # a second settle does nothing
    assert (guard.run_held_usd, guard.run_spent_usd) == (Decimal(0), Decimal("0.25"))


async def test_a_dead_workers_spend_hold_expires(
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """A worker killed between its hold and its settle leaves the hold behind; it stops
    counting once it expires."""
    guard = _guard(extract_sessions)
    left = await guard.reserve(Decimal("0.90"))
    assert await _try(_guard(extract_sessions), "0.20") is None
    admin_sql.execute(
        "UPDATE model_spend_reservations SET created_at = now() - interval '2 hours',"
        " expires_at = now() - interval '1 hour' WHERE id = %s",
        (left.ledger_id,),
    )
    other = await _try(_guard(extract_sessions), "0.20")
    assert other is not None
    remaining = admin_sql.execute("SELECT count(*) FROM model_spend_reservations").fetchone()
    assert remaining == (1,)  # the expired hold was dropped by the next reservation


async def test_a_hold_is_refused_out_of_bounds(extract_sessions: Sessions) -> None:  # noqa: F811
    for estimate, cap, hold_s in (
        ("-1", "1", 60),
        ("0", "-1", 60),
        ("0", "1", 0),
        ("0", "1", 3601),
    ):
        with pytest.raises(DBAPIError, match="must"):
            await DatabaseSpend(extract_sessions, hold_s=hold_s).reserve(
                Decimal(estimate), Decimal(cap)
            )


async def test_through_the_stage_a_hold_from_another_process_defers_the_call(
    parsed: Parsed,  # noqa: F811
    stage_for: Callable[..., StageRunner],  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """The test stage runs at $0 caps: another worker's live hold of any amount stops it, and
    the document defers for the next day instead of calling."""
    doc_id = await parsed()
    fake = FakeProvider(fake_config(_name()), [GOOD, GOOD])
    admin_sql.execute(
        "INSERT INTO model_spend_reservations (amount_usd, expires_at)"
        " VALUES (0.01, now() + interval '5 minutes')"
    )
    runner = stage_for(fake)
    assert await _run(runner, doc_id) is Outcome.DEFERRED
    assert fake.requests == []
    assert _extract_runs(admin_sql, doc_id)[-1][1:] == ("deferred", "SpendCapReached")
    admin_sql.execute("DELETE FROM model_spend_reservations")
    assert await _run(runner, doc_id) is Outcome.SUCCEEDED
    # The call's own hold was settled once its run was recorded.
    assert admin_sql.execute("SELECT count(*) FROM model_spend_reservations").fetchone() == (0,)


# -- 105: what the API reads ------------------------------------------------------------------


def _arrange(
    admin: psycopg.Connection, provider: str, *, until_s: float, probe_s: float | None, reason: str
) -> None:
    admin.execute(
        "INSERT INTO provider_pauses (provider, consecutive_failures, pauses, paused_until,"
        " reason, probe_token, probe_until) VALUES (%s, 3, 1, now() + make_interval(secs => %s),"
        " %s, CASE WHEN %s::float8 IS NULL THEN NULL ELSE gen_random_uuid() END,"
        " now() + make_interval(secs => %s))",
        (provider, until_s, reason, probe_s, probe_s),
    )


@pytest.fixture
def no_pauses(admin_sql: psycopg.Connection) -> Iterator[None]:
    """`provider_pauses` is global and other tests leave rows: start and end with none."""
    admin_sql.execute("DELETE FROM provider_pauses")
    yield
    admin_sql.execute("DELETE FROM provider_pauses")


async def test_the_api_reads_each_pause_state_and_never_a_message(
    no_pauses: None, sessions_for: SessionsFor, admin_sql: psycopg.Connection
) -> None:
    paused, probing, ended = _name("gemini"), _name("ollama"), _name("other")
    _arrange(admin_sql, paused, until_s=600, probe_s=None, reason="ProviderUnavailableError 503")
    _arrange(admin_sql, probing, until_s=-5, probe_s=60, reason="ProviderUnavailableError")
    # A reason that isn't an error class (as a provider message would be) is never shown.
    _arrange(admin_sql, ended, until_s=-5, probe_s=None, reason="quota exceeded for key AIza...")
    admin_sql.execute(
        "INSERT INTO provider_pauses (provider, consecutive_failures) VALUES (%s, 1)",
        (_name("healthy"),),
    )
    async with sessions_for("api")() as session:
        states = await provider_states(session)
    seen = {s.provider: (s.state, s.reason) for s in states}
    assert seen == {
        paused: ("paused", "ProviderUnavailableError 503"),
        probing: ("probing", "ProviderUnavailableError"),
        ended: ("pause_ended", None),
    }
    assert degrades(states)
    assert not degrades([s for s in states if s.provider == ended])
    assert {s.provider for s in states if s.paused_until > datetime.now(UTC)} == {paused}


async def test_the_api_reads_only_four_columns_and_writes_none(
    no_pauses: None, sessions_for: SessionsFor
) -> None:
    """Negative: the counters, the last status and the probe token stay the extract
    worker's; `api` changes nothing."""
    for statement in (
        "SELECT consecutive_failures FROM provider_pauses",
        "SELECT probe_token FROM provider_pauses",
        "SELECT last_status FROM provider_pauses",
        "UPDATE provider_pauses SET paused_until = NULL",
        "DELETE FROM provider_pauses",
        "SELECT count(*) FROM provider_slots",
        "SELECT count(*) FROM model_spend_reservations",
        "SELECT intake_reserve_model_spend(0, 1, 60)",
    ):
        async with sessions_for("api")() as session:
            with pytest.raises(DBAPIError, match="permission denied"):
                await session.execute(text(statement))


async def test_a_second_cancel_while_freeing_still_releases_the_in_process_permit(
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """Review of 2026-12-27 (Low): a stage timeout cancels the call, then a shutdown cancels
    again while the shielded free runs. The permit must still come back, or with a cap of 1
    every later call in the process would defer as ProviderBusy until a restart."""
    config = replace(fake_config(_name()), max_concurrency=1)
    bulkhead = ProviderBulkhead(wait_s=0.2, poll_s=0.05)
    real_free = bulkhead._free

    async def free_then_cancelled(sessions: Sessions, lease: Any) -> None:
        await real_free(sessions, lease)
        raise asyncio.CancelledError  # the second cancel, landing in the release

    bulkhead._free = free_then_cancelled  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        async with bulkhead.slot(config, extract_sessions):
            pass
    bulkhead._free = real_free  # type: ignore[method-assign]
    async with bulkhead.slot(config, extract_sessions):  # ProviderBusy if the permit was lost
        pass
    assert _leases(admin_sql, config.name) == [(0, False, None)]


async def test_a_hold_stays_when_the_calls_cost_was_not_recorded(
    extract_sessions: Sessions,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    """Review of 2026-12-27 (Low): a settle whose cost was not recorded keeps the database hold
    (it expires on its own) while the in-process run total is still settled once."""
    guard = _guard(extract_sessions)
    reservation = await guard.reserve(Decimal("0.40"))
    await guard.settle(reservation, None, keep_hold=True)
    assert guard.run_held_usd == Decimal(0)
    held = admin_sql.execute(
        "SELECT amount_usd FROM model_spend_reservations WHERE id = %s", (reservation.ledger_id,)
    ).fetchall()
    assert held == [(Decimal("0.40"),)]
    assert await _try(_guard(extract_sessions), "0.70") is None  # still counted today


async def test_through_the_stage_a_failed_record_keeps_the_calls_hold(
    parsed: Parsed,  # noqa: F811
    stage_for: Callable[..., StageRunner],  # noqa: F811
    admin_sql: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Negative: the call answered, then writing its run failed, so no extraction_runs row holds
    its cost. The hold must not be dropped (it would count the call by neither)."""
    doc_id = await parsed()
    admin_sql.execute("DELETE FROM model_spend_reservations")
    fake = FakeProvider(fake_config(_name()), [GOOD])
    runner = stage_for(fake)
    real_record = ExtractStage._record

    async def failing_record(self: ExtractStage, job: Any, values: dict[str, Any]) -> None:
        if values.get("outcome") == "valid":
            raise DBAPIError("INSERT", {}, RuntimeError("synthetic database blip"))
        await real_record(self, job, values)

    monkeypatch.setattr(ExtractStage, "_record", failing_record)
    with pytest.raises(DBAPIError):  # the queue's retry policy takes it from here
        await _run(runner, doc_id)
    assert len(fake.requests) == 1
    assert admin_sql.execute("SELECT count(*) FROM model_spend_reservations").fetchone() == (1,)
