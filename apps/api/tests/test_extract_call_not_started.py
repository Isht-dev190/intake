"""Wave 13 fixer (Low, containment): a cancel that lands before the provider is called (during
the probe's lease bookkeeping) made no call, so its spend hold is dropped and nothing is
charged to the per-run total; a call cut off once started keeps both (follow-up 213, tested in
test_containment_wave13.py). Real Postgres, a scripted provider: no model is called."""

import asyncio
import contextlib
from dataclasses import replace
from decimal import Decimal
from typing import Any, cast
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api.blobstore import S3BlobStore
from intake_api.containment import ProviderBulkhead, Ticket
from intake_api.extract import ExtractStage, _Inputs, spent_today
from intake_api.providers import (
    FakeProvider,
    ModelRequest,
    ProviderRouter,
    SpendGuard,
    fake_config,
)
from tests.test_containment import extract_sessions  # noqa: F401 (fixture)
from tests.test_extract import GOOD

pytestmark = pytest.mark.anyio

Sessions = async_sessionmaker[AsyncSession]


class BlockingPauses:
    """Stands in for `ProviderPauses`: the probe's `calling` bookkeeping waits until released."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def calling(self, ticket: Ticket, lease_s: float) -> None:
        self.entered.set()
        await self.release.wait()


async def test_a_cancel_before_the_provider_is_called_holds_and_charges_nothing(
    extract_sessions: Sessions,  # noqa: F811
    store_for: Any,
    admin_sql: psycopg.Connection,
) -> None:
    config = replace(fake_config(f"notstarted-{uuid4().hex[:8]}"), cost_per_1k_input_usd=Decimal(1))
    provider = FakeProvider(config, [GOOD])
    guard = SpendGuard(
        per_run_cap_usd=Decimal(100),
        per_day_cap_usd=Decimal(100),
        spent_today=spent_today(extract_sessions),
    )
    pauses = BlockingPauses()
    stage = ExtractStage(
        cast(S3BlobStore, store_for("extract")),
        ProviderRouter([provider]),
        guard,
        extract_sessions,
        pipeline_version="test",
        pauses=cast(Any, pauses),
        bulkhead=ProviderBulkhead(),
    )
    before = admin_sql.execute("SELECT count(*) FROM model_spend_reservations").fetchone()
    task = asyncio.create_task(
        stage._call(
            cast(Any, None),  # the job is used only to record a run, which never happens here
            provider,
            ModelRequest("TOTAL 1.000 " * 100, {}),
            _Inputs("TOTAL 1.000", None, (), "text", "text"),
            repair=0,
            ticket=Ticket(config.name, probe=uuid4()),
        )
    )
    await asyncio.wait_for(pauses.entered.wait(), 10)
    held = admin_sql.execute("SELECT count(*) FROM model_spend_reservations").fetchone()
    assert before is not None and held == (before[0] + 1,)  # the estimate was held
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    pauses.release.set()
    assert provider.requests == []  # no call was made
    assert (guard.run_held_usd, guard.run_spent_usd) == (Decimal(0), Decimal(0))
    after = admin_sql.execute("SELECT count(*) FROM model_spend_reservations").fetchone()
    assert after == before  # the hold was dropped, not kept to the end of the day
