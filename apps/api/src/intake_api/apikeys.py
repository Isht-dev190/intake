"""API keys (5.4, ADR 0019; ADR 0017 for the lookup).

A key is `intk_<tenant>_<secret>`: the tenant UUID and 32 random bytes, both lowercase base32.
The API reads the tenant from the key, sets it, and looks the key up under normal RLS, so there
is no cross-tenant lookup. Only the SHA-256 of the whole key is stored. Every bad key gets the
same 401, and a request that sends a key is never served by the loopback dev tenant.

Keys are created, listed and revoked by `intake-keys`, run by an operator as `migrator`. The
`api` role can only read keys and stamp their last use.

Scopes (ADR 0019, amended 2026-12-31 by the maintainer; migration 0037): `documents`, the
default, reaches every route of the key's tenant. `mcp`, for the Intake MCP server (ADR 0026),
reaches only `MCP_ROUTES`, the reads it makes and the push; anything else answers it 403, so a
leaked MCP key can't upload, review, retry, reprocess or change an integration.
"""

import argparse
import base64
import hashlib
import hmac
import ipaddress
import logging
import re
import secrets
import sys
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final
from uuid import UUID

import psycopg
from fastapi import HTTPException, Request, status
from sqlalchemy import or_, select, update
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql import func

from intake_api import logs
from intake_api.dbadmin import AdminSettings, libpq_dsn
from intake_api.schema import api_keys
from intake_api.sessions import COOKIE, TOKEN_PREFIX, authenticate_session
from intake_api.settings import Settings
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID, tenant_session

log = logging.getLogger(__name__)

KEY_PREFIX = "intk_"
SCOPES = ("documents", "mcp")
DEFAULT_SCOPES: Final = ("documents",)
# The routes an `mcp` key may call: what `intake_api.mcp_server` reads, and the push. A test
# checks each is a real route. Not `GET /review/tasks/{task_id}`: fetching a task refreshes a
# reviewer's claim, a write.
MCP_ROUTES: Final = frozenset(
    {
        ("GET", "/whoami"),
        ("GET", "/documents"),
        ("GET", "/documents/{document_id}"),
        ("GET", "/documents/{document_id}/result"),
        ("GET", "/documents/{document_id}/layout"),
        ("GET", "/documents/{document_id}/pages/{page}/image"),
        ("GET", "/documents/{document_id}/deliveries"),
        ("GET", "/documents/{document_id}/exports"),
        ("POST", "/documents/{document_id}/exports"),
        ("GET", "/runs/stages"),
        ("GET", "/runs/evals"),
        ("GET", "/review/tasks"),
        ("GET", "/destinations"),
    }
)
PREFIX_CHARS = 8
_SECRET_BYTES = 32
_KEY = re.compile(r"intk_([a-z2-7]{26})_([a-z2-7]{52})")
# `last_used_at` is stamped at most this often per key, so a busy key isn't a write per request.
LAST_USED_RESOLUTION_S = 60
# Compared against when no row matches, so an unknown prefix costs the same comparison.
_DUMMY_DIGEST = hashlib.sha256(b"intake-no-such-key").digest()

_SET_TENANT = "SELECT set_config('app.tenant_id', %s, true)"


def _b32(raw: bytes) -> str:
    return base64.b32encode(raw).decode("ascii").rstrip("=").lower()


def _unb32(text: str) -> bytes:
    return base64.b32decode(text.upper() + "=" * (-len(text) % 8))


@dataclass(frozen=True)
class ParsedKey:
    tenant_id: UUID
    prefix: str


def generate_key(tenant_id: UUID) -> str:
    return f"{KEY_PREFIX}{_b32(tenant_id.bytes)}_{_b32(secrets.token_bytes(_SECRET_BYTES))}"


def parse_key(key: str) -> ParsedKey | None:
    """The tenant and prefix of a well-formed key, else None. Only the canonical spelling of a
    tenant is accepted, so one tenant has one form."""
    match = _KEY.fullmatch(key)
    if match is None:
        return None
    tenant_part, secret = match.groups()
    raw = _unb32(tenant_part)
    if len(raw) != 16 or _b32(raw) != tenant_part:
        return None
    return ParsedKey(tenant_id=UUID(bytes=raw), prefix=secret[:PREFIX_CHARS])


def key_hash(key: str) -> bytes:
    """SHA-256 of the whole key: the secret has 256 bits, so no slow hash or pepper (ADR 0019)."""
    return hashlib.sha256(key.encode("ascii")).digest()


class InvalidKeyError(Exception):
    """Why a key was refused, for the server log only; the caller always sees the same 401."""


class MissingScopeError(Exception):
    pass


async def verify_key(
    sessions: async_sessionmaker[AsyncSession],
    key: str,
    scope: str | Collection[str] = "documents",
) -> UUID:
    """The key's tenant, or InvalidKeyError; MissingScopeError when the key carries none of the
    accepted scopes. The lookup runs alone in its own transaction, under the key's tenant
    (ADR 0017)."""
    accepted = {scope} if isinstance(scope, str) else set(scope)
    parsed = parse_key(key)
    if parsed is None:
        raise InvalidKeyError("malformed")
    if parsed.tenant_id == PUBLIC_SAMPLES_TENANT_ID:
        raise InvalidKeyError("public-samples tenant")
    digest = key_hash(key)
    async with tenant_session(sessions, parsed.tenant_id) as session, session.begin():
        row = (
            await session.execute(
                select(
                    api_keys.c.id, api_keys.c.key_hash, api_keys.c.scopes, api_keys.c.revoked_at
                ).where(api_keys.c.prefix == parsed.prefix)
            )
        ).one_or_none()
        stored = bytes(row.key_hash) if row is not None else _DUMMY_DIGEST
        if not hmac.compare_digest(stored, digest) or row is None:
            # An unknown tenant lands here too: RLS shows it no rows.
            raise InvalidKeyError("unknown key")
        if row.revoked_at is not None:
            raise InvalidKeyError("revoked")
        if not accepted & set(row.scopes):
            raise MissingScopeError(" or ".join(sorted(accepted)))
        stale = func.now() - timedelta(seconds=LAST_USED_RESOLUTION_S)
        await session.execute(
            update(api_keys)
            .where(
                api_keys.c.id == row.id,
                or_(api_keys.c.last_used_at.is_(None), api_keys.c.last_used_at < stale),
            )
            .values(last_used_at=func.now())
        )
    return parsed.tenant_id


def _invalid_key() -> HTTPException:
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED, "invalid API key", headers={"WWW-Authenticate": "Bearer"}
    )


def _unauthenticated() -> HTTPException:
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        "authentication required",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def authenticate(request: Request) -> UUID:
    """The caller's tenant (`_authenticate`), bound as the request's `tenant_id` log field
    (follow-up 116): every later line of the request carries it."""
    tenant_id = await _authenticate(request)
    logs.bind(tenant_id=tenant_id)
    return tenant_id


async def _authenticate(request: Request) -> UUID:
    """The caller's tenant, from the first credential sent, in this order (ADR 0021):
    1. an `Authorization` header: a bearer API key, or a bearer web session token (`ises_`,
       what the Next.js server forwards). It decides, always: a bad one is a 401 and never falls
       back to the cookie or the dev tenant;
    2. the web session cookie (with the Origin check for requests that change state); a bad one
       is a 401 and never falls back to the dev tenant;
    3. with neither, the loopback dev tenant, when it is configured."""
    header = request.headers.get("authorization")
    if header is None:
        cookie = request.cookies.get(COOKIE)
        if cookie is not None:
            web = await authenticate_session(request, cookie, from_cookie=True)
            return web.tenant_id
        return dev_tenant(request)
    scheme, _, token = header.strip().partition(" ")
    if scheme.lower() != "bearer":
        log.info("api key refused: not a bearer credential")
        raise _invalid_key()
    key = token.strip()
    if key.startswith(TOKEN_PREFIX):
        web = await authenticate_session(request, key, from_cookie=False)
        return web.tenant_id
    try:
        tenant_id = await verify_key(request.app.state.sessions, key, route_scopes(request))
    except InvalidKeyError as exc:
        # The reason only; never the key, its prefix or anything derived from it.
        log.info("api key refused: %s", exc)
        raise _invalid_key() from None
    except MissingScopeError as exc:
        log.info("api key refused: scope does not reach this route")
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"key lacks scope {exc}") from None
    except DBAPIError as exc:
        if isinstance(exc, (OperationalError, InterfaceError)):
            log.warning("api key lookup: database unavailable: %s", type(exc.orig).__name__)
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "database unavailable, retry later"
            ) from None
        log.error("api key lookup: database refused the request: %s", type(exc.orig).__name__)
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "server configuration error"
        ) from None
    # The verified key's prefix (its identifier, ADR 0019), to attribute actions to the key:
    # the review queue's reviewer (follow-up 68). Never set on the dev tenant path.
    request.state.api_key_prefix = key.rsplit("_", 1)[1][:PREFIX_CHARS]
    return tenant_id


def route_scopes(request: Request) -> frozenset[str]:
    """The key scopes that may call the matched route: `documents` always, `mcp` too for
    `MCP_ROUTES`. Matched by the route's path template, never the raw path."""
    path = getattr(request.scope.get("route"), "path", None)
    if (request.method, path) in MCP_ROUTES:
        return frozenset({"documents", "mcp"})
    return frozenset({"documents"})


# Headers a reverse proxy adds to name the client it forwards (follow-up 543, review M2).
FORWARDING_HEADERS: Final = ("x-forwarded-for", "forwarded", "x-real-ip")


def tcp_peer_is_loopback(request: Request) -> bool:
    """Whether the request came from a loopback address: the ASGI `client`, which is the TCP
    peer, since `intake-api` turns uvicorn's proxy headers on only for the proxies
    `INTAKE_FORWARDED_ALLOW_IPS` lists (none by default), and a request carrying their header is
    refused the dev tenant anyway (`FORWARDING_HEADERS`). It must be an IP address: a name
    (`localhost` too) or none at all (a Unix socket) is not a TCP peer's, and is refused."""
    if request.client is None:
        return False
    try:
        return ipaddress.ip_address(request.client.host).is_loopback
    except ValueError:
        return False


def dev_tenant(request: Request) -> UUID:
    """The configured local dev tenant, served only to loopback clients and never to another
    web page's cross-origin request: a form on any site can POST to 127.0.0.1 without a CORS
    preflight, but the browser names its Origin. (A bearer key isn't ambient, so the Origin
    check guards this path only.)

    Never through a proxy: a request carrying a forwarding header (`FORWARDING_HEADERS`) is
    refused whoever its peer is. A reverse proxy on the API's loopback that isn't listed in
    `INTAKE_FORWARDED_ALLOW_IPS` would otherwise make every client it forwards look local, and
    once uvicorn has rewritten the client from a listed proxy's header the app can no longer
    tell the proxy's own address from the client's, so the header alone decides (fails
    closed). Behind any proxy, use an API key or a signed-in session.

    The peer must be the TCP peer's loopback address (`tcp_peer_is_loopback`, follow-up 131).
    The web server's own calls pass that, whoever its browser is, so it applies the same rule
    to its own listening sockets before it falls back to no credential (apps/web
    `src/lib/bind.ts`)."""
    settings: Settings = request.app.state.settings
    if settings.dev_tenant_id is None:
        raise _unauthenticated()
    if not tcp_peer_is_loopback(request):
        raise _unauthenticated()
    if any(name in request.headers for name in FORWARDING_HEADERS):
        raise _unauthenticated()
    origin = request.headers.get("origin")
    if origin is not None and origin not in settings.allowed_origins:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "origin not allowed")
    return settings.dev_tenant_id


# The operator CLI. It connects as `migrator` (the admin path, like `intake-db`) and still sets
# the tenant on every transaction: RLS is forced on the table owner too.


@dataclass(frozen=True)
class KeyInfo:
    id: UUID
    prefix: str
    name: str
    scopes: list[str]
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None


def _tenant_tx(conn: psycopg.Connection[Any], tenant_id: UUID) -> None:
    conn.execute(_SET_TENANT, (str(tenant_id),))


def create_key(
    migrator_dsn: str,
    tenant_id: UUID,
    name: str = "",
    scopes: Sequence[str] = DEFAULT_SCOPES,
) -> tuple[str, KeyInfo]:
    """A new key for the tenant. The key is returned once and stored only as its hash."""
    if tenant_id == PUBLIC_SAMPLES_TENANT_ID:
        raise ValueError("no API key is issued for the public-samples tenant")
    if not scopes or not set(scopes) <= set(SCOPES):
        raise ValueError(f"scopes must be some of {', '.join(SCOPES)}")
    key = generate_key(tenant_id)
    prefix = key.rsplit("_", 1)[1][:PREFIX_CHARS]
    with psycopg.connect(migrator_dsn) as conn, conn.transaction():
        _tenant_tx(conn, tenant_id)
        row = conn.execute(
            "INSERT INTO api_keys (tenant_id, prefix, key_hash, scopes, name)"
            " VALUES (%s, %s, %s, %s, %s)"
            " RETURNING id, prefix, name, scopes, created_at, last_used_at, revoked_at",
            (tenant_id, prefix, key_hash(key), sorted(set(scopes)), name),
        ).fetchone()
    if row is None:
        raise RuntimeError("insert returned no row")
    return key, KeyInfo(*row)


def list_keys(migrator_dsn: str, tenant_id: UUID) -> list[KeyInfo]:
    with psycopg.connect(migrator_dsn) as conn, conn.transaction():
        _tenant_tx(conn, tenant_id)
        rows = conn.execute(
            "SELECT id, prefix, name, scopes, created_at, last_used_at, revoked_at"
            " FROM api_keys ORDER BY created_at"
        ).fetchall()
    return [KeyInfo(*r) for r in rows]


def revoke_key(migrator_dsn: str, tenant_id: UUID, prefix: str) -> bool:
    """Revoke the tenant's key with this prefix. False if there is no such live key."""
    with psycopg.connect(migrator_dsn) as conn, conn.transaction():
        _tenant_tx(conn, tenant_id)
        cur = conn.execute(
            "UPDATE api_keys SET revoked_at = now() WHERE prefix = %s AND revoked_at IS NULL",
            (prefix,),
        )
        return cur.rowcount == 1


def _when(value: datetime | None) -> str:
    return value.isoformat(timespec="seconds") if value is not None else "-"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="intake-keys", description="Manage API keys")
    actions = parser.add_subparsers(dest="action", required=True)
    create = actions.add_parser("create", help="create a key; it is printed once")
    create.add_argument("--tenant", type=UUID, required=True)
    create.add_argument("--name", default="", help="a label to tell keys apart")
    create.add_argument(
        "--scope",
        choices=SCOPES,
        default=DEFAULT_SCOPES[0],
        help="documents: every route (the default); mcp: the MCP server's reads and push only",
    )
    listing = actions.add_parser("list", help="list a tenant's keys (prefixes only)")
    listing.add_argument("--tenant", type=UUID, required=True)
    revoke = actions.add_parser("revoke", help="revoke a key by its prefix")
    revoke.add_argument("--tenant", type=UUID, required=True)
    revoke.add_argument("prefix")
    args = parser.parse_args(argv)
    # A command a person runs: its output is printed; log lines (its own and its libraries')
    # go through the same redaction backstop as every entry point, as plain text (follow-up 120).
    logs.configure(logging.WARNING, "text")
    dsn = libpq_dsn(AdminSettings().migrator_database_url)

    if args.action == "create":
        try:
            key, info = create_key(dsn, args.tenant, args.name, (args.scope,))
        except (ValueError, psycopg.errors.ForeignKeyViolation) as exc:
            print(
                f"intake-keys: {exc if isinstance(exc, ValueError) else 'no such tenant'}",
                file=sys.stderr,
            )
            return 1
        print(
            f"created {','.join(info.scopes)} key {info.prefix} for tenant {args.tenant};"
            " it is shown only now:",
            file=sys.stderr,
        )
        print(key)
        return 0
    if args.action == "list":
        for k in list_keys(dsn, args.tenant):
            state = f"revoked {_when(k.revoked_at)}" if k.revoked_at else "active"
            print(
                f"{k.prefix}  {','.join(k.scopes)}  created {_when(k.created_at)}"
                f"  last used {_when(k.last_used_at)}  {state}  {k.name}"
            )
        return 0
    if revoke_key(dsn, args.tenant, args.prefix):
        print(f"revoked {args.prefix}")
        return 0
    print(f"intake-keys: no active key {args.prefix} for that tenant", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
