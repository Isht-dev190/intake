"""Write rate limits (follow-ups 17 and 66; ADR 0019 deferred them to here).

Writes are counted twice, in fixed windows held in Postgres (`rate_limits`, migration 0015), so a
limit holds across API processes. A write is a request that creates documents (`POST /documents`,
`POST /emails`, one more write for each further attachment that will create a new document) or
queues pipeline work on an existing one (retry, reprocess). The counters are:
- per caller: the API key (by its prefix), the signed-in account (all its sessions together), the
  loopback dev tenant, or an IMAP mailbox (`imap:<mailbox name>`, charged by the IMAP poller
  against its own limit, `ImapSettings.rate_limit_writes`; migration 0025, follow-up 200);
- per tenant, a coarser limit over all its callers.
The caller's counter is taken first; a caller over its own limit is refused without touching the
tenant's counter, so one noisy key can't use up its tenant's budget for the other keys. Refused
requests still count against the caller. A charge of several writes at once (an email's further
attachments) is all or nothing: a refused one is rolled back, so a client that retries after
`Retry-After` is not charged twice for documents it never got. A refusal is a 429 with
`Retry-After`, the seconds left in the window. The limits are settings (`rate_limit_*`), first
values, not measured.

Work per request is constant: one transaction of at most two single-row UPSERTs on a primary
key. Each counter is one row rolled over in place (a newer window resets it), so there is no
table growth beyond one row per caller and no cleanup job. A fixed window lets a caller send up
to twice its limit across a window boundary; accepted for a coarse abuse guard.

**Fails open.** If the limiter's own database work fails (unreachable, timed out, refused), the
request goes through and a log line says so: a warning for a transient error, an error for a
refusal (a misconfiguration, which would otherwise silently turn limits off). The limit is an
abuse guard, not an access control: authentication has already run, and the upload cap and the
per-run and per-day model-spend caps still bound what one request can cost. An upload needs the
database anyway, so in a real outage it fails on its own insert with a 503; failing closed would
only add a second way for intake to go down.

**Concurrent writes** are capped per API process (`write_slot`, `write_concurrency`): each one
can hold a whole file (up to the upload or email cap) in memory, and memory is a per-process
budget, so this one cap is deliberately process-local. A write over it is refused at once (503
with `Retry-After: 1`) before its body is read, never queued.
"""

import asyncio
import logging
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID

from fastapi import HTTPException, Request, status
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api.settings import Settings
from intake_api.tenancy import tenant_session

log = logging.getLogger(__name__)

TENANT_SCOPE = "tenant"
DEV_SCOPE = "dev"
MAILBOX_SCOPE_PREFIX = "imap:"

# One row per (tenant, scope). The window start is the request's time rounded down to the
# window length (aligned to the epoch). A request in a newer window resets the count to 1; one
# whose transaction started a moment before a concurrent rollover (an older window start) is
# counted in the newer window, never resets it back.
_HIT = text("""
    INSERT INTO rate_limits AS r (tenant_id, scope, window_start, hits)
    VALUES (
      CAST(:tenant_id AS uuid), :scope,
      to_timestamp(floor(extract(epoch FROM statement_timestamp()) / :window_s) * :window_s),
      :n)
    ON CONFLICT (tenant_id, scope) DO UPDATE SET
      hits = CASE WHEN EXCLUDED.window_start > r.window_start THEN :n ELSE r.hits + :n END,
      window_start = GREATEST(r.window_start, EXCLUDED.window_start)
    RETURNING hits,
      extract(epoch FROM r.window_start + make_interval(secs => :window_s)
                         - statement_timestamp())::float8 AS left_s
""")


@dataclass(frozen=True)
class Decision:
    allowed: bool
    # Which limit refused the request (`caller` or `tenant`), and the seconds until its window
    # ends; None when allowed.
    limit: str | None = None
    retry_after_s: int | None = None


ALLOWED = Decision(allowed=True)


class _Refused(Exception):
    """Rolls a refused charge of several writes back (`check_write`)."""

    def __init__(self, decision: Decision) -> None:
        self.decision = decision


def caller_scope(request: Request) -> str:
    """The counter of whoever authenticated this request (`apikeys.authenticate` records it)."""
    prefix = getattr(request.state, "api_key_prefix", None)
    if prefix is not None:
        return f"key:{prefix}"
    web = getattr(request.state, "web_session", None)
    if web is not None:
        return f"user:{web.user_id}"
    return DEV_SCOPE


def mailbox_scope(name: str) -> str:
    """An IMAP mailbox's counter: its config slug (migration 0023), which 0025's CHECK admits."""
    return f"{MAILBOX_SCOPE_PREFIX}{name}"


async def _hit(
    session: AsyncSession, tenant_id: UUID, scope: str, window_s: int, n: int
) -> tuple[int, int]:
    row = (
        await session.execute(
            _HIT, {"tenant_id": str(tenant_id), "scope": scope, "window_s": window_s, "n": n}
        )
    ).one()
    return int(row.hits), max(1, math.ceil(row.left_s))


async def check_write(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: UUID,
    scope: str,
    *,
    window_s: int,
    caller_limit: int,
    tenant_limit: int,
    writes: int = 1,
) -> Decision:
    """Count `writes` writes for the caller and, if the caller is within its limit, for the
    tenant, in one transaction. One refused write still counts; a refused charge of several is
    rolled back whole. A limit of 0 is off, and so is a charge of 0. Never raises for a database
    error: fails open (module docstring)."""
    if (caller_limit <= 0 and tenant_limit <= 0) or writes <= 0:
        return ALLOWED
    try:
        async with tenant_session(sessions, tenant_id) as session, session.begin():
            for limit, which, counter in (
                (caller_limit, "caller", scope),
                (tenant_limit, "tenant", TENANT_SCOPE),
            ):
                if limit <= 0:
                    continue
                hits, left_s = await _hit(session, tenant_id, counter, window_s, writes)
                if hits > limit:
                    refused = Decision(False, which, left_s)
                    if writes > 1:
                        raise _Refused(refused)
                    return refused
    except _Refused as exc:
        return exc.decision
    except (OperationalError, InterfaceError) as exc:
        log.warning("rate limit not checked (database unavailable): %s", type(exc.orig).__name__)
        return ALLOWED
    except DBAPIError as exc:
        log.error("rate limit not checked (database refused): %s", type(exc.orig).__name__)
        return ALLOWED
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        log.warning("rate limit not checked: %s", type(exc).__name__)
        return ALLOWED
    return ALLOWED


async def enforce_write_limit(request: Request, tenant_id: UUID, writes: int = 1) -> None:
    """Raise a 429 with Retry-After if these writes are over the caller's or the tenant's limit
    (all of them counted, or none: `check_write`)."""
    settings: Settings = request.app.state.settings
    decision = await check_write(
        request.app.state.sessions,
        tenant_id,
        caller_scope(request),
        window_s=settings.rate_limit_window_s,
        caller_limit=settings.rate_limit_caller_writes,
        tenant_limit=settings.rate_limit_tenant_writes,
        writes=writes,
    )
    if decision.allowed:
        return
    who = "this caller" if decision.limit == "caller" else "this tenant"
    log.info("write refused: %s rate limit", decision.limit)
    raise HTTPException(
        status.HTTP_429_TOO_MANY_REQUESTS,
        f"rate limit for {who} reached; retry after {decision.retry_after_s} s",
        headers={"Retry-After": str(decision.retry_after_s)},
    )


@asynccontextmanager
async def write_slot(request: Request) -> AsyncIterator[None]:
    """Hold one of this process's write slots for the request, or raise a 503 if none is free."""
    state = request.app.state
    slots: asyncio.Semaphore | None = getattr(state, "write_slots", None)
    if slots is None:
        settings: Settings = state.settings
        # Created on first use, inside the app's event loop; no await before the assignment.
        slots = state.write_slots = asyncio.Semaphore(settings.write_concurrency)
    if slots.locked():
        log.warning("write refused: every write slot of this process is busy")
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "too many uploads in progress, retry shortly",
            headers={"Retry-After": "1"},
        )
    await slots.acquire()
    try:
        yield
    finally:
        slots.release()
