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
key. Each counter is one row rolled over in place (a newer window resets it). A row whose
window ended is deleted by the maintenance worker (`maintenance.prune_rate_limits`, migration
0031; follow-up 540) once it is older than `MAX_WINDOW_S` and a margin, so the table holds the
counters of recent windows only, not one row for every caller or client key ever counted. A
deleted row and an ended one count the same: the next hit starts a new window either way. A
fixed window lets a caller send up to twice its limit across a window boundary; accepted for a
coarse abuse guard.

**Fails open.** If the limiter's own database work fails (unreachable, timed out, refused), the
request goes through and a log line says so: a warning for a transient error, an error for a
refusal (a misconfiguration, which would otherwise silently turn limits off). The limit is an
abuse guard, not an access control: authentication has already run, and the upload cap and the
per-run and per-day model-spend caps still bound what one request can cost. An upload needs the
database anyway, so in a real outage it fails on its own insert with a 503; failing closed would
only add a second way for intake to go down.

**Reads of stored page data** (follow-up 461): `GET /documents/{id}/layout` and
`GET /documents/{id}/pages/{n}/image` read an object from the store per answer (the layout is
also validated whole), so each answer that would read the store is counted, in the same table
and windows, under `read:<caller>` and `read:tenant` (`enforce_read_limit`, migration 0030;
`rate_limit_caller_reads`, `rate_limit_tenant_reads`, first values, not measured). A 304, 404
or 409 is not counted: it costs one indexed query, like every other read route, none of which
is limited.

**OAuth callbacks** (follow-up 163): Google's redirect back to the Drive callback is
unauthenticated, so it is counted per client (`check_callback`), in the same table under the
tenant its state names (`cb:<integration>:<digest>`, migration 0030), so the count holds
across API processes. The client is `client_address`: the ASGI server's client. `intake-api`
turns uvicorn's proxy headers on only for the proxies `Settings.forwarded_allow_ips` lists
(`INTAKE_FORWARDED_ALLOW_IPS`, empty by default; follow-up 543), and then takes the client from
`X-Forwarded-For` only for a peer among them; with none listed the client is the TCP peer, so no
process on the API's loopback can name another address. An IPv6 address is counted by its /64
(`client_key`), which one host usually holds whole. Caveats (follow-up 110): behind a proxy that
is not listed, every client shares the proxy's count; a listed proxy must be the only way in.
The row names the client by an unkeyed SHA-256 prefix of its key, not the address in plain
text; that is no privacy property, as an IPv4 address can be recovered from it by trying every
address (follow-up 540).
The shared count runs after the binding cookie's presence check, so a callback without one
costs no database work. A forged state naming a tenant that doesn't exist (or the
public-samples tenant) is not counted in the table, as there is no row to count it under; the
per-process count (`drive.CallbackLimiter.check`) still bounds it, and the state is refused
next.

**Concurrent writes** are capped per API process (`write_slot`, `write_concurrency`): each one
can hold a whole file (up to the upload or email cap) in memory, and memory is a per-process
budget, so this one cap is deliberately process-local. A write over it is refused at once (503
with `Retry-After: 1`) before its body is read, never queued.
"""

import asyncio
import hashlib
import ipaddress
import logging
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID

from fastapi import HTTPException, Request, status
from sqlalchemy import text
from sqlalchemy.exc import (
    DBAPIError,
    IntegrityError,
    InterfaceError,
    OperationalError,
    SQLAlchemyError,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api.settings import Settings
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID, tenant_session

log = logging.getLogger(__name__)

TENANT_SCOPE = "tenant"
DEV_SCOPE = "dev"
MAILBOX_SCOPE_PREFIX = "imap:"
READ_SCOPE_PREFIX = "read:"
CALLBACK_SCOPE_PREFIX = "cb:"
# Hex characters of the digest a callback counter is named by (migration 0030's CHECK).
CALLBACK_DIGEST_CHARS = 32
# The longest window any limit may be set to: every window setting's upper bound
# (`Settings.rate_limit_window_s`, the Drive and Sheets `callback_window_s`). The maintenance
# pass deletes a row only once its window started longer ago than this and a margin.
MAX_WINDOW_S = 3600
# Postgres's foreign_key_violation: a counter row for a tenant that doesn't exist.
_FOREIGN_KEY_VIOLATION = "23503"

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


def read_scope(scope: str) -> str:
    """The read counter of a caller scope (`caller_scope`) or of the tenant (`TENANT_SCOPE`)."""
    return f"{READ_SCOPE_PREFIX}{scope}"


def client_address(request: Request) -> str:
    """The client address the deployment trusts: the ASGI server's client (uvicorn rewrites it
    from `X-Forwarded-For` only for a peer `INTAKE_FORWARDED_ALLOW_IPS` lists, none by default;
    module docstring), or "" when the server gives none."""
    return request.client.host if request.client else ""


def client_key(address: str) -> str:
    """The unit a client is counted by: an IPv4 address as it is, an IPv6 address by its /64
    (an IPv4-mapped one as its IPv4 address), anything else as given."""
    try:
        parsed = ipaddress.ip_address(address.strip().split("%", 1)[0])
    except ValueError:
        return address
    if isinstance(parsed, ipaddress.IPv6Address):
        if parsed.ipv4_mapped is not None:
            return str(parsed.ipv4_mapped)
        return str(ipaddress.IPv6Network((parsed, 64), strict=False))
    return str(parsed)


def callback_scope(integration: str, address: str) -> str:
    """A callback counter: the integration's name and an unkeyed digest of the client's key
    (the address is not written out, but an IPv4 one can be recovered by trying every address;
    follow-up 540)."""
    digest = hashlib.sha256(client_key(address).encode()).hexdigest()[:CALLBACK_DIGEST_CHARS]
    return f"{CALLBACK_SCOPE_PREFIX}{integration}:{digest}"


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
    tenant_scope: str = TENANT_SCOPE,
) -> Decision:
    """Count `writes` writes for the caller and, if the caller is within its limit, for the
    tenant (its counter `tenant_scope`), in one transaction. One refused write still counts; a
    refused charge of several is rolled back whole. A limit of 0 is off, and so is a charge of
    0. Never raises for a database error: fails open (module docstring)."""
    if (caller_limit <= 0 and tenant_limit <= 0) or writes <= 0:
        return ALLOWED
    try:
        async with tenant_session(sessions, tenant_id) as session, session.begin():
            for limit, which, counter in (
                (caller_limit, "caller", scope),
                (tenant_limit, "tenant", tenant_scope),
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
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        return _failed_open(exc)
    return ALLOWED


def _failed_open(exc: Exception) -> Decision:
    """Allowed, with a log line: the limiter's own database work failed (module docstring)."""
    if isinstance(exc, OperationalError | InterfaceError):
        log.warning("rate limit not checked (database unavailable): %s", type(exc.orig).__name__)
    elif isinstance(exc, DBAPIError):
        log.error("rate limit not checked (database refused): %s", type(exc.orig).__name__)
    else:
        log.warning("rate limit not checked: %s", type(exc).__name__)
    return ALLOWED


async def check_callback(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: UUID,
    integration: str,
    address: str,
    *,
    window_s: int,
    limit: int,
) -> Decision:
    """Count one OAuth callback request from `address` under the tenant its state names
    (module docstring). A limit of 0 is off. A tenant that doesn't exist, or the public-samples
    tenant (which no caller connects), is not counted here. Fails open like `check_write`."""
    if limit <= 0 or tenant_id == PUBLIC_SAMPLES_TENANT_ID:
        return ALLOWED
    scope = callback_scope(integration, address)
    try:
        async with tenant_session(sessions, tenant_id) as session, session.begin():
            hits, left_s = await _hit(session, tenant_id, scope, window_s, 1)
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) == _FOREIGN_KEY_VIOLATION:
            log.info("callback not counted: its state names no tenant")
            return ALLOWED
        return _failed_open(exc)
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        return _failed_open(exc)
    return Decision(False, "client", left_s) if hits > limit else ALLOWED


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


async def enforce_read_limit(request: Request, tenant_id: UUID) -> None:
    """Raise a 429 with Retry-After if this read of stored page data is over the caller's or the
    tenant's read limit (follow-up 461; counted like a write, under the `read:` counters)."""
    settings: Settings = request.app.state.settings
    decision = await check_write(
        request.app.state.sessions,
        tenant_id,
        read_scope(caller_scope(request)),
        window_s=settings.rate_limit_window_s,
        caller_limit=settings.rate_limit_caller_reads,
        tenant_limit=settings.rate_limit_tenant_reads,
        tenant_scope=read_scope(TENANT_SCOPE),
    )
    if decision.allowed:
        return
    who = "this caller" if decision.limit == "caller" else "this tenant"
    log.info("read refused: %s read rate limit", decision.limit)
    raise HTTPException(
        status.HTTP_429_TOO_MANY_REQUESTS,
        f"read rate limit for {who} reached; retry after {decision.retry_after_s} s",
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
