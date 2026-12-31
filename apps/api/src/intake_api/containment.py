"""Failure containment for model providers (ADR 0015 §2.3): the provider pause, the
per-provider bulkhead, and the queue-age alert. None of them retries anything: the queue stays
the one retry layer. Every number below is a first value, not measured (ADR 0015: tuned from the
drills).

Provider pause
- The extract stage reports every model call's outcome here. `PAUSE_AFTER_FAILURES` transient
  failures in a row (timeouts, connection errors, 5xx, 408, 429) pause the provider until
  `paused_until`, as ADR 0015 decides. Failures in a row are counted again from one after
  `FAILURE_WINDOW_S` without any, so old failures don't add up with a new one.
- `pause_on_quota` (setting `INTAKE_EXTRACT_PAUSE_ON_QUOTA`, on by default since the
  maintainer's decision A10 of 2026-12-27, ADR 0015 amendment): a single 429 whose body names a
  per-day quota (`is_daily_quota`: a `QuotaFailure` quotaId containing `PerDay`, the eval
  harness's `_daily_quota` rule) pauses at once, for the longer of its Retry-After header and
  its `RetryInfo` delay, at least `QUOTA_WAIT_DEFAULT_S` (`quota_pause_s`; a daily quota belongs
  to the provider, not to the document, and every call until it resets would fail the same
  way), and such a 429 during a pause can lengthen it. Any other 429
  (a per-minute rate limit, or one naming no quota) counts as one failure like a 5xx, so the
  `PAUSE_AFTER_FAILURES` rule applies to it.
- Only a call admitted under the current pause epoch counts: `pause_epoch` goes up each time a
  pause starts, and each ticket carries the epoch it was admitted under. A failure from a call
  admitted before the latest pause began is already accounted for: it starts no new pause, adds
  no backoff step and never touches the probe lease of the caller now probing.
- While it is paused, `admit` raises `Deferred` (reason `ProviderPaused`) for the pause's end
  plus a random 0 to `RESUME_JITTER_S`: the document waits without using an attempt and without
  calling the provider.
- Once the pause has ended, the first caller takes the probe lease and makes the call. Its
  lease covers what the probe does before its outcome is known: `probe_lease_s(config)`, the
  inputs and the bulkhead wait (`PROBE_PREP_S`) plus one call (the provider's timeout) plus
  `PROBE_REPORT_S`, at most `PROBE_LEASE_S`; right before the call, `calling` sets the lease to
  end one call's timeout plus `PROBE_REPORT_S` from then, so it never runs out while the call is
  live. Every other caller defers to the lease's end plus a random 0 to `PROBE_JITTER_S`
  (follow-up 107: one deferred stage run per waiting document per probe, instead of one every
  30 to 45 s). The probe's success ends the pause and wakes the documents waiting on it
  (follow-up 178; "Waking" below). Its transient failure pauses again with exponential backoff
  (`PAUSE_BASE_S` x 2^(pauses - 1), capped at `PAUSE_CAP_S`), or for the quota wait on a 429.
  A probe that ends with no outcome (cancelled, a spend cap, a bug) releases its lease, so the
  next caller probes; a lease left by a dead worker expires at its end.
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
- A failed probe is, by default, an attempt of the probing document too (ADR 0015 as
  accepted), so a long outage sends probing documents dead (follow-up 118). Proposed, off by
  default (`INTAKE_EXTRACT_FREE_PROBES`, `ExtractStage.free_probes`): `failed` returns the new
  pause's end for a failed probe, and the extract stage defers the document to it
  (`PROBE_FAILED`) instead of using an attempt, at most that many times per document
  generation (counted again after a dead mark, so a manual retry gives a fresh set).
- Per provider: a paused Gemini doesn't stop Ollama or the rules baseline. There is no failover
  to another provider: the configured model stays the one that extracts (ADR 0014), and the
  data guard (ADR 0004) is untouched.

Waking (follow-up 178)
- A success that clears a pause (the probe's, or any other call's) brings forward the extract
  jobs of the documents waiting on it, so they don't wait out the probe's lease (about 3.5 min
  with Ollama's 120 s timeout) or the rest of the pause. A waiting document is one whose
  scheduled extract job is `todo` and whose latest extract stage run is `deferred` with error
  class `ProviderPaused` (or `ProviderProbeFailed`, a free probe's; follow-up 118). At most
  `WAKE_MAX` of them, soonest first, from the `WAKE_SCAN` extract jobs due soonest. They are
  staggered, not woken at once: the i-th (from 0) is rescheduled to now + (i // cap) x
  `WAKE_STEP_S` plus a random 0 to `WAKE_JITTER_S`, where cap is the provider's
  `max_concurrency` (`WAKE_PER_STEP` when it has none), and never later than its own schedule.
  The bulkhead still caps the calls: a woken document that finds no slot defers (`ProviderBusy`)
  as before. Documents past `WAKE_MAX` keep their schedule.
- A deferral doesn't record which provider it waited on, so a document waiting on another
  provider's pause can be woken too; it then finds that pause and defers again (one more
  deferred stage run). With one configured provider, the usual extract worker, it is exact.
- Extract reads the jobs (`procrastinate_jobs`, SELECT and UPDATE, migration 0002) and each
  tenant's stage runs through the tenant session (RLS). Best effort: a failure is logged and
  the documents wait out their schedule.
- The extract stage wakes after its provider slot is released (follow-up 440): its success
  only marks the ticket (`answered(..., wake_now=False)`), and `wake_after` runs once the call
  and its repair are over and the slot is back, so a wake over many tenants never holds a slot
  the cap counts. Either way the wake is bounded by `WAKE_TIMEOUT_S` (a first value, not
  measured): a slow one is logged and the rest of the documents keep their schedule. Since
  follow-up 472 the extract stage starts `wake_after` as a task of its own and returns, so the
  wake runs outside the stage's timeout and after its result commits: a timeout during a wake
  can no longer record a succeeded model call as a timeout and have its retry call again
  (`ExtractStage.settle` awaits a running wake; the worker does before it exits, up to the
  wake's bound; a worker killed outright in those seconds cuts the wake short, and the
  documents it had not reached keep their schedule).

Bulkheads
- Per stage: one queue and one worker process per stage, each with its own `--concurrency`
  (ADR 0012). Procrastinate 3.12 limits concurrency per worker; it has no cap per queue across
  workers.
- Per provider: `ProviderBulkhead` caps the calls in flight to each provider
  (`ProviderConfig.max_concurrency`; None means no cap beyond the worker's). Given the extract
  sessions, the cap is shared by every extract worker process (follow-up 104): a call holds one
  of the provider's slot leases in `provider_slots` (migration 0022), taken and released in
  short transactions, so no transaction is open while the call runs. A lease lasts
  `SLOT_LEASE_S` and a heartbeat renews it every `SLOT_RENEW_S` while the call holds the slot
  (follow-up 179), so a killed worker's slot frees itself within `SLOT_LEASE_S` (it lasted the
  stage timeout, 300 s, before). A renewal that fails is logged and tried again at the next
  beat; one that finds the lease taken over (it ran out, say while the database was out of
  reach, and another call took the slot) stops, logged, and the call goes on. Within one
  process an in-process semaphore comes first, so a process never polls the database for a slot
  it holds itself. A job waits at most `BUSY_WAIT_S` for a slot
  (polling every `SLOT_POLL_S` plus jitter for a database lease), then defers (`ProviderBusy`)
  for `BUSY_RETRY_S` plus jitter. The wait fits the stage timeout: 10 s plus two calls of at
  most 140 s is under 300 s. Without sessions (tests, a caller with no database) the cap is per
  process. Lowering a cap takes effect at once: slots numbered past it are never taken.

Provider state (follow-up 105)
- `provider_states` reads the pauses not yet cleared by a success, for `/healthz/ready` and
  `GET /runs/summary`, as `api` (a SELECT on four columns, migration 0022): the provider, its
  state (`paused`; `probing`, a live probe lease; `pause_ended`, the next call probes), the
  pause's end and the reason (an error class and HTTP status, never a provider message).

Queue age
- `queue_ages` is the age of each stage's oldest job that is due and not started;
  `alert_queue_age` logs a warning for each stage past `QUEUE_AGE_ALERT` (the maintenance
  worker runs it every minute; Sentry picks warnings up in S7).
"""

import asyncio
import contextlib
import logging
import random
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from intake_api.providers import ProviderConfig, ProviderUnavailableError
from intake_api.queue import EXPORT_QUEUE, STAGES, Deferred
from intake_api.tenancy import tenant_session

log = logging.getLogger(__name__)

PAUSE_AFTER_FAILURES: Final = 3  # N in ADR 0015
FAILURE_WINDOW_S: Final = 600.0
PAUSE_BASE_S: Final = 60.0
PAUSE_CAP_S: Final = 3600.0
# The longest probe lease: as long as a stage may run (StageRunner's timeout).
PROBE_LEASE_S: Final = 300.0
# A probe's work before its call (the inputs, the bulkhead wait) and after it (the report).
PROBE_PREP_S: Final = 60.0
PROBE_REPORT_S: Final = 15.0
# Callers waiting on a probe resume up to this long after its lease ends.
PROBE_JITTER_S: Final = 15.0
RESUME_JITTER_S: Final = 60.0
BUSY_WAIT_S: Final = 10.0
BUSY_RETRY_S: Final = 30.0
# A slot lease, renewed by a heartbeat while the call runs (follow-up 179): a killed worker's
# slot frees itself within SLOT_LEASE_S. Three beats per lease, so two can fail in a row.
SLOT_LEASE_S: Final = 60.0
SLOT_RENEW_S: Final = 20.0
SLOT_POLL_S: Final = 0.5
# Waking the documents that wait on a pause once a success clears it (follow-up 178).
WAKE_SCAN: Final = 200
WAKE_MAX: Final = 50
WAKE_PER_STEP: Final = 4
WAKE_STEP_S: Final = 20.0
WAKE_JITTER_S: Final = 5.0
WAKE_TIMEOUT_S: Final = 10.0
# The deferral of a free probe (follow-up 118; `ExtractStage.free_probes`): a probe whose call
# failed transiently, deferred to the next pause's end instead of using an attempt. Woken like
# `ProviderPaused` when a success clears the pause.
PROBE_FAILED: Final = "ProviderProbeFailed"
WAITING_ON_PAUSE: Final = frozenset({"ProviderPaused", PROBE_FAILED})
QUEUE_AGE_ALERT: Final = timedelta(minutes=15)

# How long a quota or rate limit (HTTP 429) holds things up: the provider's Retry-After, kept
# within these bounds, or the default when it sends none. Used for the document's own deferral
# (`extract.deferral_for`) and for the provider's pause.
QUOTA_WAIT_MIN_S: Final = 30.0
QUOTA_WAIT_MAX_S: Final = 24 * 3600.0
QUOTA_WAIT_DEFAULT_S: Final = 15 * 60.0


def is_daily_quota(exc: ProviderUnavailableError) -> bool:
    """A 429 whose body names a per-day quota: the eval harness's `_daily_quota` rule
    (`intake_evals.adapters`), quota ids only. A long `RetryInfo` delay alone doesn't count."""
    return exc.status == 429 and any("PerDay" in quota for quota in exc.quota_ids)


def quota_pause_s(exc: ProviderUnavailableError) -> float:
    """How long a daily quota pauses its provider: the longer of the Retry-After header and the
    body's `RetryInfo` delay, bounded by `quota_wait_s`, and at least `QUOTA_WAIT_DEFAULT_S`.
    Both are taken alike (follow-up 314): a short wait on a per-day quota, from either, would
    otherwise probe it every `QUOTA_WAIT_MIN_S` until the reset (review of wave 11). The two
    real per-day 429s on record sent no Retry-After and `RetryInfo` 74808 s and 76552 s
    (docs/research/2026-12-26-gemini-free-tier-quota.md,
    docs/runs/stopped-eval-20261227-103631-848-f94c.json), so the floor didn't apply to them;
    no per-day 429 with a Retry-After header has been seen."""
    waits = [w for w in (exc.retry_after_s, exc.retry_delay_s) if w is not None]
    return max(quota_wait_s(max(waits) if waits else None), QUOTA_WAIT_DEFAULT_S)


def quota_wait_s(retry_after_s: float | None) -> float:
    wait = QUOTA_WAIT_DEFAULT_S if retry_after_s is None else retry_after_s
    return min(max(wait, QUOTA_WAIT_MIN_S), QUOTA_WAIT_MAX_S)


def backoff_s(pauses: int) -> float:
    """The length of the `pauses`-th pause in a row (from 1)."""
    return min(PAUSE_CAP_S, PAUSE_BASE_S * 2 ** max(pauses - 1, 0))


def probe_lease_s(config: ProviderConfig) -> float:
    """The probe lease taken at admission: the work before the call, one call, the report."""
    return min(PROBE_LEASE_S, PROBE_PREP_S + config.timeout_s + PROBE_REPORT_S)


def call_lease_s(config: ProviderConfig) -> float:
    """The probe lease from the moment its call starts: one call and the report."""
    return min(PROBE_LEASE_S, config.timeout_s + PROBE_REPORT_S)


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
    # A success of this ticket cleared a pause and the wake waits for `wake_after` (follow-up
    # 440); `wake_cap` is the provider's `max_concurrency` for the stagger.
    wake: bool = False
    wake_cap: int | None = None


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
_RENEW = text("""
    UPDATE provider_pauses
    SET probe_until = now() + make_interval(secs => :lease_s), updated_at = now()
    WHERE provider = :provider AND probe_token = :token
""")
# Waking (follow-up 178): the extract jobs scheduled ahead, soonest first; then, per tenant (RLS),
# each one's document's latest extract stage run; then the chosen jobs brought forward, only if
# still waiting and only to an earlier time.
_WAITING_JOBS = text("""
    SELECT id, scheduled_at, args ->> 'tenant_id' AS tenant, args ->> 'document_id' AS document,
           args ->> 'generation' AS generation, now() AS now
    FROM procrastinate_jobs
    WHERE queue_name = 'extract' AND status = 'todo' AND scheduled_at > now()
    ORDER BY scheduled_at, id
    LIMIT :scan
""")
_LATEST_EXTRACT_RUNS = text("""
    SELECT DISTINCT ON (document_id, generation) document_id, generation, outcome, error_class
    FROM stage_runs
    WHERE stage = 'extract' AND document_id = ANY(:ids)
    ORDER BY document_id, generation, attempt DESC
""")
_WAKE = text("""
    UPDATE procrastinate_jobs j SET scheduled_at = w.at
    FROM unnest(CAST(:ids AS bigint[]), CAST(:times AS timestamptz[])) AS w(id, at)
    WHERE j.id = w.id AND j.queue_name = 'extract' AND j.status = 'todo' AND j.scheduled_at > w.at
""")


@dataclass
class ProviderPauses:
    """The provider pause. `sessions` connect as `extract` (the only role with rights on
    `provider_pauses`); no tenant is set, the table has none."""

    sessions: async_sessionmaker[AsyncSession]
    pause_after: int = PAUSE_AFTER_FAILURES
    pause_on_quota: bool = True
    failure_window: timedelta = timedelta(seconds=FAILURE_WINDOW_S)
    wake_timeout_s: float = WAKE_TIMEOUT_S
    rng: random.Random = field(default_factory=random.Random, compare=False, repr=False)

    async def admit(self, provider: str, lease_s: float = PROBE_LEASE_S) -> Ticket:
        """A ticket to call `provider`, or `Deferred` while it is paused or being probed. A
        caller that becomes the probe holds the lease for `lease_s` (`probe_lease_s`)."""
        if not 0 < lease_s <= PROBE_LEASE_S:
            raise ValueError(f"a probe lease must be over 0 and at most {PROBE_LEASE_S} s")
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
                # Wait out the probe (follow-up 107): by the lease's end it has an outcome.
                jitter = timedelta(seconds=self.rng.uniform(0, PROBE_JITTER_S))
                raise Deferred(row.probe_until + jitter, "ProviderPaused")
            token = uuid4()
            await session.execute(
                _TAKE_LEASE, {"provider": provider, "token": token, "lease_s": lease_s}
            )
        log.info("provider pause over: probing", extra=ctx)
        return Ticket(provider, token, row.pause_epoch)

    async def calling(self, ticket: Ticket, lease_s: float) -> None:
        """The probe's call starts now: its lease ends `lease_s` (`call_lease_s`) from now, so
        it covers the whole call however long the work before it took. A lease another caller
        has taken over meanwhile is left alone, and this ticket is no longer the probe."""
        if ticket.probe is None:
            return
        if not 0 < lease_s <= PROBE_LEASE_S:
            raise ValueError(f"a probe lease must be over 0 and at most {PROBE_LEASE_S} s")
        async with self.sessions() as session, session.begin():
            renewed = await session.execute(
                _RENEW, {"provider": ticket.provider, "token": ticket.probe, "lease_s": lease_s}
            )
        if renewed.rowcount == 0:  # type: ignore[attr-defined]
            ticket.probe = None

    async def answered(
        self, ticket: Ticket, cap: int | None = None, *, wake_now: bool = True
    ) -> None:
        """The provider answered (a reply, or a refusal): its failures and any pause are
        cleared. A cleared pause wakes the documents waiting on it (`wake_waiters`, staggered by
        `cap`, the provider's `max_concurrency`, within `wake_timeout_s`): here, or with
        `wake_now=False` only when the caller calls `wake_after` (follow-up 440)."""
        ticket.probe = None
        async with self.sessions() as session, session.begin():
            old = (await session.execute(_RESET, {"provider": ticket.provider})).one_or_none()
        if old is not None and old.paused_until is not None:
            log.info(
                "provider resumed after %d pause(s)",
                old.pauses,
                extra={"provider": ticket.provider},
            )
            if wake_now:
                await self._wake(ticket.provider, cap)
            else:
                ticket.wake, ticket.wake_cap = True, cap

    async def wake_after(self, ticket: Ticket) -> int:
        """The wake a `wake_now=False` success left on the ticket, once (follow-up 440): how
        many documents were rescheduled; 0 when there is none, or it failed (logged)."""
        if not ticket.wake:
            return 0
        ticket.wake = False
        return await self._wake(ticket.provider, ticket.wake_cap)

    async def _wake(self, provider: str, cap: int | None) -> int:
        """`wake_waiters` within `wake_timeout_s`, best effort: a failure or a timeout is
        logged, and the documents keep their schedule."""
        try:
            async with asyncio.timeout(self.wake_timeout_s):
                return await self.wake_waiters(provider, cap)
        except Exception as error:  # a TimeoutError too
            log.warning(
                "waking the documents waiting on the provider failed (%s); they keep their"
                " schedule",
                type(error).__name__,
                extra={"provider": provider},
            )
            return 0

    async def wake_waiters(self, provider: str, cap: int | None = None) -> int:
        """Bring forward the extract jobs of documents waiting on a pause (follow-up 178; see
        "Waking" in the module docstring). Returns how many were rescheduled."""
        per_step = cap if cap is not None and cap > 0 else WAKE_PER_STEP
        async with self.sessions() as session, session.begin():
            jobs = (await session.execute(_WAITING_JOBS, {"scan": WAKE_SCAN})).all()
        if not jobs:
            return 0
        now = jobs[0].now
        by_tenant: dict[UUID, list[tuple[Any, UUID, int]]] = {}
        for job in jobs:
            try:
                tenant, doc, generation = UUID(job.tenant), UUID(job.document), int(job.generation)
            except (TypeError, ValueError):
                continue  # not a stage job's arguments: never touched
            by_tenant.setdefault(tenant, []).append((job, doc, generation))
        waiting: list[Any] = []
        for tenant, rows in by_tenant.items():
            async with tenant_session(self.sessions, tenant) as session, session.begin():
                latest = (
                    await session.execute(_LATEST_EXTRACT_RUNS, {"ids": [r[1] for r in rows]})
                ).all()
            paused = {
                (r.document_id, r.generation)
                for r in latest
                if r.outcome == "deferred" and r.error_class in WAITING_ON_PAUSE
            }
            waiting += [job for job, doc, generation in rows if (doc, generation) in paused]
        waiting.sort(key=lambda j: (j.scheduled_at, j.id))
        ids: list[int] = []
        times: list[datetime] = []
        for i, job in enumerate(waiting[:WAKE_MAX]):
            step = (i // per_step) * WAKE_STEP_S + self.rng.uniform(0, WAKE_JITTER_S)
            at = now + timedelta(seconds=step)
            if at < job.scheduled_at:
                ids.append(job.id)
                times.append(at)
        if not ids:
            return 0
        async with self.sessions() as session, session.begin():
            result = await session.execute(_WAKE, {"ids": ids, "times": times})
        woken = int(result.rowcount)  # type: ignore[attr-defined]
        log.info(
            "provider pause cleared: woke %d waiting document(s)",
            woken,
            extra={"provider": provider},
        )
        return woken

    async def failed(self, ticket: Ticket, exc: ProviderUnavailableError) -> datetime | None:
        """A transient failure: counted, and it may start or extend the pause. A failure from a
        call admitted under an earlier pause epoch is not counted (see the module docstring).
        Returns the new pause's end when this ticket was the probe (its failure always pauses
        again), None otherwise: the extract stage's free probes defer to it (follow-up 118)."""
        probe, ticket.probe = ticket.probe, None
        provider = ticket.provider
        async with self.sessions() as session, session.begin():
            await session.execute(_ENSURE_ROW, {"provider": provider})
            row = (await session.execute(_LOCK, {"provider": provider})).one()
            is_probe = probe is not None and row.probe_token == probe
            stale = not is_probe and ticket.epoch != row.pause_epoch
            paused = row.paused_until is not None and row.paused_until > row.now
            quota = self.pause_on_quota and is_daily_quota(exc)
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
                wait = quota_pause_s(exc) if quota else backoff_s(pauses)
                until = row.now + timedelta(seconds=wait)
            elif paused and quota:
                # A quota says how long it lasts: it can lengthen a pause, never shorten it.
                until = max(until, row.now + timedelta(seconds=quota_pause_s(exc)))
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
        return until if is_probe else None

    async def release(self, ticket: Ticket) -> None:
        """End a probe that produced no outcome, so the next caller probes."""
        probe, ticket.probe = ticket.probe, None
        if probe is None:
            return
        async with self.sessions() as session, session.begin():
            await session.execute(_RELEASE, {"provider": ticket.provider, "token": probe})


# --- Bulkhead ---------------------------------------------------------------------------------


# One slot: the lowest-numbered free one below the cap. SKIP LOCKED: two workers asking at once
# never wait on each other's row, and never both take it.
_ENSURE_SLOTS = text("""
    INSERT INTO provider_slots (provider, slot)
    SELECT :provider, s FROM generate_series(0, :cap - 1) AS s
    ON CONFLICT (provider, slot) DO NOTHING
""")
_TAKE_SLOT = text("""
    UPDATE provider_slots p
    SET lease_token = :token, lease_until = now() + make_interval(secs => :lease_s),
        updated_at = now()
    FROM (
      SELECT provider, slot FROM provider_slots
      WHERE provider = :provider AND slot < :cap
        AND (lease_until IS NULL OR lease_until <= now())
      ORDER BY slot LIMIT 1
      FOR UPDATE SKIP LOCKED
    ) free
    WHERE p.provider = free.provider AND p.slot = free.slot
    RETURNING p.slot
""")
_FREE_SLOT = text("""
    UPDATE provider_slots SET lease_token = NULL, lease_until = NULL, updated_at = now()
    WHERE provider = :provider AND slot = :slot AND lease_token = :token
""")
# The heartbeat (follow-up 179): only this call's own lease, never one another call took over.
_RENEW_SLOT = text("""
    UPDATE provider_slots
    SET lease_until = now() + make_interval(secs => :lease_s), updated_at = now()
    WHERE provider = :provider AND slot = :slot AND lease_token = :token
""")


@dataclass(frozen=True)
class SlotLease:
    provider: str
    slot: int
    token: UUID


@dataclass
class ProviderBulkhead:
    """Caps the calls in flight to each provider: in this process, and across every extract
    worker process when `slot` is given the extract sessions (see the module docstring)."""

    wait_s: float = BUSY_WAIT_S
    retry_s: float = BUSY_RETRY_S
    lease_s: float = SLOT_LEASE_S
    renew_s: float = SLOT_RENEW_S
    poll_s: float = SLOT_POLL_S
    rng: random.Random = field(default_factory=random.Random, compare=False, repr=False)
    _slots: dict[str, asyncio.Semaphore] = field(default_factory=dict, init=False, repr=False)
    # Running heartbeats, referenced until they end.
    _beats: set[asyncio.Task[None]] = field(default_factory=set, init=False, repr=False)

    def __post_init__(self) -> None:
        if not 0 < self.renew_s < self.lease_s:
            raise ValueError("a slot lease must be renewed (renew_s) before it ends (lease_s)")

    @contextlib.asynccontextmanager
    async def slot(
        self,
        config: ProviderConfig,
        sessions: async_sessionmaker[AsyncSession] | None = None,
    ) -> AsyncIterator[None]:
        """Hold one of the provider's slots for the block; `Deferred` (`ProviderBusy`) if none
        frees up within `wait_s`. With `sessions` (as `extract`), the slot is also a lease in
        `provider_slots`, shared by every extract worker."""
        cap = config.max_concurrency
        if cap is None:
            yield
            return
        deadline = asyncio.get_running_loop().time() + self.wait_s
        slots = self._slots.setdefault(config.name, asyncio.Semaphore(cap))
        try:
            async with asyncio.timeout_at(deadline):
                await slots.acquire()
        except TimeoutError:
            raise self._busy(config) from None
        lease: SlotLease | None = None
        beat: asyncio.Task[None] | None = None
        try:
            if sessions is not None:
                lease = await self._lease(sessions, config.name, cap, deadline)
                if lease is None:
                    raise self._busy(config)
                beat = asyncio.create_task(self._heartbeat(sessions, lease))
                self._beats.add(beat)
                beat.add_done_callback(self._beats.discard)
            yield
        finally:
            # Nested, so the in-process permit is released even if a second cancel lands while
            # the database lease is being freed (`_free` re-raises CancelledError). The beat is
            # cancelled, not awaited: a renewal that still lands after the free matches no row.
            try:
                if beat is not None:
                    beat.cancel()
                if sessions is not None and lease is not None:
                    await self._free(sessions, lease)
            finally:
                slots.release()

    def _busy(self, config: ProviderConfig) -> Deferred:
        log.info("provider busy: deferring", extra={"provider": config.name})
        wait = self.retry_s + self.rng.uniform(0, self.retry_s)
        return Deferred(datetime.now(UTC) + timedelta(seconds=wait), "ProviderBusy")

    async def _lease(
        self,
        sessions: async_sessionmaker[AsyncSession],
        provider: str,
        cap: int,
        deadline: float,
    ) -> SlotLease | None:
        """A slot lease, polling until `deadline` (an event-loop time); None if none frees.
        Each try is one short transaction: none stays open while waiting or while the slot is
        held."""
        loop = asyncio.get_running_loop()
        token = uuid4()
        params = {"provider": provider, "cap": cap, "token": token, "lease_s": self.lease_s}
        ensured = False
        while True:
            async with sessions() as session, session.begin():
                if not ensured:
                    await session.execute(_ENSURE_SLOTS, params)
                    ensured = True
                slot = (await session.execute(_TAKE_SLOT, params)).scalar_one_or_none()
            if slot is not None:
                return SlotLease(provider, slot, token)
            pause = self.poll_s + self.rng.uniform(0, self.poll_s)
            if loop.time() + pause > deadline:
                return None
            await asyncio.sleep(pause)

    async def _heartbeat(
        self, sessions: async_sessionmaker[AsyncSession], lease: SlotLease
    ) -> None:
        """Renew the lease every `renew_s` until cancelled (follow-up 179). Each renewal is one
        short transaction. A failed one is logged and tried at the next beat; one that finds the
        lease no longer this call's stops."""
        params = {
            "provider": lease.provider,
            "slot": lease.slot,
            "token": lease.token,
            "lease_s": self.lease_s,
        }
        ctx = {"provider": lease.provider}
        while True:
            await asyncio.sleep(self.renew_s)
            try:
                async with sessions() as session, session.begin():
                    renewed = await session.execute(_RENEW_SLOT, params)
            except Exception as error:
                log.warning(
                    "provider slot renewal failed (%s); trying again",
                    type(error).__name__,
                    extra=ctx,
                )
                continue
            if renewed.rowcount == 0:  # type: ignore[attr-defined]
                log.warning("provider slot lease lost: it ran out and was taken over", extra=ctx)
                return

    async def _free(self, sessions: async_sessionmaker[AsyncSession], lease: SlotLease) -> None:
        """Best effort, shielded from a cancel: a lease left behind expires on its own."""

        async def free() -> None:
            async with sessions() as session, session.begin():
                await session.execute(
                    _FREE_SLOT,
                    {"provider": lease.provider, "slot": lease.slot, "token": lease.token},
                )

        try:
            await asyncio.shield(free())
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.warning(
                "provider slot release failed (%s); the lease expires",
                type(error).__name__,
                extra={"provider": lease.provider},
            )


# --- Provider state (follow-up 105) -----------------------------------------------------------

# An error class name and an optional HTTP status, as `ProviderPauses.failed` writes `reason`;
# anything else in the column is not shown.
_REASON = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}(?: [1-5][0-9]{2})?")

_STATES = text("""
    SELECT provider, paused_until, reason, probe_until, now() AS now
    FROM provider_pauses WHERE paused_until IS NOT NULL
    ORDER BY provider
""")

ProviderStateName = Literal["paused", "probing", "pause_ended"]


class ProviderState(BaseModel):
    """A provider whose pause no success has cleared yet (readable by `api`, migration 0022)."""

    provider: str
    # paused: calls defer until `paused_until`. probing: the pause is over and one call is
    # testing the provider while the others wait. pause_ended: the pause is over and no probe
    # is running; the next call probes.
    state: ProviderStateName
    paused_until: datetime
    # The error class and HTTP status that started or extended the pause, such as
    # "ProviderUnavailableError 503"; never a provider message.
    reason: str | None


def degrades(states: list[ProviderState]) -> bool:
    """Processing is held up: some provider's calls are being deferred (paused, or waiting on a
    probe). A provider whose pause has ended with no probe running takes calls again."""
    return any(s.state != "pause_ended" for s in states)


async def provider_states(conn: AsyncConnection | AsyncSession) -> list[ProviderState]:
    """Every provider with a pause not yet cleared by a success, by the database clock. Runs as
    `api` (four columns) or `extract`."""
    states: list[ProviderState] = []
    for r in (await conn.execute(_STATES)).all():
        state: ProviderStateName
        if r.paused_until > r.now:
            state = "paused"
        elif r.probe_until is not None and r.probe_until > r.now:
            state = "probing"
        else:
            state = "pause_ended"
        reason = r.reason if r.reason is not None and _REASON.fullmatch(r.reason) else None
        states.append(
            ProviderState(
                provider=r.provider, state=state, paused_until=r.paused_until, reason=reason
            )
        )
    return states


# --- Queue age --------------------------------------------------------------------------------

# The queues the alert watches: each stage's, and the pushes' (6.6, follow-up 961).
_WATCHED: Final = (*STAGES, EXPORT_QUEUE)

# Per watched queue: jobs due (no schedule, or a schedule already passed) and not started. A job is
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
    stage: str  # or `export`, the pushes' queue
    due: int
    oldest: timedelta


async def queue_ages(sessions: async_sessionmaker[AsyncSession]) -> list[QueueAge]:
    """Each stage, and the `export` queue, with due jobs waiting: how many, and how long the
    oldest has waited. Runs as `maintenance` (it reads the job tables)."""
    async with sessions() as session, session.begin():
        rows = (await session.execute(_QUEUE_AGES, {"stages": list(_WATCHED)})).all()
    return sorted(
        (QueueAge(r.stage, int(r.due), r.oldest) for r in rows),
        key=lambda a: _WATCHED.index(a.stage),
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
