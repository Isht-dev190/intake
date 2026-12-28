"""Follow-up 440: the wake that follows a success clearing a provider pause runs after the
extract call has released its provider slot, and within `WAKE_TIMEOUT_S`. Real Postgres,
scripted providers only: no model is called."""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import psycopg
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api.containment import (
    PROBE_LEASE_S,
    WAKE_TIMEOUT_S,
    ProviderBulkhead,
    ProviderPauses,
    Ticket,
)
from intake_api.providers import FakeProvider, fake_config
from intake_api.stages import Outcome, StageRunner
from tests.test_containment import (  # noqa: F401 (fixtures)
    _name,
    _pause,
    _run,
    extract_sessions,
    pauses,
    stage_for,
)
from tests.test_extract import GOOD, Parsed, parsed  # noqa: F401 (fixture)
from tests.test_parse import new_upload, runner_for  # noqa: F401 (fixtures)
from tests.test_queue import new_doc  # noqa: F401 (fixture)

pytestmark = pytest.mark.anyio


def _paused_until(admin: psycopg.Connection, provider: str) -> Any:
    row = admin.execute(
        "SELECT paused_until FROM provider_pauses WHERE provider = %s", (provider,)
    ).fetchone()
    assert row is not None
    return row[0]


def test_the_wake_bound_is_a_short_part_of_the_stage_timeout() -> None:
    # PROBE_LEASE_S is the stage timeout (StageRunner.timeout_s).
    assert 0 < WAKE_TIMEOUT_S <= PROBE_LEASE_S / 10


async def test_the_wake_runs_with_the_provider_slot_released(
    parsed: Parsed,  # noqa: F811
    stage_for: Callable[..., StageRunner],  # noqa: F811
    pauses: Callable[[], ProviderPauses],  # noqa: F811
    admin_sql: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe's success clears the pause; the wake it starts finds the provider's one slot
    free, in the process (the semaphore) and across processes (the lease row), and gets the
    provider's cap for the stagger."""
    config = replace(fake_config(_name()), max_concurrency=1)
    doc = await parsed()
    _pause(admin_sql, config.name, -1)  # over: the next call probes
    p, bulkhead = pauses(), ProviderBulkhead()
    seen: list[tuple[str, int | None, bool, Any]] = []

    async def spy(provider: str, cap: int | None = None) -> int:
        lease = admin_sql.execute(
            "SELECT lease_token FROM provider_slots WHERE provider = %s AND slot = 0",
            (provider,),
        ).fetchone()
        seen.append((provider, cap, bulkhead._slots[provider].locked(), lease))
        return 0

    monkeypatch.setattr(p, "wake_waiters", spy)
    runner = stage_for(FakeProvider(config, [GOOD]), pauses=p, bulkhead=bulkhead)
    assert await _run(runner, doc) is Outcome.SUCCEEDED
    assert seen == [(config.name, 1, False, (None,))]
    assert _paused_until(admin_sql, config.name) is None


async def test_a_success_that_clears_no_pause_wakes_nothing(
    parsed: Parsed,  # noqa: F811
    stage_for: Callable[..., StageRunner],  # noqa: F811
    pauses: Callable[[], ProviderPauses],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Negative: a healthy provider's success marks no wake, and the stage calls none."""
    config = replace(fake_config(_name()), max_concurrency=1)
    p = pauses()
    calls: list[str] = []

    async def spy(provider: str, cap: int | None = None) -> int:
        calls.append(provider)
        return 0

    monkeypatch.setattr(p, "wake_waiters", spy)
    runner = stage_for(FakeProvider(config, [GOOD]), pauses=p)
    assert await _run(runner, await parsed()) is Outcome.SUCCEEDED
    assert calls == []


async def test_a_deferred_wake_runs_once_and_only_when_asked(
    pauses: Callable[[], ProviderPauses],  # noqa: F811
    admin_sql: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name, p = _name(), pauses()
    _pause(admin_sql, name, 600)
    calls: list[tuple[str, int | None]] = []

    async def spy(provider: str, cap: int | None = None) -> int:
        calls.append((provider, cap))
        return 2

    monkeypatch.setattr(p, "wake_waiters", spy)
    ticket = Ticket(name)
    await p.answered(ticket, 3, wake_now=False)
    assert calls == [] and ticket.wake
    assert _paused_until(admin_sql, name) is None  # the pause is cleared at once
    assert await p.wake_after(ticket) == 2
    assert await p.wake_after(ticket) == 0
    assert calls == [(name, 3)]


async def test_a_slow_wake_is_cut_off_and_changes_nothing_else(
    extract_sessions: async_sessionmaker[AsyncSession],  # noqa: F811
    admin_sql: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Negative: a wake that hangs (many tenants, a slow database) ends at its bound, logged;
    the pause stays cleared and the caller goes on."""
    name = _name()
    p = ProviderPauses(extract_sessions, wake_timeout_s=0.2)
    _pause(admin_sql, name, 600)

    async def hang(provider: str, cap: int | None = None) -> int:
        await asyncio.sleep(30)
        return 0

    monkeypatch.setattr(p, "wake_waiters", hang)
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="intake_api.containment"):
        await p.answered(Ticket(name))
    assert time.monotonic() - started < 5
    assert "waking the documents waiting on the provider failed (TimeoutError)" in caplog.text
    assert _paused_until(admin_sql, name) is None
