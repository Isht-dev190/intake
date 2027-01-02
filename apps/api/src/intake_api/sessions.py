"""People sign-in and web sessions (S5.2; D19, D37; ADR 0021, proposed).

FastAPI owns accounts and sessions; the web app holds only an opaque session token and forwards
it, and has no database role (D37).

- **Accounts are per tenant** (`users`, migration 0013): the person names the workspace (the
  tenant ID) with their email and password, and the account is looked up under that tenant, as
  API keys are (ADR 0017, 0019). There is no cross-tenant lookup.
- **Passwords** are hashed with the standard library's scrypt (no password-hashing library is
  installed); the parameters are stored with each hash. An unknown workspace, an unknown email,
  a disabled account and a wrong password all get the same 401 after the same hash work.
- **Session tokens** are `ises_<tenant>_<secret>`: the tenant UUID and 32 random bytes, both
  lowercase base32, like API keys. Only the SHA-256 of the whole token is stored; a session has
  an absolute expiry, an idle timeout and a revocation time, and dies with its account, when
  the account is disabled or when its password changes (the session keeps the account's
  `password_changed_at` from its sign-in, and must still match it).
- **Transport:** `Authorization: Bearer <token>` (what the Next.js server sends; not ambient,
  so no CSRF exposure), or the `intake_session` cookie the API sets (HttpOnly, SameSite=Strict)
  for a browser talking to the API directly. A cookie request that changes state must carry an
  allowed `Origin`, else 403.
- Neither a password nor a token, nor anything derived from them, is ever logged.

Accounts are created and managed by `intake-users`, run by an operator as `migrator`.
"""

import argparse
import asyncio
import base64
import contextvars
import getpass
import hashlib
import hmac
import logging
import re
import secrets
import sys
import unicodedata
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import Annotated, Any, Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, SecretStr
from sqlalchemy import Interval, LargeBinary, and_, bindparam, insert, select, update
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql import func

from intake_api import logs
from intake_api.dbadmin import AdminSettings, libpq_dsn
from intake_api.schema import users, web_sessions
from intake_api.settings import Settings
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID, tenant_session

log = logging.getLogger(__name__)

TOKEN_PREFIX = "ises_"  # noqa: S105 (a format marker, not a secret)
COOKIE = "intake_session"
_TOKEN = re.compile(r"ises_([a-z2-7]{26})_([a-z2-7]{52})")
_SECRET_BYTES = 32
# HTML's email syntax, lowercased; migration 0013 checks the same pattern.
EMAIL = re.compile(r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9-]+(\.[a-z0-9-]+)*$")
EMAIL_MAX = 254
# A policy choice (ADR 0021), not a measurement. The upper bound caps the work a request causes.
PASSWORD_MIN = 12
PASSWORD_MAX = 1024
# `last_seen_at` is stamped at most this often per session (`stamp_interval_s`).
LAST_SEEN_RESOLUTION_S = 60
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _b32(raw: bytes) -> str:
    return base64.b32encode(raw).decode("ascii").rstrip("=").lower()


def _unb32(text: str) -> bytes:
    return base64.b32decode(text.upper() + "=" * (-len(text) % 8))


# -- passwords ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Scrypt:
    n: int
    r: int
    p: int


# One of the equal-cost scrypt settings in OWASP's Password Storage Cheat Sheet (N=2^15, r=8,
# p=3), quoted from memory while offline: ADR 0021 marks it unverified. 32 MiB per hash. Timed on
# the development laptop only (`scripts/time_scrypt.py`, run scrypt-timing-20261227-105128-377-020d;
# ADR 0021 quotes the figures), never on a deployment host (follow-up 111).
SCRYPT = Scrypt(n=2**15, r=8, p=3)
# Bounds on stored parameters, so a tampered row can't make one sign-in allocate unbounded memory.
_N_MAX, _R_MAX, _P_MAX = 2**16, 16, 16
_SALT_BYTES = 16
_HASH_BYTES = 32
_HASH = re.compile(r"scrypt\$n=(\d+),r=(\d+),p=(\d+)\$([A-Za-z0-9+/]+)\$([A-Za-z0-9+/]+)")
# Sign-in hashes run on their own pool of this many threads, so a burst of sign-ins can't take
# all memory, and waiting sign-ins hold no thread of asyncio's default executor (which also
# resolves host names for database connections and the object store). Both bounds are policy
# choices (ADR 0021), not measurements: past `HASH_QUEUE_MAX` waiting, a sign-in gets 503.
HASH_THREADS = 4
HASH_QUEUE_MAX = 64
_HASH_POOL = ThreadPoolExecutor(max_workers=HASH_THREADS, thread_name_prefix="intake-scrypt")
_hash_waiting = 0


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4))


def _scrypt(password: str, salt: bytes, params: Scrypt) -> bytes:
    return hashlib.scrypt(
        unicodedata.normalize("NFKC", password).encode("utf-8"),
        salt=salt,
        n=params.n,
        r=params.r,
        p=params.p,
        maxmem=128 * params.r * (params.n + params.p + 2) + 2**20,
        dklen=_HASH_BYTES,
    )


def hash_password(password: str, params: Scrypt = SCRYPT) -> str:
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = _scrypt(password, salt, params)
    return f"scrypt$n={params.n},r={params.r},p={params.p}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    """True if the password matches. A malformed or out-of-bounds hash is a mismatch."""
    match = _HASH.fullmatch(encoded)
    if match is None:
        return False
    n, r, p = (int(v) for v in match.groups()[:3])
    if not (2 <= n <= _N_MAX and n & (n - 1) == 0 and 1 <= r <= _R_MAX and 1 <= p <= _P_MAX):
        return False
    salt, stored = _unb64(match.group(4)), _unb64(match.group(5))
    if len(stored) != _HASH_BYTES:
        return False
    return hmac.compare_digest(_scrypt(password, salt, Scrypt(n, r, p)), stored)


@cache
def _dummy_hash() -> str:
    """Verified against when there is no account, so that path costs the same hash work. Built
    on the hashing pool the first time (`_verify`), never on the event loop."""
    return hash_password(secrets.token_urlsafe(16))


class SignInBusyError(Exception):
    """Too many sign-ins are waiting for the hashing pool; the caller sees 503."""


def _verify(password: str, encoded: str | None) -> bool:
    return verify_password(password, encoded if encoded is not None else _dummy_hash())


async def _verify_on_pool(password: str, encoded: str | None) -> bool:
    """`verify_password` on the hashing pool. A waiting caller holds no thread; past
    `HASH_QUEUE_MAX` callers in flight it is refused (SignInBusyError) without hashing. The
    hash runs in a copy of the caller's context, so anything it logs carries the request's log
    fields (`run_in_executor` alone would drop them; follow-up 116)."""
    global _hash_waiting
    if _hash_waiting >= HASH_QUEUE_MAX:
        raise SignInBusyError
    _hash_waiting += 1
    try:
        loop = asyncio.get_running_loop()
        context = contextvars.copy_context()
        return await loop.run_in_executor(_HASH_POOL, context.run, _verify, password, encoded)
    finally:
        _hash_waiting -= 1


def normalize_email(email: str) -> str:
    return email.strip().lower()


def check_new_password(password: str) -> None:
    if not PASSWORD_MIN <= len(password) <= PASSWORD_MAX:
        raise ValueError(f"a password has {PASSWORD_MIN} to {PASSWORD_MAX} characters")


# -- tokens ---------------------------------------------------------------------------------


def generate_token(tenant_id: UUID) -> str:
    return f"{TOKEN_PREFIX}{_b32(tenant_id.bytes)}_{_b32(secrets.token_bytes(_SECRET_BYTES))}"


def token_tenant(token: str) -> UUID | None:
    """The tenant of a well-formed token (canonical spelling only), else None."""
    match = _TOKEN.fullmatch(token)
    if match is None:
        return None
    raw = _unb32(match.group(1))
    if len(raw) != 16 or _b32(raw) != match.group(1):
        return None
    return UUID(bytes=raw)


def token_hash(token: str) -> bytes:
    """SHA-256 of the whole token: a 256-bit secret needs no slow hash (as ADR 0019)."""
    return hashlib.sha256(token.encode("ascii")).digest()


# -- sign-in and verification ---------------------------------------------------------------


@dataclass(frozen=True)
class WebSession:
    id: UUID
    tenant_id: UUID
    user_id: UUID
    email: str
    expires_at: datetime


class InvalidCredentialsError(Exception):
    """Why a sign-in was refused, for the server log only; the caller sees one 401."""


class InvalidSessionError(Exception):
    """Why a session was refused, for the server log only; the caller sees one 401."""


async def sign_in(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    workspace: str,
    email: str,
    password: str,
) -> tuple[str, WebSession]:
    """A new session token and its session, or InvalidCredentialsError. Every refusal does the
    same work: one account lookup under the named tenant and one scrypt verification."""
    email = normalize_email(email)
    try:
        tenant_id: UUID | None = UUID(workspace)
    except ValueError:
        tenant_id = None
    row = None
    if tenant_id is not None and tenant_id != PUBLIC_SAMPLES_TENANT_ID and EMAIL.fullmatch(email):
        async with tenant_session(sessions, tenant_id) as session, session.begin():
            row = (
                await session.execute(
                    select(users.c.id, users.c.password_hash, users.c.disabled_at).where(
                        users.c.email == email
                    )
                )
            ).one_or_none()
    encoded: str | None = row.password_hash if row is not None else None
    candidate = password if len(password) <= PASSWORD_MAX else ""
    matches = await _verify_on_pool(candidate, encoded)
    if row is None or tenant_id is None:
        raise InvalidCredentialsError("unknown workspace or account")
    if not matches or len(password) > PASSWORD_MAX:
        raise InvalidCredentialsError("wrong password")
    if row.disabled_at is not None:
        raise InvalidCredentialsError("account disabled")

    token = generate_token(tenant_id)
    ttl = bindparam("ttl", timedelta(seconds=settings.session_ttl_s), type_=Interval)
    async with tenant_session(sessions, tenant_id) as session, session.begin():
        # Only if the account is still enabled with the password just verified.
        created = (
            await session.execute(
                insert(web_sessions)
                .from_select(
                    ["tenant_id", "user_id", "token_hash", "expires_at", "password_changed_at"],
                    select(
                        users.c.tenant_id,
                        users.c.id,
                        bindparam("digest", token_hash(token), type_=LargeBinary),
                        func.now() + ttl,
                        # From the row version this statement read: a password change that
                        # commits after it leaves the session invalid (verify_session).
                        users.c.password_changed_at,
                    ).where(
                        users.c.id == row.id,
                        users.c.disabled_at.is_(None),
                        users.c.password_hash == row.password_hash,
                    ),
                )
                .returning(web_sessions.c.id, web_sessions.c.expires_at)
            )
        ).one_or_none()
    if created is None:
        raise InvalidCredentialsError("account changed during sign-in")
    return token, WebSession(created.id, tenant_id, row.id, email, created.expires_at)


def stamp_interval_s(idle_s: int) -> int:
    """How stale `last_seen_at` may get before a request stamps it again: the resolution, or
    half the idle timeout if that is shorter, so a short timeout is not mostly stamp lag."""
    return min(LAST_SEEN_RESOLUTION_S, idle_s // 2)


def is_idle(now: datetime, last_seen_at: datetime, idle_s: int) -> bool:
    """Whether a session has had no request for `idle_s`. `last_seen_at` lags the last request by
    up to the stamp interval (a request on a fresh stamp doesn't move it), so the check allows
    that much on top: a session ends between `idle_s` and `idle_s` plus the stamp interval after
    its last request, never sooner. Without it, a timeout near the interval signed out people
    still using the app (a request at 59 s left the stamp at 0, and one at 61 s was refused)."""
    return now >= last_seen_at + timedelta(seconds=idle_s + stamp_interval_s(idle_s))


async def verify_session(
    sessions: async_sessionmaker[AsyncSession], settings: Settings, token: str
) -> WebSession:
    """The live session for a token, or InvalidSessionError. Looked up under the token's tenant
    (ADR 0017); times are compared with the database's clock."""
    tenant_id = token_tenant(token)
    if tenant_id is None:
        raise InvalidSessionError("malformed")
    if tenant_id == PUBLIC_SAMPLES_TENANT_ID:
        raise InvalidSessionError("public-samples tenant")
    s, u = web_sessions.c, users.c
    async with tenant_session(sessions, tenant_id) as session, session.begin():
        row = (
            await session.execute(
                select(
                    s.id,
                    s.user_id,
                    s.created_at,
                    s.expires_at,
                    s.last_seen_at,
                    s.revoked_at,
                    s.password_changed_at.label("session_password_changed_at"),
                    u.email,
                    u.disabled_at,
                    u.password_changed_at,
                    func.now().label("now"),
                )
                .select_from(
                    web_sessions.join(users, and_(u.tenant_id == s.tenant_id, u.id == s.user_id))
                )
                .where(s.token_hash == token_hash(token))
            )
        ).one_or_none()
        if row is None:
            raise InvalidSessionError("unknown session")  # an unknown tenant lands here too
        if row.revoked_at is not None:
            raise InvalidSessionError("revoked")
        if row.now >= row.expires_at:
            raise InvalidSessionError("expired")
        if is_idle(row.now, row.last_seen_at, settings.session_idle_s):
            raise InvalidSessionError("idle")
        if row.disabled_at is not None:
            raise InvalidSessionError("account disabled")
        if row.password_changed_at != row.session_password_changed_at:
            raise InvalidSessionError("password changed since sign-in")
        if row.now - row.last_seen_at >= timedelta(
            seconds=stamp_interval_s(settings.session_idle_s)
        ):
            await session.execute(
                update(web_sessions).where(s.id == row.id).values(last_seen_at=func.now())
            )
    return WebSession(row.id, tenant_id, row.user_id, row.email, row.expires_at)


async def revoke_session(sessions: async_sessionmaker[AsyncSession], web: WebSession) -> None:
    async with tenant_session(sessions, web.tenant_id) as session, session.begin():
        await session.execute(
            update(web_sessions)
            .where(web_sessions.c.id == web.id, web_sessions.c.revoked_at.is_(None))
            .values(revoked_at=func.now())
        )


# -- the request side -----------------------------------------------------------------------


def _invalid_session() -> HTTPException:
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        "invalid or expired session",
        headers={"WWW-Authenticate": "Bearer"},
    )


@contextmanager
def _database_errors(what: str) -> Iterator[None]:
    try:
        yield
    except DBAPIError as exc:
        if isinstance(exc, (OperationalError, InterfaceError)):
            log.warning("%s: database unavailable: %s", what, type(exc.orig).__name__)
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "database unavailable, retry later"
            ) from None
        log.error("%s: database refused the request: %s", what, type(exc.orig).__name__)
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "server configuration error"
        ) from None


def check_origin(request: Request) -> None:
    """CSRF guard for the cookie: a request that changes state must name an allowed Origin.
    Browsers send Origin on every cross-site request and on same-origin POSTs; SameSite=Strict
    is the second layer."""
    if request.method in SAFE_METHODS:
        return
    settings: Settings = request.app.state.settings
    if request.headers.get("origin") not in settings.allowed_origins:
        log.info("session refused: cross-site or origin-less %s with the cookie", request.method)
        raise HTTPException(status.HTTP_403_FORBIDDEN, "cross-site request refused")


async def authenticate_session(request: Request, token: str, *, from_cookie: bool) -> WebSession:
    """The verified session, or a 401 (403 for a cookie request failing the Origin check).
    Records the session on `request.state.web_session`."""
    if from_cookie:
        check_origin(request)
    try:
        with _database_errors("session lookup"):
            web = await verify_session(
                request.app.state.sessions, request.app.state.settings, token
            )
    except InvalidSessionError as exc:
        log.info("session refused: %s", exc)  # the reason only, never the token
        raise _invalid_session() from None
    request.state.web_session = web
    logs.bind(tenant_id=web.tenant_id)
    return web


async def current_session(request: Request) -> WebSession:
    """The caller's session, from `Authorization: Bearer ises_...` or else the cookie. An API
    key or any other credential is not a session."""
    header = request.headers.get("authorization")
    if header is not None:
        scheme, _, token = header.strip().partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token.startswith(TOKEN_PREFIX):
            raise _invalid_session()
        return await authenticate_session(request, token, from_cookie=False)
    cookie = request.cookies.get(COOKIE)
    if cookie is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return await authenticate_session(request, cookie, from_cookie=True)


CurrentSession = Annotated[WebSession, Depends(current_session)]

router = APIRouter(prefix="/auth", tags=["auth"])


class SignIn(BaseModel):
    """Plain strings with defaults: a malformed sign-in is the same 401, and validation errors
    can't echo the body (and with it the password) back."""

    model_config = ConfigDict(extra="ignore")
    workspace: str = ""
    email: str = ""
    password: SecretStr = SecretStr("")
    # `token`: the token in the body, for a server that forwards it (the Next.js app). `cookie`:
    # an HttpOnly cookie, for a browser that talks to the API itself; the body has no token.
    transport: Literal["cookie", "token"] = "cookie"


class SessionOut(BaseModel):
    user_id: UUID
    email: str
    tenant_id: UUID
    expires_at: datetime
    token: str | None = None


def _out(web: WebSession, token: str | None = None) -> SessionOut:
    return SessionOut(
        user_id=web.user_id,
        email=web.email,
        tenant_id=web.tenant_id,
        expires_at=web.expires_at,
        token=token,
    )


def _cookie_args(settings: Settings) -> dict[str, Any]:
    return {
        "httponly": True,
        "samesite": "strict",
        "secure": settings.session_cookie_secure,
        "path": "/",
    }


@router.post("/sessions", status_code=status.HTTP_201_CREATED, response_model_exclude_none=True)
async def create_session(body: SignIn, request: Request, response: Response) -> SessionOut:
    settings: Settings = request.app.state.settings
    origin = request.headers.get("origin")
    if origin is not None and origin not in settings.allowed_origins:
        # Login CSRF: another site must not sign the browser in to an account it chose.
        raise HTTPException(status.HTTP_403_FORBIDDEN, "origin not allowed")
    try:
        with _database_errors("sign-in"):
            token, web = await sign_in(
                request.app.state.sessions,
                settings,
                body.workspace,
                body.email,
                body.password.get_secret_value(),
            )
    except SignInBusyError:
        log.warning("sign-in refused: %d sign-ins already waiting to hash", HASH_QUEUE_MAX)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "too many sign-ins at once, retry later",
            headers={"Retry-After": "1"},
        ) from None
    except InvalidCredentialsError as exc:
        log.info("sign-in refused: %s", exc)  # never the email or the password
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "invalid workspace, email or password"
        ) from None
    logs.bind(tenant_id=web.tenant_id)
    log.info("signed in: user %s, tenant %s, session %s", web.user_id, web.tenant_id, web.id)
    if body.transport == "token":
        return _out(web, token)
    expires = web.expires_at.astimezone(UTC)  # Starlette needs datetime.UTC itself
    response.set_cookie(COOKIE, token, expires=expires, **_cookie_args(settings))
    return _out(web)


@router.get("/session", response_model_exclude_none=True)
async def get_session(web: CurrentSession) -> SessionOut:
    return _out(web)


@router.delete("/session", status_code=status.HTTP_204_NO_CONTENT)
async def delete_session(web: CurrentSession, request: Request) -> Response:
    """Sign out: the session is revoked, and the cookie, if any, cleared."""
    with _database_errors("sign-out"):
        await revoke_session(request.app.state.sessions, web)
    log.info("signed out: session %s", web.id)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    response.delete_cookie(COOKIE, **_cookie_args(request.app.state.settings))
    return response


# -- the operator CLI -----------------------------------------------------------------------
# It connects as `migrator` (the admin path, like `intake-keys`) and sets the tenant on every
# transaction: RLS is forced on the table owner too.

_SET_TENANT = "SELECT set_config('app.tenant_id', %s, true)"


@dataclass(frozen=True)
class UserInfo:
    id: UUID
    email: str
    created_at: datetime
    disabled_at: datetime | None
    live_sessions: int


def _checked_email(email: str) -> str:
    email = normalize_email(email)
    if len(email) > EMAIL_MAX or not EMAIL.fullmatch(email):
        raise ValueError("not an email address this system accepts")
    return email


def create_user(migrator_dsn: str, tenant_id: UUID, email: str, password: str) -> UUID:
    if tenant_id == PUBLIC_SAMPLES_TENANT_ID:
        raise ValueError("no account is created for the public-samples tenant")
    email = _checked_email(email)
    check_new_password(password)
    encoded = hash_password(password)
    with psycopg.connect(migrator_dsn) as conn, conn.transaction():
        conn.execute(_SET_TENANT, (str(tenant_id),))
        row = conn.execute(
            "INSERT INTO users (tenant_id, email, password_hash) VALUES (%s, %s, %s) RETURNING id",
            (tenant_id, email, encoded),
        ).fetchone()
    if row is None:
        raise RuntimeError("insert returned no row")
    return UUID(str(row[0]))


def _revoke_all(conn: psycopg.Connection[Any], user_id: object) -> int:
    cur = conn.execute(
        "UPDATE web_sessions SET revoked_at = now() WHERE user_id = %s AND revoked_at IS NULL",
        (user_id,),
    )
    return cur.rowcount


def _change(
    migrator_dsn: str, tenant_id: UUID, email: str, assignment: str, args: tuple[Any, ...]
) -> bool:
    """Apply `SET <assignment>` to the account and revoke its live sessions."""
    with psycopg.connect(migrator_dsn) as conn, conn.transaction():
        conn.execute(_SET_TENANT, (str(tenant_id),))
        row = conn.execute(
            f"UPDATE users SET {assignment} WHERE email = %s RETURNING id",  # noqa: S608 (fixed SQL)
            (*args, normalize_email(email)),
        ).fetchone()
        if row is None:
            return False
        _revoke_all(conn, row[0])
    return True


def set_password(migrator_dsn: str, tenant_id: UUID, email: str, password: str) -> bool:
    """A new password; every session signed in before it dies. False if there's no account."""
    check_new_password(password)
    encoded = hash_password(password)
    return _change(
        migrator_dsn,
        tenant_id,
        email,
        "password_hash = %s, password_changed_at = now()",
        (encoded,),
    )


def disable_user(migrator_dsn: str, tenant_id: UUID, email: str) -> bool:
    return _change(migrator_dsn, tenant_id, email, "disabled_at = coalesce(disabled_at, now())", ())


def revoke_user_sessions(migrator_dsn: str, tenant_id: UUID, email: str) -> int | None:
    """How many live sessions were revoked; None if there is no such account."""
    with psycopg.connect(migrator_dsn) as conn, conn.transaction():
        conn.execute(_SET_TENANT, (str(tenant_id),))
        row = conn.execute(
            "SELECT id FROM users WHERE email = %s", (normalize_email(email),)
        ).fetchone()
        if row is None:
            return None
        return _revoke_all(conn, row[0])


def list_users(migrator_dsn: str, tenant_id: UUID) -> list[UserInfo]:
    with psycopg.connect(migrator_dsn) as conn, conn.transaction():
        conn.execute(_SET_TENANT, (str(tenant_id),))
        rows = conn.execute(
            "SELECT u.id, u.email, u.created_at, u.disabled_at,"
            " (SELECT count(*) FROM web_sessions s WHERE s.user_id = u.id"
            "  AND s.revoked_at IS NULL AND s.expires_at > now())"
            " FROM users u ORDER BY u.created_at"
        ).fetchall()
    return [UserInfo(*r) for r in rows]


def _read_password() -> str:
    """From the terminal without echo (asked twice), or the first line of piped stdin."""
    if sys.stdin.isatty():
        first = getpass.getpass("password: ")
        if getpass.getpass("password again: ") != first:
            raise ValueError("the two passwords differ")
        return first
    return sys.stdin.readline().removesuffix("\n").removesuffix("\r")


def _when(value: datetime | None) -> str:
    return value.isoformat(timespec="seconds") if value is not None else "-"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="intake-users",
        description="Manage sign-in accounts. Passwords are read from stdin, never arguments.",
    )
    actions = parser.add_subparsers(dest="action", required=True)
    for name, text in (
        ("create", "create an account (password from stdin)"),
        ("set-password", "set a new password (from stdin); signs the account out everywhere"),
        ("disable", "disable an account; signs it out everywhere"),
        ("revoke-sessions", "sign an account out everywhere"),
    ):
        sub = actions.add_parser(name, help=text)
        sub.add_argument("--tenant", type=UUID, required=True)
        sub.add_argument("--email", required=True)
    listing = actions.add_parser("list", help="list a tenant's accounts")
    listing.add_argument("--tenant", type=UUID, required=True)
    args = parser.parse_args(argv)
    # A command a person runs: its output is printed; log lines (its own and its libraries')
    # go through the same redaction backstop as every entry point, as plain text (follow-up 120).
    logs.configure(logging.WARNING, "text")
    dsn = libpq_dsn(AdminSettings().migrator_database_url)

    def fail(message: str) -> int:
        print(f"intake-users: {message}", file=sys.stderr)
        return 1

    try:
        if args.action == "create":
            user_id = create_user(dsn, args.tenant, args.email, _read_password())
            print(f"created account {user_id} in tenant {args.tenant}")
            return 0
        if args.action == "set-password":
            if not set_password(dsn, args.tenant, args.email, _read_password()):
                return fail("no such account in that tenant")
            print("password set; the account's sessions are revoked")
            return 0
        if args.action == "disable":
            if not disable_user(dsn, args.tenant, args.email):
                return fail("no such account in that tenant")
            print("account disabled; its sessions are revoked")
            return 0
        if args.action == "revoke-sessions":
            count = revoke_user_sessions(dsn, args.tenant, args.email)
            if count is None:
                return fail("no such account in that tenant")
            print(f"revoked {count} session(s)")
            return 0
    except ValueError as exc:
        return fail(str(exc))
    except psycopg.errors.ForeignKeyViolation:
        return fail("no such tenant")
    except psycopg.errors.UniqueViolation:
        return fail("that tenant already has an account with this email")
    for u in list_users(dsn, args.tenant):
        state = f"disabled {_when(u.disabled_at)}" if u.disabled_at else "active"
        print(
            f"{u.id}  {u.email}  created {_when(u.created_at)}  {state}  sessions {u.live_sessions}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
