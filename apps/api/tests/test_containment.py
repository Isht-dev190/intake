"""Failure containment (S2.3, ADR 0015 §2.3): the provider pause, the per-provider bulkhead, one
retry layer, and the queue-age alert. Real Postgres and object store, scripted providers only:
no model is called."""

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api.blobstore import S3BlobStore
from intake_api.containment import (
    FAILURE_WINDOW_S,
    PAUSE_AFTER_FAILURES,
    PAUSE_BASE_S,
    PAUSE_CAP_S,
    PROBE_JITTER_S,
    PROBE_LEASE_S,
    QUOTA_WAIT_DEFAULT_S,
    RESUME_JITTER_S,
    ProviderBulkhead,
    ProviderPauses,
    Ticket,
    alert_queue_age,
    backoff_s,
    is_daily_quota,
    queue_ages,
    quota_pause_s,
    quota_wait_s,
)
from intake_api.extract import ExtractStage, spent_today
from intake_api.providers import (
    Completion,
    FakeProvider,
    GeminiProvider,
    ModelRequest,
    OllamaProvider,
    ProviderConfig,
    ProviderRefusedError,
    ProviderRouter,
    ProviderSettings,
    ProviderUnavailableError,
    SpendGuard,
    fake_config,
    load_providers,
)
from intake_api.queue import Deferred, JobInfo
from intake_api.stages import Outcome, StageRunner
from tests.conftest import TENANT_A, SessionsFor
from tests.test_deferral import _run_as_worker
from tests.test_extract import GOOD, Parsed, parsed  # noqa: F401 (fixture)
from tests.test_parse import new_upload, runner_for  # noqa: F401 (fixtures)
from tests.test_providers import gemini_config, ollama_config
from tests.test_queue import NO_WAIT, _doc, new_doc  # noqa: F401 (fixture)

pytestmark = pytest.mark.anyio

Pauses = Callable[[], ProviderPauses]


def _name(prefix: str = "fake") -> str:
    """A provider name of its own per test: `provider_pauses` is global, and tests share it."""
    return f"{prefix}-{uuid4().hex[:10]}"


def _unavailable(
    provider: str, status: int | None = 503, retry_after: float | None = None
) -> ProviderUnavailableError:
    return ProviderUnavailableError(provider, "scripted", status=status, retry_after_s=retry_after)


@dataclass
class GatedProvider:
    """A scripted provider whose calls wait for `gate`, counting calls and calls in flight."""

    config: ProviderConfig
    gate: asyncio.Event = field(default_factory=asyncio.Event)
    calls: int = 0
    in_flight: int = 0
    max_in_flight: int = 0

    async def complete(self, request: ModelRequest) -> Completion:
        self.calls += 1
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await self.gate.wait()
            return await FakeProvider(self.config, [GOOD]).complete(request)
        finally:
            self.in_flight -= 1


@pytest.fixture
def extract_sessions(sessions_for: SessionsFor) -> async_sessionmaker[AsyncSession]:
    return sessions_for("extract")


@pytest.fixture
def pauses(extract_sessions: async_sessionmaker[AsyncSession]) -> Pauses:
    return lambda: ProviderPauses(extract_sessions)


@pytest.fixture
def stage_for(
    extract_sessions: async_sessionmaker[AsyncSession],
    store_for: Callable[[str], S3BlobStore],
) -> Callable[..., StageRunner]:
    def make(
        *providers: Any,
        pauses: ProviderPauses | None = None,
        bulkhead: ProviderBulkhead | None = None,
        mode: str = "text",
    ) -> StageRunner:
        stage = ExtractStage(
            store_for("extract"),
            ProviderRouter(list(providers)),
            SpendGuard(
                per_run_cap_usd=0,  # type: ignore[arg-type]
                per_day_cap_usd=0,  # type: ignore[arg-type]
                spent_today=spent_today(extract_sessions),
            ),
            extract_sessions,
            mode=mode,  # type: ignore[arg-type]
            pipeline_version="test",
            pauses=pauses,
            bulkhead=bulkhead or ProviderBulkhead(),
        )
        return StageRunner("extract", stage, extract_sessions, NO_WAIT)

    return make


def _row(admin: psycopg.Connection, provider: str) -> dict[str, Any] | None:
    cur = admin.execute(
        "SELECT consecutive_failures, pauses, paused_until, reason, last_status, probe_token,"
        " probe_until, now() AS now FROM provider_pauses WHERE provider = %s",
        (provider,),
    )
    row = cur.fetchone()
    names = [c.name for c in cur.description or []]
    return None if row is None else dict(zip(names, row, strict=True))


def _pause(admin: psycopg.Connection, provider: str, seconds: float, pauses: int = 1) -> None:
    """Arrange a pause ending `seconds` from now (negative: already over)."""
    admin.execute(
        "INSERT INTO provider_pauses (provider, consecutive_failures, pauses, paused_until, reason)"
        " VALUES (%s, %s, %s, now() + make_interval(secs => %s), 'ProviderUnavailableError 503')",
        (provider, PAUSE_AFTER_FAILURES, pauses, seconds),
    )


async def _run(runner: StageRunner, doc_id: UUID) -> Outcome:
    return await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1)


def _extract_runs(admin: psycopg.Connection, doc_id: UUID) -> list[tuple[Any, ...]]:
    return admin.execute(
        "SELECT attempt, outcome, error_class FROM stage_runs"
        " WHERE document_id = %s AND stage = 'extract' ORDER BY attempt",
        (doc_id,),
    ).fetchall()


def _calls(admin: psycopg.Connection, doc_id: UUID) -> int:
    row = admin.execute(
        "SELECT count(*) FROM extraction_runs WHERE document_id = %s", (doc_id,)
    ).fetchone()
    assert row is not None
    return int(row[0])


# -- the numbers ----------------------------------------------------------------------------


def test_backoff_doubles_per_pause_and_is_capped() -> None:
    assert [backoff_s(n) for n in (1, 2, 3)] == [PAUSE_BASE_S, 2 * PAUSE_BASE_S, 4 * PAUSE_BASE_S]
    assert backoff_s(40) == PAUSE_CAP_S
    assert quota_wait_s(1) == 30.0 and quota_wait_s(None) == 15 * 60.0
    assert quota_wait_s(10**9) == 24 * 3600.0


# -- the pause's state ----------------------------------------------------------------------


async def test_failures_below_the_threshold_do_not_pause(
    pauses: Pauses, admin_sql: psycopg.Connection
) -> None:
    name, p = _name(), pauses()
    for _ in range(PAUSE_AFTER_FAILURES - 1):
        await p.failed(await p.admit(name), _unavailable(name))
    row = _row(admin_sql, name)
    assert row is not None and row["consecutive_failures"] == PAUSE_AFTER_FAILURES - 1
    assert row["paused_until"] is None
    assert (await p.admit(name)).probe is None  # still open


async def test_n_failures_in_a_row_pause_and_a_success_clears_everything(
    pauses: Pauses, admin_sql: psycopg.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    name, p = _name(), pauses()
    for _ in range(PAUSE_AFTER_FAILURES - 1):
        await p.failed(await p.admit(name), _unavailable(name))
    # A success in between resets the count: failures must be consecutive.
    await p.answered(await p.admit(name))
    assert _row(admin_sql, name)["consecutive_failures"] == 0  # type: ignore[index]
    with caplog.at_level(logging.WARNING, logger="intake_api.containment"):
        for _ in range(PAUSE_AFTER_FAILURES):
            await p.failed(await p.admit(name), _unavailable(name))
    row = _row(admin_sql, name)
    assert row is not None
    assert (row["pauses"], row["reason"], row["last_status"]) == (
        1,
        "ProviderUnavailableError 503",
        503,
    )
    wait = (row["paused_until"] - row["now"]).total_seconds()
    assert PAUSE_BASE_S - 5 <= wait <= PAUSE_BASE_S
    assert "provider paused until" in caplog.text  # every pause is logged (ADR 0015)
    with pytest.raises(Deferred) as deferred:
        await p.admit(name)
    assert deferred.value.reason == "ProviderPaused"
    late = (deferred.value.until - row["paused_until"]).total_seconds()
    assert 0 <= late <= RESUME_JITTER_S  # spread out, so the waiting documents don't stampede
    await p.answered(_unadmitted(name))
    row = _row(admin_sql, name)
    assert row is not None
    assert (row["consecutive_failures"], row["pauses"], row["paused_until"], row["reason"]) == (
        0,
        0,
        None,
        None,
    )


def _unadmitted(provider: str) -> Ticket:
    """The ticket of a call admitted before the pause began (no probe lease): its success still
    ends the pause."""
    return Ticket(provider)


DAILY = ("GenerateRequestsPerDayPerProjectPerModel-FreeTier",)
PER_MINUTE = ("GenerateRequestsPerMinutePerProjectPerModel-FreeTier",)


def _quota(
    provider: str,
    quota_ids: tuple[str, ...],
    *,
    retry_after: float | None = None,
    retry_delay: float | None = None,
) -> ProviderUnavailableError:
    """A 429 as the Gemini adapter raises it, with the quota ids its body's `details` named."""
    return ProviderUnavailableError(
        provider,
        "scripted",
        status=429,
        retry_after_s=retry_after,
        quota_ids=quota_ids,
        retry_delay_s=retry_delay,
    )


@pytest.mark.parametrize(
    "error",
    [
        _quota("x", ()),  # a 429 naming no quota
        _quota("x", PER_MINUTE, retry_after=600),  # a per-minute rate limit
        _quota("x", PER_MINUTE, retry_delay=20 * 3600),  # a long delay alone is not a daily quota
    ],
    ids=["no-quota-id", "per-minute", "long-delay-only"],
)
@pytest.mark.usefixtures("anyio_backend")
async def test_an_ordinary_429_is_one_failure_in_a_row_as_adr_0015_decides(
    pauses: Pauses, admin_sql: psycopg.Connection, error: ProviderUnavailableError
) -> None:
    """Negative (decision A10 of 2026-12-27): with `pause_on_quota` on (the default), a 429 that
    names no per-day quota counts like any transient failure: the provider pauses after N in a
    row, for the backoff, not the Retry-After."""
    name, p = _name(), pauses()
    assert p.pause_on_quota is True
    error.provider = name
    for _ in range(PAUSE_AFTER_FAILURES - 1):
        await p.failed(await p.admit(name), error)
    row = _row(admin_sql, name)
    assert row is not None and row["consecutive_failures"] == PAUSE_AFTER_FAILURES - 1
    assert row["paused_until"] is None
    await p.failed(await p.admit(name), error)
    row = _row(admin_sql, name)
    assert row is not None and row["pauses"] == 1
    wait = (row["paused_until"] - row["now"]).total_seconds()
    assert PAUSE_BASE_S - 5 <= wait <= PAUSE_BASE_S


async def test_with_the_quota_pause_off_a_daily_quota_is_one_failure_in_a_row(
    extract_sessions: async_sessionmaker[AsyncSession], admin_sql: psycopg.Connection
) -> None:
    """`INTAKE_EXTRACT_PAUSE_ON_QUOTA=false`: every 429 counts as one failure (ADR 0015's rule)."""
    name, p = _name(), ProviderPauses(extract_sessions, pause_on_quota=False)
    await p.failed(await p.admit(name), _quota(name, DAILY, retry_after=600))
    row = _row(admin_sql, name)
    assert row is not None and row["consecutive_failures"] == 1 and row["paused_until"] is None
    for _ in range(PAUSE_AFTER_FAILURES - 1):
        await p.failed(await p.admit(name), _quota(name, DAILY, retry_after=600))
    row = _row(admin_sql, name)
    assert row is not None and row["pauses"] == 1
    wait = (row["paused_until"] - row["now"]).total_seconds()
    assert PAUSE_BASE_S - 5 <= wait <= PAUSE_BASE_S


def test_the_quota_pause_is_on_by_default() -> None:
    from intake_api.settings import Settings

    assert Settings.model_fields["extract_pause_on_quota"].default is True


async def test_one_daily_quota_429_pauses_at_once_for_its_retry_after(
    pauses: Pauses, admin_sql: psycopg.Connection
) -> None:
    """Decision A10 of 2026-12-27: one 429 naming a per-day quota pauses at once."""
    name, p = _name(), pauses()
    await p.failed(await p.admit(name), _quota(name, DAILY, retry_after=3600))
    row = _row(admin_sql, name)
    assert row is not None and row["pauses"] == 1 and row["last_status"] == 429
    wait = (row["paused_until"] - row["now"]).total_seconds()
    assert 3595 <= wait <= 3600
    # A later quota while paused can lengthen the pause, never shorten it (60 s: floored to the
    # 15 min default, still shorter).
    await p.failed(_unadmitted(name), _quota(name, DAILY, retry_after=60))
    assert _row(admin_sql, name)["paused_until"] == row["paused_until"]  # type: ignore[index]
    # A per-minute 429 during the pause doesn't lengthen it.
    await p.failed(_unadmitted(name), _quota(name, PER_MINUTE, retry_after=7200))
    assert _row(admin_sql, name)["paused_until"] == row["paused_until"]  # type: ignore[index]
    await p.failed(_unadmitted(name), _quota(name, DAILY, retry_after=7200))
    longer = _row(admin_sql, name)
    assert longer is not None and longer["paused_until"] > row["paused_until"]
    assert longer["pauses"] == 1  # not a new pause: no extra backoff step


async def test_a_daily_quota_without_retry_after_pauses_for_its_retry_info_delay(
    pauses: Pauses, admin_sql: psycopg.Connection
) -> None:
    """Gemini names the wait of a daily quota in the body (`RetryInfo`), not a header."""
    name, p = _name(), pauses()
    await p.failed(await p.admit(name), _quota(name, DAILY, retry_delay=7200))
    row = _row(admin_sql, name)
    assert row is not None and row["pauses"] == 1
    wait = (row["paused_until"] - row["now"]).total_seconds()
    assert 7195 <= wait <= 7200


# The structured fields of the per-day 429 of 2026-12-26 (docs/research/2026-12-26-gemini-free-
# tier-quota.md; the free-text message is not reproduced there or here), with the RetryInfo delay
# of the second one on record (docs/runs/stopped-eval-20261227-103631-848-f94c.json: 76552 s).
RECORDED_DAILY_429 = {
    "error": {
        "code": 429,
        "status": "RESOURCE_EXHAUSTED",
        "details": [
            {
                "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                "violations": [
                    {
                        "quotaMetric": "generativelanguage.googleapis.com/"
                        "generate_content_free_tier_requests",
                        "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier",
                        "quotaDimensions": {"location": "global", "model": "gemini-3.6-flash"},
                        "quotaValue": "20",
                    }
                ],
            },
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "76552s"},
        ],
    }
}


def test_the_recorded_daily_429_pauses_until_its_reset() -> None:
    """Review of wave 11: the real per-day bodies on record carry a RetryInfo delay of about
    21 h, so the pause lasts until the reset, not 30 s."""
    from intake_api.providers import _quota_details

    ids, delay = _quota_details(json.dumps(RECORDED_DAILY_429).encode())
    error = _quota("x", ids, retry_delay=delay)
    assert is_daily_quota(error)
    assert quota_pause_s(error) == 76552.0


def test_a_short_wait_on_a_daily_quota_pauses_at_least_the_default() -> None:
    """Negative (review of wave 11; follow-up 314): a per-day quota whose body or Retry-After
    header says retry in a few seconds would otherwise be probed every 30 s all day. The header
    is floored like the body's `RetryInfo` delay, and the longer of the two wins."""
    assert quota_pause_s(_quota("x", DAILY, retry_delay=4)) == QUOTA_WAIT_DEFAULT_S
    assert quota_pause_s(_quota("x", DAILY)) == QUOTA_WAIT_DEFAULT_S
    assert quota_pause_s(_quota("x", DAILY, retry_after=600)) == QUOTA_WAIT_DEFAULT_S
    assert quota_pause_s(_quota("x", DAILY, retry_after=1)) == QUOTA_WAIT_DEFAULT_S
    assert quota_pause_s(_quota("x", DAILY, retry_after=7200)) == 7200.0
    assert quota_pause_s(_quota("x", DAILY, retry_after=60, retry_delay=76552)) == 76552.0
    assert quota_pause_s(_quota("x", DAILY, retry_after=7200, retry_delay=4)) == 7200.0
    assert quota_pause_s(_quota("x", DAILY, retry_after=10**9)) == 24 * 3600.0


async def test_a_failure_admitted_before_the_pause_neither_repauses_nor_takes_the_probe(
    pauses: Pauses, admin_sql: psycopg.Connection
) -> None:
    """Negative: call X is admitted while the provider is healthy and fails only after a pause
    started and ended and Y took the probe lease. X's failure adds no backoff step, starts no
    pause and leaves Y's lease alone."""
    name, p = _name(), pauses()
    slow = await p.admit(name)
    for _ in range(PAUSE_AFTER_FAILURES):
        await p.failed(await p.admit(name), _unavailable(name))
    admin_sql.execute(
        "UPDATE provider_pauses SET paused_until = now() - interval '1 second' WHERE provider = %s",
        (name,),
    )
    probe = await p.admit(name)
    assert probe.probe is not None
    before = _row(admin_sql, name)
    assert before is not None and before["pauses"] == 1
    await p.failed(slow, _unavailable(name))
    after = _row(admin_sql, name)
    assert after is not None
    for column in ("consecutive_failures", "pauses", "paused_until", "probe_token", "probe_until"):
        assert after[column] == before[column], column
    # Y's probe still decides: its success ends the pause.
    await p.answered(probe)
    assert _row(admin_sql, name)["paused_until"] is None  # type: ignore[index]


async def test_failures_far_apart_do_not_add_up_to_a_pause(
    pauses: Pauses, admin_sql: psycopg.Connection
) -> None:
    name, p = _name(), pauses()
    for _ in range(PAUSE_AFTER_FAILURES - 1):
        await p.failed(await p.admit(name), _unavailable(name))
    admin_sql.execute(
        "UPDATE provider_pauses SET updated_at = now() - make_interval(secs => %s)"
        " WHERE provider = %s",
        (FAILURE_WINDOW_S + 1, name),
    )
    await p.failed(await p.admit(name), _unavailable(name))
    row = _row(admin_sql, name)
    assert row is not None
    assert (row["consecutive_failures"], row["paused_until"]) == (1, None)


async def test_only_one_caller_probes_when_the_pause_ends(
    pauses: Pauses, admin_sql: psycopg.Connection
) -> None:
    name, p = _name(), pauses()
    _pause(admin_sql, name, -1)
    probe = await p.admit(name)
    assert probe.probe is not None
    row = _row(admin_sql, name)
    assert row is not None and row["probe_token"] == probe.probe
    lease = (row["probe_until"] - row["now"]).total_seconds()
    assert PROBE_LEASE_S - 5 <= lease <= PROBE_LEASE_S
    for _ in range(3):
        with pytest.raises(Deferred) as deferred:
            await p.admit(name)
        # Follow-up 107: the others wait out the probe's lease (plus jitter), not 30 s each.
        late = (deferred.value.until - row["probe_until"]).total_seconds()
        assert 0 <= late <= PROBE_JITTER_S
    # The probe's lease, left by a worker that died, expires: the next caller probes.
    admin_sql.execute(
        "UPDATE provider_pauses SET probe_until = now() - interval '1 second' WHERE provider = %s",
        (name,),
    )
    again = await p.admit(name)
    assert again.probe is not None and again.probe != probe.probe


async def test_a_probe_failure_extends_the_pause_with_backoff(
    pauses: Pauses, admin_sql: psycopg.Connection
) -> None:
    name, p = _name(), pauses()
    _pause(admin_sql, name, -1, pauses=2)
    probe = await p.admit(name)
    await p.failed(probe, _unavailable(name))
    row = _row(admin_sql, name)
    assert row is not None and row["pauses"] == 3 and row["probe_token"] is None
    wait = (row["paused_until"] - row["now"]).total_seconds()
    assert backoff_s(3) - 5 <= wait <= backoff_s(3)
    with pytest.raises(Deferred):
        await p.admit(name)


async def test_a_released_probe_lets_the_next_caller_probe(
    pauses: Pauses, admin_sql: psycopg.Connection
) -> None:
    name, p = _name(), pauses()
    _pause(admin_sql, name, -1)
    probe = await p.admit(name)
    await p.release(probe)
    assert probe.probe is None
    assert _row(admin_sql, name)["probe_token"] is None  # type: ignore[index]
    assert (await p.admit(name)).probe is not None


async def test_a_stale_probe_cannot_release_a_newer_probe(
    pauses: Pauses, admin_sql: psycopg.Connection
) -> None:
    """Negative: a probe whose lease expired and was taken over can't end the new one's."""
    name, p = _name(), pauses()
    _pause(admin_sql, name, -1)
    old = await p.admit(name)
    admin_sql.execute(
        "UPDATE provider_pauses SET probe_until = now() - interval '1 second' WHERE provider = %s",
        (name,),
    )
    new = await p.admit(name)
    token = new.probe
    await p.release(old)
    row = _row(admin_sql, name)
    assert row is not None and row["probe_token"] == token and token is not None


# -- through the extract stage ---------------------------------------------------------------


async def test_a_paused_provider_defers_the_document_without_a_call_or_an_attempt(
    parsed: Parsed,  # noqa: F811
    stage_for: Callable[..., StageRunner],
    pauses: Pauses,
    admin_sql: psycopg.Connection,
) -> None:
    name = _name()
    _pause(admin_sql, name, 600)
    doc_id = await parsed()
    fake = FakeProvider(fake_config(name), [GOOD])
    runner = stage_for(fake, pauses=pauses())
    assert await _run_as_worker(runner, admin_sql, doc_id) is Outcome.DEFERRED
    assert fake.requests == [] and _calls(admin_sql, doc_id) == 0
    assert _doc(admin_sql, doc_id) == ("parsed", "waiting", "extract", 1)
    assert _extract_runs(admin_sql, doc_id)[-1] == (1, "deferred", "ProviderPaused")
    # Rescheduled for the pause's end (plus jitter), not failed: no attempt used.
    row = admin_sql.execute(
        "SELECT j.scheduled_at - p.paused_until FROM procrastinate_jobs j, provider_pauses p"
        " WHERE j.args->>'document_id' = %s AND j.queue_name = 'extract' AND j.status = 'todo'"
        " AND p.provider = %s",
        (str(doc_id), name),
    ).fetchone()
    assert row is not None and timedelta(0) <= row[0] <= timedelta(seconds=RESUME_JITTER_S)


async def test_n_waiting_documents_make_exactly_one_call_when_the_pause_ends(
    parsed: Parsed,  # noqa: F811
    stage_for: Callable[..., StageRunner],
    pauses: Pauses,
    admin_sql: psycopg.Connection,
) -> None:
    name = _name()
    docs = [await parsed() for _ in range(4)]
    _pause(admin_sql, name, -1)  # the pause has just ended; all four come due together
    gated = GatedProvider(fake_config(name))
    runner = stage_for(gated, pauses=pauses())
    tasks = {asyncio.create_task(_run(runner, d)): d for d in docs}
    # Three defer while the probe's call is held open. The probe takes its lease before it reads
    # the parsed text, so the three can finish before its call starts: wait for both (a slow CI
    # runner showed calls == 0 at the moment the third deferral finished).
    for _ in range(200):
        if sum(t.done() for t in tasks) == 3 and gated.calls == 1:
            break
        await asyncio.sleep(0.05)
    deferred = [d for t, d in tasks.items() if t.done()]
    assert len(deferred) == 3
    assert all(t.result() is Outcome.DEFERRED for t in tasks if t.done())
    assert gated.calls == 1
    for d in deferred:
        assert _extract_runs(admin_sql, d)[-1][1:] == ("deferred", "ProviderPaused")
        assert _calls(admin_sql, d) == 0
    gated.gate.set()
    (probe,) = [t for t in tasks if not t.done()]
    assert await probe is Outcome.SUCCEEDED
    assert gated.calls == 1
    assert _row(admin_sql, name)["paused_until"] is None  # type: ignore[index]
    # The provider is back: the waiting documents run normally when they come due.
    for d in deferred:
        assert await _run(runner, d) is Outcome.SUCCEEDED
    assert gated.calls == 4


async def test_a_probe_failure_through_the_stage_extends_the_pause_and_uses_an_attempt(
    parsed: Parsed,  # noqa: F811
    stage_for: Callable[..., StageRunner],
    pauses: Pauses,
    admin_sql: psycopg.Connection,
) -> None:
    name = _name()
    probe_doc, waiting_doc = await parsed(), await parsed()
    _pause(admin_sql, name, -1)
    fake = FakeProvider(fake_config(name), [_unavailable(name), GOOD])
    runner = stage_for(fake, pauses=pauses())
    with pytest.raises(ProviderUnavailableError):
        await _run(runner, probe_doc)
    # The probe's own document: a normal transient failure (an attempt, retried by the queue).
    assert _doc(admin_sql, probe_doc) == ("parsed", "retrying", "extract", 1)
    row = _row(admin_sql, name)
    assert row is not None and row["pauses"] == 2
    wait = (row["paused_until"] - row["now"]).total_seconds()
    assert backoff_s(2) - 5 <= wait <= backoff_s(2)
    assert await _run(runner, waiting_doc) is Outcome.DEFERRED
    assert len(fake.requests) == 1


async def test_failures_across_documents_trip_the_pause(
    parsed: Parsed,  # noqa: F811
    stage_for: Callable[..., StageRunner],
    pauses: Pauses,
    admin_sql: psycopg.Connection,
) -> None:
    name = _name()
    docs = [await parsed() for _ in range(PAUSE_AFTER_FAILURES + 1)]
    fake = FakeProvider(
        fake_config(name), [_unavailable(name) for _ in range(PAUSE_AFTER_FAILURES)] + [GOOD]
    )
    runner = stage_for(fake, pauses=pauses())
    for d in docs[:-1]:
        with pytest.raises(ProviderUnavailableError):
            await _run(runner, d)
        # Each tripping document keeps its own handling: an attempt used, a retry queued.
        assert _doc(admin_sql, d)[1] == "retrying"
    assert _row(admin_sql, name)["pauses"] == 1  # type: ignore[index]
    assert await _run(runner, docs[-1]) is Outcome.DEFERRED
    assert len(fake.requests) == PAUSE_AFTER_FAILURES


async def test_a_refusal_counts_as_the_provider_answering(
    parsed: Parsed,  # noqa: F811
    stage_for: Callable[..., StageRunner],
    pauses: Pauses,
    admin_sql: psycopg.Connection,
) -> None:
    name = _name()
    _pause(admin_sql, name, -1)
    doc_id = await parsed()
    fake = FakeProvider(fake_config(name), [ProviderRefusedError(name, "HTTP 400", status=400)])
    with pytest.raises(ProviderRefusedError):
        await _run(stage_for(fake, pauses=pauses()), doc_id)
    assert _doc(admin_sql, doc_id)[1] == "dead"  # the document's own error is permanent
    assert _row(admin_sql, name)["paused_until"] is None  # type: ignore[index]


async def test_a_probe_that_ends_without_an_outcome_releases_its_lease(
    parsed: Parsed,  # noqa: F811
    stage_for: Callable[..., StageRunner],
    pauses: Pauses,
    admin_sql: psycopg.Connection,
) -> None:
    """A scripted provider with no reply left raises a plain PermanentError: neither health nor
    a provider failure. The lease is released, so the next document probes."""
    name = _name()
    _pause(admin_sql, name, -1)
    doc_id = await parsed()
    fake = FakeProvider(fake_config(name), [])
    with pytest.raises(Exception, match="no scripted reply left"):
        await _run(stage_for(fake, pauses=pauses()), doc_id)
    row = _row(admin_sql, name)
    assert row is not None and row["probe_token"] is None and row["pauses"] == 1
    assert (await pauses().admit(name)).probe is not None


async def test_the_pause_is_per_provider(
    parsed: Parsed,  # noqa: F811
    stage_for: Callable[..., StageRunner],
    pauses: Pauses,
    admin_sql: psycopg.Connection,
) -> None:
    gemini, ollama = _name("gemini"), _name("ollama")
    _pause(admin_sql, gemini, 600)
    other = FakeProvider(fake_config(ollama), [GOOD])
    doc_id = await parsed()
    assert await _run(stage_for(other, pauses=pauses()), doc_id) is Outcome.SUCCEEDED
    assert len(other.requests) == 1
    assert _row(admin_sql, ollama) is None  # a success writes nothing for a healthy provider
    # The rules baseline never consults the pause, whatever is paused.
    rules_doc = await parsed()
    rules = stage_for(pauses=pauses(), mode="rules")
    assert await _run(rules, rules_doc) is Outcome.SUCCEEDED
    paused = FakeProvider(fake_config(gemini), [GOOD])
    assert await _run(stage_for(paused, pauses=pauses()), await parsed()) is Outcome.DEFERRED
    assert paused.requests == []


# -- the bulkhead ---------------------------------------------------------------------------


async def test_the_bulkhead_caps_calls_in_flight_per_provider(
    parsed: Parsed,  # noqa: F811
    stage_for: Callable[..., StageRunner],
) -> None:
    capped = GatedProvider(replace(fake_config(_name()), max_concurrency=2))
    docs = [await parsed() for _ in range(5)]
    runner = stage_for(capped, bulkhead=ProviderBulkhead(wait_s=30))
    tasks = [asyncio.create_task(_run(runner, d)) for d in docs]
    for _ in range(200):
        if capped.in_flight == 2:
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.2)  # the other three are waiting for a slot, not calling
    assert (capped.calls, capped.in_flight) == (2, 2)
    capped.gate.set()
    assert await asyncio.gather(*tasks) == [Outcome.SUCCEEDED] * 5
    assert (capped.calls, capped.max_in_flight) == (5, 2)


async def test_a_full_bulkhead_defers_after_its_wait_without_an_attempt(
    parsed: Parsed,  # noqa: F811
    stage_for: Callable[..., StageRunner],
    admin_sql: psycopg.Connection,
) -> None:
    capped = GatedProvider(replace(fake_config(_name()), max_concurrency=1))
    first, second = await parsed(), await parsed()
    runner = stage_for(capped, bulkhead=ProviderBulkhead(wait_s=0.2, retry_s=30))
    holder = asyncio.create_task(_run(runner, first))
    for _ in range(100):
        if capped.in_flight == 1:
            break
        await asyncio.sleep(0.05)
    assert await _run(runner, second) is Outcome.DEFERRED
    assert _extract_runs(admin_sql, second)[-1][1:] == ("deferred", "ProviderBusy")
    assert capped.calls == 1
    capped.gate.set()
    assert await holder is Outcome.SUCCEEDED


async def test_an_uncapped_provider_has_no_bulkhead() -> None:
    bulkhead = ProviderBulkhead(wait_s=0.01)
    config = fake_config(_name())
    assert config.max_concurrency is None
    async with bulkhead.slot(config), bulkhead.slot(config), bulkhead.slot(config):
        pass


def test_loaded_providers_carry_their_bulkhead_caps() -> None:
    settings = ProviderSettings(
        ollama_url="http://100.100.1.2:11434",
        ollama_model="qwen3.5:9b",
        ollama_max_concurrency=1,
        gemini_api_key=SecretStr("k"),
        gemini_model="gemini-test-flash-001",
        gemini_max_concurrency=3,
    )
    caps = {p.config.name: p.config.max_concurrency for p in load_providers(settings)}
    assert caps == {"ollama": 1, "gemini": 3}


# -- one retry layer ------------------------------------------------------------------------


@pytest.mark.parametrize("failure", ["503", "429", "connect"])
async def test_providers_make_one_request_per_call_and_never_retry(failure: str) -> None:
    """ADR 0015: only the queue retries. A failing call is one HTTP request, for each provider."""
    for make in (
        lambda t: OllamaProvider(ollama_config(), transport=t),
        lambda t: GeminiProvider(gemini_config(), SecretStr("k"), transport=t),
    ):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request, seen: list[httpx.Request] = seen) -> httpx.Response:
            seen.append(request)
            if failure == "connect":
                raise httpx.ConnectError("refused", request=request)
            return httpx.Response(int(failure), headers={"retry-after": "5"})

        provider = make(httpx.MockTransport(handler))
        with pytest.raises(ProviderUnavailableError):
            await provider.complete(ModelRequest(prompt="p", schema={"type": "object"}))
        assert len(seen) == 1, provider


# -- queue age ------------------------------------------------------------------------------


async def test_queue_age_alerts_on_the_oldest_due_job_not_on_scheduled_ones(
    new_doc: Callable[..., Any],  # noqa: F811
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    maintenance = sessions_for("maintenance")
    old, scheduled = await new_doc(), await new_doc()
    # `old` has waited an hour; `scheduled` waits for a time still ahead (a deferral): not late.
    admin_sql.execute(
        "UPDATE procrastinate_events SET at = now() - interval '1 hour' WHERE job_id IN"
        " (SELECT id FROM procrastinate_jobs WHERE args->>'document_id' = %s)",
        (str(old),),
    )
    admin_sql.execute(
        "UPDATE procrastinate_jobs SET scheduled_at = now() + interval '1 hour'"
        " WHERE args->>'document_id' = %s",
        (str(scheduled),),
    )
    ages = {a.stage: a for a in await queue_ages(maintenance)}
    assert ages["parse"].oldest >= timedelta(minutes=59)
    with caplog.at_level(logging.WARNING, logger="intake_api.containment"):
        late = await alert_queue_age(maintenance, threshold=timedelta(minutes=30))
    assert [a.stage for a in late] == ["parse"]
    assert "queue age alert: oldest due parse job" in caplog.text
    # Negative: once the old job is no longer waiting, the stage isn't late.
    admin_sql.execute(
        "UPDATE procrastinate_jobs SET status = 'succeeded' WHERE args->>'document_id' = %s",
        (str(old),),
    )
    late = await alert_queue_age(maintenance, threshold=timedelta(minutes=30))
    assert all(a.oldest < timedelta(minutes=30) for a in await queue_ages(maintenance))
    assert late == []


async def test_queue_age_watches_the_export_queue(
    sessions_for: SessionsFor, admin_sql: psycopg.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    """Follow-up 961: a push waiting with no deliver worker running alerts as a stage job does."""
    row = admin_sql.execute(
        "INSERT INTO procrastinate_jobs (queue_name, task_name, args, scheduled_at)"
        " VALUES ('export', 'intake.export', '{}', now() - interval '3000 days') RETURNING id"
    ).fetchone()
    assert row is not None
    maintenance, threshold = sessions_for("maintenance"), timedelta(days=2999)
    try:
        with caplog.at_level(logging.WARNING, logger="intake_api.containment"):
            late = await alert_queue_age(maintenance, threshold=threshold)
    finally:
        admin_sql.execute("DELETE FROM procrastinate_jobs WHERE id = %s", row)
    assert [a.stage for a in late] == ["export"]
    assert "queue age alert: oldest due export job" in caplog.text
    # Negative: with the job gone nothing is late.
    assert await alert_queue_age(maintenance, threshold=threshold) == []
