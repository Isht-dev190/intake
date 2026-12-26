"""Failure containment for model providers (ADR 0015 §2.3): the provider pause, the
per-provider bulkhead, and the queue-age alert. None of them retries anything: the queue stays
the one retry layer. Every number below is a first value, not measured (ADR 0015: tuned from the
drills).

Provider pause
- The extract stage reports every model call's outcome here. `PAUSE_AFTER_FAILURES` transient
  failures in a row (timeouts, connection errors, 5xx, 408, 429) pause the provider until
  `paused_until`, as ADR 0015 decides. Failures in a row are counted again from one after
  `FAILURE_WINDOW_S` without any, so old failures don't add up with a new one.
- `pause_on_quota` (setting `INTAKE_EXTRACT_PAUSE_ON_QUOTA`, off by default): a single 429
  pauses at once, for its Retry-After (a rate limit or quota belongs to the provider, not to the
  document), and a 429 during a pause can lengthen it. A proposed deviation from ADR 0015,
  awaiting the maintainer.
- Only a call admitted under the current pause epoch counts: `pause_epoch` goes up each time a
  pause starts, and each ticket carries the epoch it was admitted under. A failure from a call
  admitted before the latest pause began is already accounted for: it starts no new pause, adds
  no backoff step and never touches the probe lease of the caller now probing.
- While it is paused, `admit` raises `Deferred` (reason `ProviderPaused`) for the pause's end
  plus a random 0 to `RESUME_JITTER_S`: the document waits without using an attempt and without
  calling the provider.
- Once the pause has ended, the first caller takes the probe lease and makes the call; every
  other caller defers for `PROBE_RECHECK_S` (plus jitter). The probe's success ends the pause;
  its transient failure pauses again with exponential backoff (`PAUSE_BASE_S` x 2^(pauses - 1),
  capped at `PAUSE_CAP_S`), or for the quota wait on a 429. A probe that ends with no outcome
  (cancelled, a spend cap, a bug) releases its lease, so the next caller probes; a lease left by
  a dead worker expires after `PROBE_LEASE_S`.
- Any answer counts as health: a reply, valid or not, and a refusal (a 4xx other than 408/429).
  A reply that breaks the protocol is neutral. Any success ends a pause, even one from a call
  admitted before the pause began.
- The state is in Postgres (`provider_pauses`, migration 0014), so every extract worker process
  sees one pause and it survives a restart. Times are the database clock. Bookkeeping after a
  call is best effort: a failure to record it is logged and never changes the document's
  outcome.
- The document whose call trips the pause keeps the normal handling of its own error: a 429
  defers it (`extract.deferral_for`); a 5xx or a timeout is a retry that uses an attempt, so a
  document that brings the provider down every time still runs out of attempts. Its retry then
  finds the pause and waits.
- Per provider: a paused Gemini doesn't stop Ollama or the rules baseline. There is no failover
  to another provider: the configured model stays the one that extracts (ADR 0014), and the
  data guard (ADR 0004) is untouched.

Bulkheads
- Per stage: one queue and one worker process per stage, each with its own `--concurrency`
  (ADR 0012). Procrastinate 3.12 limits concurrency per worker; it has no cap per queue across
  workers.
- Per provider: `ProviderBulkhead` caps the calls in flight to each provider within one worker
  process (`ProviderConfig.max_concurrency`; None means no cap beyond the worker's). A job waits
  at most `BUSY_WAIT_S` for a slot, then defers (`ProviderBusy`) for `BUSY_RETRY_S` plus
  jitter. The wait fits the stage timeout: 10 s plus two calls of at most 140 s is under 300 s.
  With several extract worker processes the cap is per process.

Queue age
- `queue_ages` is the age of each stage's oldest job that is due and not started;
  `alert_queue_age` logs a warning for each stage past `QUEUE_AGE_ALERT` (the maintenance
  worker runs it every minute; Sentry picks warnings up in S7).
"""

import asyncio
import contextlib
import logging
import random
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api.providers import ProviderConfig, ProviderUnavailableError
from intake_api.queue import STAGES, Deferred

log = logging.getLogger(__name__)

PAUSE_AFTER_FAILURES: Final = 3  # N in ADR 0015
FAILURE_WINDOW_S: Final = 600.0
PAUSE_BASE_S: Final = 60.0
PAUSE_CAP_S: Final = 3600.0
# As long as a stage may run (StageRunner's timeout), so a live probe never loses its lease.
PROBE_LEASE_S: Final = 300.0
PROBE_RECHECK_S: Final = 30.0
RESUME_JITTER_S: Final = 60.0
BUSY_WAIT_S: Final = 10.0
BUSY_RETRY_S: Final = 30.0
QUEUE_AGE_ALERT: Final = timedelta(minutes=15)

# How long a quota or rate limit (HTTP 429) holds things up: the provider's Retry-After, kept
# within these bounds, or the default when it sends none. Used for the document's own deferral
# (`extract.deferral_for`) and for the provider's pause.
QUOTA_WAIT_MIN_S: Final = 30.0
QUOTA_WAIT_MAX_S: Final = 24 * 3600.0
QUOTA_WAIT_DEFAULT_S: Final = 15 * 60.0


def quota_wait_s(retry_after_s: float | None) -> float:
    wait = QUOTA_WAIT_DEFAULT_S if retry_after_s is None else retry_after_s
    return min(max(wait, QUOTA_WAIT_MIN_S), QUOTA_WAIT_MAX_S)


def backoff_s(pauses: int) -> float:
    """The length of the `pauses`-th pause in a row (from 1)."""
    return min(PAUSE_CAP_S, PAUSE_BASE_S * 2 ** max(pauses - 1, 0))


# --- Provider pause ---------------------------------------------------------------------------


@dataclass
class Ticket:
    """Admission to call one provider, for one stage attempt. `probe` is the lease token when
    this call is the probe of a pause that has ended; it is cleared once an outcome is
    reported."""

    provider: str
    probe: UUID | None = None
    # The provider's pause epoch at admission (0 for a provider with no row yet).
    epoch: int = 0


_ADMIT = text("""
    SELECT paused_until, probe_token, probe_until, reason, pause_epoch, now() AS now
    FROM provider_pauses WHERE provider = :provider FOR UPDATE
""")
_TAKE_LEASE = text("""
    UPDATE provider_pauses
    SET probe_token = :token, probe_until = now() + make_interval(secs => :lease_s),
        updated_at = now()
    WHERE provider = :provider
""")
_ENSURE_ROW = text(
    "INSERT INTO provider_pauses (provider) VALUES (:provider) ON CONFLICT (provider) DO NOTHING"
)
_LOCK = text("""
    SELECT consecutive_failures, pauses, paused_until, probe_token, probe_until, pause_epoch,
           updated_at, now() AS now
    FROM provider_pauses WHERE provider = :provider FOR UPDATE
""")
_SET = text("""
    UPDATE provider_pauses
    SET consecutive_failures = :failures, pauses = :pauses, paused_until = :until,
        reason = :reason, last_status = :status, probe_token = :token, probe_until = :token_until,
        pause_epoch = :epoch, updated_at = now()
    WHERE provider = :provider
""")
_RESET = text("""
    WITH old AS (
      SELECT provider, pauses, paused_until FROM provider_pauses
      WHERE provider = :provider
        AND (consecutive_failures > 0 OR pauses > 0 OR paused_until IS NOT NULL
             OR probe_token IS NOT NULL)
      FOR UPDATE
    )
    UPDATE provider_pauses p
    SET consecutive_failures = 0, pauses = 0, paused_until = NULL, reason = NULL,
        last_status = NULL, probe_token = NULL, probe_until = NULL, updated_at = now()
    FROM old WHERE p.provider = old.provider
    RETURNING old.pauses, old.paused_until
""")
_RELEASE = text("""
    UPDATE provider_pauses SET probe_token = NULL, probe_until = NULL, updated_at = now()
    WHERE provider = :provider AND probe_token = :token
""")


@dataclass
class ProviderPauses:
    """The provider pause. `sessions` connect as `extract` (the only role with rights on
    `provider_pauses`); no tenant is set, the table has none."""

    sessions: async_sessionmaker[AsyncSession]
    pause_after: int = PAUSE_AFTER_FAILURES
    pause_on_quota: bool = False
    failure_window: timedelta = timedelta(seconds=FAILURE_WINDOW_S)
    rng: random.Random = field(default_factory=random.Random, compare=False, repr=False)

    async def admit(self, provider: str) -> Ticket:
        """A ticket to call `provider`, or `Deferred` while it is paused or being probed."""
        ctx = {"provider": provider}
        async with self.sessions() as session, session.begin():
            row = (await session.execute(_ADMIT, {"provider": provider})).one_or_none()
            if row is None:
                return Ticket(provider)
            if row.paused_until is None:
                return Ticket(provider, epoch=row.pause_epoch)
            if row.paused_until > row.now:
                jitter = timedelta(seconds=self.rng.uniform(0, RESUME_JITTER_S))
                raise Deferred(row.paused_until + jitter, "ProviderPaused")
            if row.probe_token is not None and row.probe_until > row.now:
                wait = PROBE_RECHECK_S + self.rng.uniform(0, PROBE_RECHECK_S / 2)
                raise Deferred(row.now + timedelta(seconds=wait), "ProviderPaused")
            token = uuid4()
            await session.execute(
                _TAKE_LEASE, {"provider": provider, "token": token, "lease_s": PROBE_LEASE_S}
            )
        log.info("provider pause over: probing", extra=ctx)
        return Ticket(provider, token, row.pause_epoch)

    async def answered(self, ticket: Ticket) -> None:
        """The provider answered (a reply, or a refusal): its failures and any pause are
        cleared."""
        ticket.probe = None
        async with self.sessions() as session, session.begin():
            old = (await session.execute(_RESET, {"provider": ticket.provider})).one_or_none()
        if old is not None and old.paused_until is not None:
            log.info(
                "provider resumed after %d pause(s)",
                old.pauses,
                extra={"provider": ticket.provider},
            )

    async def failed(self, ticket: Ticket, exc: ProviderUnavailableError) -> None:
        """A transient failure: counted, and it may start or extend the pause. A failure from a
        call admitted under an earlier pause epoch is not counted (see the module docstring)."""
        probe, ticket.probe = ticket.probe, None
        provider = ticket.provider
        async with self.sessions() as session, session.begin():
            await session.execute(_ENSURE_ROW, {"provider": provider})
            row = (await session.execute(_LOCK, {"provider": provider})).one()
            is_probe = probe is not None and row.probe_token == probe
            stale = not is_probe and ticket.epoch != row.pause_epoch
            paused = row.paused_until is not None and row.paused_until > row.now
            quota = exc.status == 429 and self.pause_on_quota
            failures = row.consecutive_failures
            if not stale:
                quiet = row.paused_until is None and row.now - row.updated_at > self.failure_window
                failures = (0 if quiet else failures) + 1
            pauses, until, epoch = row.pauses, row.paused_until, row.pause_epoch
            # Another caller's probe keeps its lease; this call's own probe is over.
            token, token_until = (None, None) if is_probe else (row.probe_token, row.probe_until)
            starts = is_probe or (
                not stale and not paused and (quota or failures >= self.pause_after)
            )
            if starts:
                pauses += 1
                epoch += 1
                wait = quota_wait_s(exc.retry_after_s) if quota else backoff_s(pauses)
                until = row.now + timedelta(seconds=wait)
            elif paused and quota:
                # A quota says how long it lasts: it can lengthen a pause, never shorten it.
                until = max(until, row.now + timedelta(seconds=quota_wait_s(exc.retry_after_s)))
            await session.execute(
                _SET,
                {
                    "provider": provider,
                    "failures": failures,
                    "pauses": pauses,
                    "until": until,
                    "reason": type(exc).__name__ + (f" {exc.status}" if exc.status else ""),
                    "status": exc.status,
                    "token": token,
                    "token_until": token_until,
                    "epoch": epoch,
                },
            )
        if stale:
            log.info(
                "provider failure from a call admitted before the latest pause: not counted",
                extra={"provider": provider},
            )
        if starts:
            log.warning(
                "provider paused until %s (%s; %d failure(s) in a row, pause %d)",
                until.isoformat(),
                "probe failed" if is_probe else ("quota" if quota else "failures"),
                failures,
                pauses,
                extra={"provider": provider},
            )

    async def release(self, ticket: Ticket) -> None:
        """End a probe that produced no outcome, so the next caller probes."""
        probe, ticket.probe = ticket.probe, None
        if probe is None:
            return
        async with self.sessions() as session, session.begin():
            await session.execute(_RELEASE, {"provider": ticket.provider, "token": probe})


# --- Bulkhead ---------------------------------------------------------------------------------


@dataclass
class ProviderBulkhead:
    """Caps the calls in flight to each provider within this process."""

    wait_s: float = BUSY_WAIT_S
    retry_s: float = BUSY_RETRY_S
    rng: random.Random = field(default_factory=random.Random, compare=False, repr=False)
    _slots: dict[str, asyncio.Semaphore] = field(default_factory=dict, init=False, repr=False)

    @contextlib.asynccontextmanager
    async def slot(self, config: ProviderConfig) -> AsyncIterator[None]:
        """Hold one of the provider's slots for the block; `Deferred` (`ProviderBusy`) if none
        frees up within `wait_s`."""
        if config.max_concurrency is None:
            yield
            return
        slots = self._slots.setdefault(config.name, asyncio.Semaphore(config.max_concurrency))
        try:
            async with asyncio.timeout(self.wait_s):
                await slots.acquire()
        except TimeoutError:
            log.info("provider busy: deferring", extra={"provider": config.name})
            wait = self.retry_s + self.rng.uniform(0, self.retry_s)
            raise Deferred(datetime.now(UTC) + timedelta(seconds=wait), "ProviderBusy") from None
        try:
            yield
        finally:
            slots.release()


# --- Queue age --------------------------------------------------------------------------------

# Per stage queue: jobs due (no schedule, or a schedule already passed) and not started. A job is
# due from its schedule time, or else from when it was deferred (queued).
_QUEUE_AGES = text("""
    SELECT j.queue_name AS stage, count(*) AS due,
           max(now() - coalesce(j.scheduled_at, e.at, now())) AS oldest
    FROM procrastinate_jobs j
    LEFT JOIN LATERAL (
      SELECT min(ev.at) AS at FROM procrastinate_events ev
      WHERE ev.job_id = j.id AND ev.type = 'deferred'
    ) e ON true
    WHERE j.status = 'todo' AND j.queue_name = ANY(:stages)
      AND (j.scheduled_at IS NULL OR j.scheduled_at <= now())
    GROUP BY j.queue_name
""")


@dataclass(frozen=True)
class QueueAge:
    stage: str
    due: int
    oldest: timedelta


async def queue_ages(sessions: async_sessionmaker[AsyncSession]) -> list[QueueAge]:
    """Each stage with due jobs waiting: how many, and how long the oldest has waited. Runs as
    `maintenance` (it reads the job tables)."""
    async with sessions() as session, session.begin():
        rows = (await session.execute(_QUEUE_AGES, {"stages": list(STAGES)})).all()
    return sorted(
        (QueueAge(r.stage, int(r.due), r.oldest) for r in rows), key=lambda a: STAGES.index(a.stage)
    )


async def alert_queue_age(
    sessions: async_sessionmaker[AsyncSession], threshold: timedelta = QUEUE_AGE_ALERT
) -> list[QueueAge]:
    """Log a warning for each stage whose oldest due job has waited past `threshold`; returns
    those stages."""
    late = [a for a in await queue_ages(sessions) if a.oldest > threshold]
    for age in late:
        log.warning(
            "queue age alert: oldest due %s job has waited %s (%d due)",
            age.stage,
            age.oldest,
            age.due,
            extra={"stage": age.stage},
        )
    return late
