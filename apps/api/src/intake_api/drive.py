"""Google Drive intake (S6.2; ADR 0024, proposed): a tenant connects one Google account, picks a
folder, and every receipt file in that folder becomes a document with `source = 'drive'`,
stored and queued exactly as an upload is (`documents.store_document`).

Pieces:
- **Connect** (`GET` or `POST /integrations/google-drive/connect`): the authorization-code flow
  for a web server app with PKCE (S256). The `state` names the tenant and carries 32 random
  bytes; only its SHA-256 is stored, with the PKCE verifier, the caller who started it, a
  10-minute expiry and a browser binding: a random value set as an HttpOnly, SameSite=Lax
  cookie scoped to the callback path, of which only the hash is stored too. The browser that
  consents must be the one that started, so a link to someone else's flow is refused.
- **Callback** (`GET .../callback`): marks the state used before anything else (one use, even
  when what follows fails), checks the binding and the expiry, then exchanges the code. That is
  the one Google call made inside a request (ADR 0024: the code lasts minutes and a person is
  waiting); a failure is "connect again", never a retry loop. The refresh token goes into
  `drive_tokens`, a table only `api` can read (migration 0019); access tokens are never stored.
- **Folder** (`GET .../folders` lists the account's top-level folders by name, `PUT .../folder`
  picks one), **retry** (`POST .../retry`), **disconnect** (`DELETE`), and the status (`GET
  /integrations/google-drive`). The web screen `/integrations/drive` uses these through the
  Next.js server, except connect: the browser opens `connect_url` on the API itself, so the
  binding cookie is set on the callback's own origin. After the callback a browser (one that
  asks for HTML) is sent back to `return_url`, the web screen, when its origin is one of
  `allowed_origins` (compared with scheme, host case and default port normalised; otherwise a
  warning and the JSON answer, as ADR 0024 says), with a short outcome and reason code
  (follow-up 162); after a success the screen offers the folder list (decision A3 of
  2026-12-27: connecting is a few clicks, no IDs to paste). Any other client gets the JSON
  status or error. The folder list is the second Google call made inside a
  request (a refresh and one or two `files.list` pages): a person is waiting for it, and it is
  counted against the tenant's rate limit, as retry is. `drive.readonly` can't create a
  folder, so there is no "create a folder" action: the screen says to make one in Drive and
  list again.
- **Disconnect** stops polling at once and queues the revoke of the grant at Google
  (`revoke_status = 'pending'`, follow-up 148): the poller calls Google's revoke endpoint with
  the stored refresh token, with the same timeouts, backoff and dead letter as a poll, and then
  deletes the token. A revoke Google refuses, or one still failing after `max_failures`, deletes
  the token too and is `failed`: the status tells the person to remove the access by hand.
  Connecting again before the revoke ran supersedes it (the old token is deleted unrevoked): the
  new grant may be the same Google account's, and a revoke would end it as well. A revoke the
  poller has already sent when the reconnect lands can't be called back: Google may then end
  the new grant too, and its first poll sets `reconnect_needed` (the status says so).
  While the tenant has a Google Sheets target (ADR 0025), the revoke is skipped
  (`skipped_shared`) and the token deleted unrevoked: Sheets uses the same OAuth client, and
  Google's revoke may end the whole grant of that client for the account, Sheets' included.
  The poller is opt-in, so a revoke has a deadline (follow-up 174), fixed at the disconnect:
  `revoke_deadline_at`, the disconnect's time plus the API's `revoke_deadline_s` (migration
  0034; a later change of the setting moves only new disconnects). Past it, with no poller
  holding the revoke, the token is deleted unrevoked (`expired`, class
  `RevokeDeadline`; migration 0033, follow-up 490) the next time the tenant's status is read or
  a connection started, or by the maintenance worker's cross-tenant pass
  (`intake_expire_drive_revokes`, follow-up 174), and the status says to remove the access by
  hand; from `revoke_warn_s` on, the status warns of it.
- **Poller** (`intake-worker drive`, or `python -m intake_api.drive poll`): the API service's
  second process, with the API's database role, object-store keys and OAuth client (ADR 0024
  P4; Compose profile `drive`). Every `tick_s` it asks `intake_drive_due` for due
  connections and polls each: claim (a lease that a crashed poll loses when `next_poll_at`
  passes), refresh the access token, list the folder page by page (the page token is the
  cursor an interrupted scan resumes from), and for each file not yet imported, download it
  within the upload cap, sniff its type from its bytes and store it with the idempotency key
  `drive:<file id>:<md5>`. That key never expires (migration 0019), so a later scan, a
  re-poll after a crash or two pollers racing never create a second document.
- **Failures**: each call has a timeout and the whole poll a deadline. A poll that fails for a
  transient reason (a timeout, a 429, a 5xx) is retried with exponential backoff and full jitter
  (`queue.RetryPolicy`); after `max_failures` in a row, or at once for one that cannot succeed
  (a missing folder, a refused client), the connection is `failed`: the dead letter, shown by the
  status route and re-armed by `POST .../retry`. Only the token refresh and the folder listing
  dead-letter a connection: one file Drive won't serve (a 403 that isn't a rate limit, such as
  an abuse flag) or the store refuses is recorded in `drive_skipped_files` and the scan goes on,
  so one bad file can't stop a folder; retry forgets those records. Google refusing the refresh
  token (`invalid_grant`: revoked, or the 7-day expiry of a Testing app) sets `reconnect_needed`: no
  retries, the status route says to connect again.
- **Rotated refresh tokens** (follow-up 317): the folder list and the poller each refresh with
  the token they read. A token Google rotates is stored only if the stored one is still the
  one that refresh sent (compare-and-swap, `_store_refresh_token`), so the first to store wins.
  A refresh Google refuses as `invalid_grant` is checked against the stored token before it
  counts as a revoked grant: if another refresh stored a new token meanwhile, the refused one
  was superseded, and the refresh is made once more with the stored token (`_refresh`). A
  refusal that arrives before the other refresh stored its token still reads as a revoked
  grant; whether Google refuses a superseded token at all is unverified (308).
- **Rate**: a poll makes at most `max_calls_per_poll` Google calls and a connection is polled
  every `poll_interval_s`, so one tenant makes at most that many calls per interval (first
  values, not measured).

Threat model: docs/security/threat-model.md §3.13. Everything from Google (file names, types,
sizes, error bodies) is untrusted data: the type comes from the downloaded bytes, the name is a
cleaned display string, IDs are checked against a strict pattern before they reach a URL or a
query, and no response body, token or file name is logged.
"""

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
import os
import random
import re
import secrets
import sys
import time
import unicodedata
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Final, Literal
from urllib.parse import urlencode, urlsplit
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import case, exists, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api import logs, observability
from intake_api.blobstore import BlobStore, sha256_hex
from intake_api.documents import (
    IntakeError,
    RunTenant,
    SweptObjectError,
    Tenant,
    store_document,
)
from intake_api.queue import RetryPolicy
from intake_api.ratelimit import caller_scope, check_callback, client_address, client_key
from intake_api.schema import (
    documents,
    drive_connections,
    drive_oauth_states,
    drive_skipped_files,
    drive_tokens,
    sheets_targets,
)
from intake_api.settings import Settings, local_credentials_dir
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID, tenant_session
from intake_api.uploads import ACCEPTED_TYPES, clean_filename, sniff_content_type

log = logging.getLogger(__name__)
router = APIRouter(prefix="/integrations/google-drive", tags=["integrations"])

SOURCE: Final = "drive"
KEY_PREFIX: Final = "drive:"
SCOPE_READONLY: Final = "https://www.googleapis.com/auth/drive.readonly"
SCOPE_FILE: Final = "https://www.googleapis.com/auth/drive.file"
CLIENT_FILE: Final = "google_oauth_client.json"
CALLBACK_PATH: Final = "/integrations/google-drive/callback"
CONNECT_PATH: Final = "/integrations/google-drive/connect"
BINDING_COOKIE: Final = "intake_drive_oauth"
# Google's endpoints, fixed in code: a client file naming another host is refused, so a
# tampered file can't send the client secret or a token elsewhere.
AUTH_URI: Final = "https://accounts.google.com/o/oauth2/auth"
_AUTH_URIS: Final = frozenset({AUTH_URI, "https://accounts.google.com/o/oauth2/v2/auth"})
TOKEN_URI: Final = "https://oauth2.googleapis.com/token"  # noqa: S105 (a URL)
# Revokes the grant behind a token (OAuth 2.0 for web server apps, "Revoking a token").
REVOKE_URI: Final = "https://oauth2.googleapis.com/revoke"
DRIVE_API: Final = "https://www.googleapis.com/drive/v3"
# A Drive file ID: letters, digits, `-` and `_` (the folder goes into a files.list query, a
# file into a URL path; anything else is refused before either).
_FILE_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,128}")
_MD5: Final = re.compile(r"[0-9a-f]{32}")
_STATE: Final = re.compile(r"([0-9a-f]{32})\.([A-Za-z0-9_-]{43})")
_GOOGLE_NATIVE: Final = "application/vnd.google-apps."
MAX_PENDING_STATES: Final = 10  # live authorizations per tenant at once; a first value
_MAX_TOKEN_RESPONSE: Final = 64 * 1024
_MAX_LIST_RESPONSE: Final = 4 * 1024 * 1024
_LIST_FIELDS: Final = "nextPageToken,incompleteSearch,files(id,name,mimeType,size,md5Checksum)"
FOLDER_MIME: Final = "application/vnd.google-apps.folder"
# The folder picker (`GET .../folders`): the top level of My Drive, folders only, by name.
_FOLDER_QUERY: Final = f"'root' in parents and mimeType = '{FOLDER_MIME}' and trashed = false"
_FOLDER_FIELDS: Final = "nextPageToken,files(id,name)"
FOLDER_PAGES: Final = 2  # pages of up to `page_size` folders per list; a first value
FOLDER_NAME_MAX: Final = 200  # migration 0026's CHECK
# The one deadline for all of a folder list's Google calls (up to two refreshes, follow-up 317,
# and up to `FOLDER_PAGES` pages) and its token store, whatever each call's own `timeout_s`. It
# stays below the web app's wait for the answer (apps/web drive-api.ts `LIST_TIMEOUT_MS`, 30 s)
# so the person hears why: `tests/test_drive_token_race.py` reads that value and fails if the
# two cross (follow-up 318). The poller's deadline is its own (`poll_deadline_s`).
FOLDER_LIST_DEADLINE_S: Final = 25.0

SkipReason = Literal[
    "unsupported_type",
    "too_large",
    "empty",
    "key_clash",
    "download_refused",
    "store_refused",
    "checksum_mismatch",
]
# Refusals a person can fix (a file's sharing or abuse flag in Drive, the object store's
# configuration): `POST .../retry` forgets them, so the next poll tries those files again.
RETRYABLE_SKIPS: Final[tuple[SkipReason, ...]] = ("download_refused", "store_refused")
# The error class of a revoke that passed its deadline with no poller (follow-up 174): the token
# was deleted without a revoke at Google (`revoke_status = 'expired'` since migration 0033,
# follow-up 490; `failed` before it).
REVOKE_DEADLINE_CLASS: Final = "RevokeDeadline"


# -- configuration --------------------------------------------------------------------------


class DriveSettings(BaseSettings):
    """Drive intake settings (INTAKE_DRIVE_*), loaded by the API and its poller only. Every
    number is a first value, not measured."""

    model_config = SettingsConfigDict(env_prefix="INTAKE_DRIVE_", extra="ignore")

    # ADR 0024: drive.readonly is the only scope under which files a person drops into the
    # folder from Drive itself are visible to the app; drive.file sees only files the app made
    # or a person picked for it.
    scope: Literal[
        "https://www.googleapis.com/auth/drive.readonly",
        "https://www.googleapis.com/auth/drive.file",
    ] = SCOPE_READONLY
    redirect_uri: str = f"http://127.0.0.1:8000{CALLBACK_PATH}"
    # The client JSON; default `<the API's credentials folder>/google_oauth_client.json`.
    client_file: Path | None = None
    state_ttl_s: int = Field(default=600, ge=60, le=1800)
    timeout_s: float = Field(default=20.0, gt=0, le=60)
    poll_interval_s: int = Field(default=300, ge=60, le=86_400)
    tick_s: float = Field(default=30.0, gt=0, le=600)
    # A claimed connection is due again after this long, so a crashed poll is retried; a
    # poll's own deadline stays below it.
    lease_s: int = Field(default=900, ge=120, le=3600)
    max_calls_per_poll: int = Field(default=40, ge=3, le=1000)
    page_size: int = Field(default=1000, ge=1, le=1000)
    max_failures: int = Field(default=8, ge=1, le=100)
    backoff_base_s: float = Field(default=30.0, gt=0, le=3600)
    backoff_cap_s: float = Field(default=3600.0, gt=0, le=86_400)
    due_batch: int = Field(default=50, ge=1, le=1000)
    # Files the store or database refuses one after another in one poll before the poll fails
    # the connection (`StoreRefused`, a dead letter) instead of skipping each (follow-up 159):
    # a misconfigured store refuses every file, which says more about the store than about the
    # files. 0, the default, never fails the connection: ADR 0024 as accepted ("one bad file
    # no longer stops a folder"); a value above 0 is the ADR 0024 proposal of 2026-12-30,
    # waiting for the maintainer. The files refused before the last are recorded as
    # `store_refused`; a retry forgets them.
    max_store_refusals_in_a_row: int = Field(default=0, ge=0, le=1000)
    # Callback requests per client address per window, in this API process (follow-up 154);
    # 0 is off. First values, not measured: a person needs one callback per connect.
    callback_limit: int = Field(default=20, ge=0, le=10_000)
    callback_window_s: int = Field(default=60, ge=1, le=3600)
    # The ADR 0024 amendment of 2026-12-28 (proposed, follow-up 163): also count callbacks in
    # Postgres across API processes and group an IPv6 client by its /64. Off by default until
    # the maintainer accepts it: the accepted ADR counts per process, by the TCP peer, before
    # any database work.
    callback_shared: bool = False
    # A disconnect's revoke waits for the opt-in poller (follow-up 174). The disconnect stores
    # its deadline, this long after it (`drive_connections.revoke_deadline_at`, migration 0034),
    # so a later change of this setting moves only new disconnects. Past it, with no poller
    # working on the revoke, the token is deleted without a revoke at Google
    # (`revoke_status = 'expired'`, `RevokeDeadline`) the next time the tenant's Drive routes
    # are used, or by the maintenance worker's pass over every tenant
    # (`maintenance.expire_drive_revokes`, which reads the stored deadline, not this setting);
    # the status then says to remove the access by hand. First values, not measured: a day for
    # the deadline, and a warning on the status `revoke_warn_s` after the disconnect.
    revoke_deadline_s: int = Field(default=86_400, ge=600, le=30 * 86_400)
    revoke_warn_s: int = Field(default=900, ge=60, le=86_400)
    # Where a browser goes after the callback, with `?drive=<outcome>&reason=<reason>`: the web
    # screen, which then lists the folders to pick from. Its origin must be one of the API's
    # `allowed_origins`, or the callback answers JSON with a warning (ADR 0024). Empty: the
    # callback answers with JSON, as for an API client. Default: the local web app (apps/web
    # binds to 127.0.0.1:3000). Drive's own setting, so no other service checks it.
    return_url: str | None = "http://127.0.0.1:3000/integrations/drive"

    @field_validator("return_url", mode="before")
    @classmethod
    def _return_url(cls, value: object) -> object:
        if value in ("", None):
            return None
        if not isinstance(value, str):
            raise ValueError("return_url must be a URL")
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("return_url must be an absolute http(s) URL")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError("return_url may carry no credentials, query or fragment")
        return value

    @property
    def poll_deadline_s(self) -> float:
        return self.lease_s - 60.0

    def connect_url(self) -> str:
        """Where a browser starts connecting: the callback's own origin, because the binding
        cookie the connect route sets is sent back only to the host that set it."""
        parts = urlsplit(self.redirect_uri)
        return f"{parts.scheme}://{parts.netloc}{CONNECT_PATH}"


@dataclass
class CallbackLimiter:
    """Counts of callback requests per client, in two layers (follow-ups 154, 163). The callback
    is unauthenticated.

    - `check`: a fixed-window count held in this process, taken before any database work.
      At most `max_clients` clients are tracked; when that many are live, a new one is refused
      until a window ends (bounded memory, failing closed). It also bounds a client while the
      shared count fails open, and a forged state the shared count can't name a tenant for.
    - `check_shared`: the same limit, counted in Postgres (`ratelimit.check_callback`) under
      the tenant the state names, so it holds across API processes.

    The client is the address the deployment trusts (`ratelimit.client_address`: uvicorn's
    client, rewritten from `X-Forwarded-For` only for a peer `INTAKE_FORWARDED_ALLOW_IPS` lists,
    none by default), an IPv6 address counted by its /64 (`ratelimit.client_key`). Behind a
    proxy that isn't listed there, every client shares the proxy's count; a listed proxy must be
    the only way in, or a client can name any address (follow-up 110)."""

    limit: int
    window_s: float
    max_clients: int = 1024
    clock: Callable[[], float] = time.monotonic
    # The shared counter's integration name (`cb:<integration>:...`, migration 0030).
    integration: str = "callback"
    # Off: ADR 0024 as accepted (this process only, by the exact address). On: the proposed
    # amendment (the shared count and the IPv6 /64 grouping; follow-up 163).
    shared: bool = False
    _seen: dict[str, tuple[float, int]] = field(default_factory=dict)

    def check(self, client: str) -> int | None:
        """This process's count: None if this request is allowed, else the seconds until the
        client's window ends."""
        if self.limit <= 0:
            return None
        if self.shared:
            client = client_key(client)
        now = self.clock()
        start, hits = self._seen.get(client, (now, 0))
        if now - start >= self.window_s:
            start, hits = now, 0
        if client not in self._seen and len(self._seen) >= self.max_clients:
            self._seen = {k: v for k, v in self._seen.items() if now - v[0] < self.window_s}
            if len(self._seen) >= self.max_clients:
                oldest = min(v[0] for v in self._seen.values())
                return max(1, math.ceil(oldest + self.window_s - now))
        hits += 1
        self._seen[client] = (start, hits)
        if hits > self.limit:
            return max(1, math.ceil(start + self.window_s - now))
        return None

    async def check_shared(
        self, sessions: async_sessionmaker[AsyncSession], tenant_id: UUID, client: str
    ) -> int | None:
        """The count across API processes, under the tenant the state names: None if allowed,
        else the seconds until the window ends. Fails open (`ratelimit.check_callback`). Does
        nothing (None, no database work) unless `shared` is on."""
        if not self.shared or self.limit <= 0:
            return None
        decision = await check_callback(
            sessions,
            tenant_id,
            self.integration,
            client,
            window_s=max(1, math.ceil(self.window_s)),
            limit=self.limit,
        )
        return None if decision.allowed else decision.retry_after_s


class OAuthClient(BaseModel):
    """The `web` object of the client JSON Google gives for a "Web application" client."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    client_id: str = Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9._-]+$")
    client_secret: SecretStr = Field(min_length=1, max_length=512)
    auth_uri: str
    token_uri: str
    redirect_uris: list[str] = Field(min_length=1, max_length=50)


class DriveConfigError(Exception):
    """The client file is unusable. The message names the problem, never a value from it."""


class NoCredentialsFolder(DriveConfigError):
    """No folder to look for the client file in (an installed copy with neither
    `INTAKE_CREDENTIALS_DIR` nor `INTAKE_DRIVE_CLIENT_FILE`). For the routes this is the
    ordinary "not configured" state; the poller and the exporter still exit 2 on it."""


def client_file_path(settings: DriveSettings, service: str = "api") -> Path:
    """`INTAKE_DRIVE_CLIENT_FILE`, else the client file in `INTAKE_CREDENTIALS_DIR`, else in
    the service's folder under the repo's `infra/local` (follow-up 19: only when this package
    runs from a checkout, never from a folder under an installed copy). With none of them the
    client is a `DriveConfigError`: there is nowhere to look."""
    if settings.client_file is not None:
        return settings.client_file
    named = os.environ.get("INTAKE_CREDENTIALS_DIR")
    directory = Path(named) if named else local_credentials_dir(service)
    if directory is None:
        raise NoCredentialsFolder(
            f"no credentials folder for {CLIENT_FILE}: set INTAKE_CREDENTIALS_DIR or"
            " INTAKE_DRIVE_CLIENT_FILE"
        )
    return directory / CLIENT_FILE


def parse_oauth_client(raw: bytes, redirect_uri: str) -> OAuthClient:
    """The standard Google client JSON (`{"web": {...}}`), checked: a Web-application client,
    Google's own endpoints, and the configured redirect URI registered on it."""
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise DriveConfigError(f"{CLIENT_FILE} is not JSON") from None
    if not isinstance(data, dict) or not isinstance(data.get("web"), dict):
        raise DriveConfigError(f"{CLIENT_FILE} has no `web` client: create a Web application")
    try:
        client = OAuthClient.model_validate(data["web"])
    except ValidationError as exc:
        fields = sorted({".".join(str(p) for p in e["loc"]) for e in exc.errors()})
        raise DriveConfigError(f"{CLIENT_FILE}: invalid {', '.join(fields)}") from None
    if client.auth_uri not in _AUTH_URIS or client.token_uri != TOKEN_URI:
        raise DriveConfigError(f"{CLIENT_FILE} names endpoints that are not Google's")
    if redirect_uri not in client.redirect_uris:
        raise DriveConfigError(
            f"{CLIENT_FILE}: the redirect URI {redirect_uri} is not registered on the client"
        )
    return client


def load_drive_settings() -> DriveSettings:
    return DriveSettings()


def load_oauth_client(settings: DriveSettings, service: str = "api") -> OAuthClient | None:
    """The client from the service's credentials folder, or None when there is no file."""
    path = client_file_path(settings, service)
    if not path.is_file():
        return None
    return parse_oauth_client(path.read_bytes(), settings.redirect_uri)


@dataclass
class DriveRuntime:
    """What the routes and the poller need: settings, the client (None: not configured) and,
    in tests, a scripted transport in place of the network."""

    settings: DriveSettings
    oauth: OAuthClient | None
    transport: httpx.AsyncBaseTransport | None = None
    callbacks: CallbackLimiter = field(init=False)

    def __post_init__(self) -> None:
        self.callbacks = CallbackLimiter(
            self.settings.callback_limit,
            self.settings.callback_window_s,
            integration="drive",
            shared=self.settings.callback_shared,
        )

    def http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self.transport,
            timeout=httpx.Timeout(self.settings.timeout_s),
            follow_redirects=False,
            headers={"User-Agent": "intake-drive-intake"},
        )


_DEFAULT_PORTS: Final = {"http": 80, "https": 443}


def web_origin(url: str) -> str | None:
    """`url`'s origin as a browser compares it: scheme and host lower case, the scheme's default
    port left out; None when it has no http(s) scheme and host."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme, host = parts.scheme.lower(), parts.hostname
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    host = f"[{host}]" if ":" in host else host
    return (
        f"{scheme}://{host}"
        if port in (None, _DEFAULT_PORTS[scheme])
        else (f"{scheme}://{host}:{port}")
    )


def return_url_allowed(url: str, allowed_origins: list[str]) -> bool:
    """Whether the return URL's origin is one of `allowed_origins` (`web_origin` on both)."""
    origin = web_origin(url)
    return origin is not None and origin in {web_origin(o) for o in allowed_origins}


def runtime(request: Request) -> DriveRuntime:
    """Loaded on first use and kept on the app; a test sets `app.state.drive` itself. A return
    URL off the allowed origins is logged here once, as well as on each callback that it turns
    into a JSON answer."""
    found = getattr(request.app.state, "drive", None)
    if isinstance(found, DriveRuntime):
        return found
    settings = load_drive_settings()
    app_settings: Settings = request.app.state.settings
    if settings.return_url is not None and not return_url_allowed(
        settings.return_url, app_settings.allowed_origins
    ):
        log.warning(
            "google drive: INTAKE_DRIVE_RETURN_URL is not on INTAKE_ALLOWED_ORIGINS; callbacks"
            " answer JSON (docs/runbooks/google-drive.md)"
        )
    try:
        oauth = load_oauth_client(settings)
    except NoCredentialsFolder as exc:
        # Not configured, a normal state for a deployment without Drive: no ERROR line.
        log.info("google drive: not configured (%s)", exc)
        oauth = None
    except DriveConfigError as exc:
        log.error("google drive: %s", exc)
        oauth = None
    found = DriveRuntime(settings, oauth)
    request.app.state.drive = found
    return found


Runtime = Annotated[DriveRuntime, Depends(runtime)]


# -- Google calls ---------------------------------------------------------------------------


class DriveError(Exception):
    """A Google call failed. `error_class` is a short letters-only name, stored on the
    connection; never a message or body from Google."""

    def __init__(self, error_class: str, *, transient: bool) -> None:
        super().__init__(error_class)
        self.error_class = error_class
        self.transient = transient


class ReconnectNeeded(DriveError):
    """Google refused the refresh token or the code (`invalid_grant`): a person must connect
    again. Never retried."""

    def __init__(self) -> None:
        super().__init__("InvalidGrant", transient=False)


class BudgetSpent(Exception):
    """This poll has made its `max_calls_per_poll` calls."""


class FileTooLarge(Exception):
    pass


class FileGone(Exception):
    pass


class DriveDeadLetter(Exception):
    """Reported to Sentry when a connection's polling stops (`failed`). Only the error class,
    which is letters only; the scrubber drops the message anyway."""

    def __init__(self, error_class: str) -> None:
        super().__init__(error_class)
        self.error_class = error_class


@dataclass
class CallBudget:
    left: int

    def take(self) -> None:
        if self.left <= 0:
            raise BudgetSpent
        self.left -= 1


class TokenGrant(BaseModel):
    model_config = ConfigDict(extra="ignore")

    access_token: SecretStr = Field(min_length=1, max_length=4096)
    refresh_token: SecretStr | None = Field(default=None, min_length=1, max_length=2048)
    scope: str = Field(default="", max_length=4096)

    def scopes(self) -> set[str]:
        return set(self.scope.split())


class DriveFile(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str = Field(max_length=256)
    name: str = Field(default="", max_length=4096)
    mime_type: str = Field(default="", alias="mimeType", max_length=256)
    size: int | None = Field(default=None, ge=0)
    md5: str | None = Field(default=None, alias="md5Checksum", max_length=64)


class FilePage(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    files: list[DriveFile] = Field(default_factory=list, max_length=1000)
    next_page_token: str | None = Field(default=None, alias="nextPageToken", max_length=4096)
    incomplete_search: bool = Field(default=False, alias="incompleteSearch")


class DriveFolder(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(max_length=256)
    name: str = Field(default="", max_length=4096)


class FolderPage(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    files: list[DriveFolder] = Field(default_factory=list, max_length=1000)
    next_page_token: str | None = Field(default=None, alias="nextPageToken", max_length=4096)


def folder_display_name(raw: str) -> str | None:
    """A folder's name as shown and stored (migration 0026's CHECK): control and format
    characters (newlines, bidi overrides) dropped, NFC, trimmed, at most `FOLDER_NAME_MAX`
    characters; None when nothing is left. Untrusted: a display string only."""
    name = "".join(ch for ch in raw if unicodedata.category(ch)[0] != "C")
    name = unicodedata.normalize("NFC", name).strip()[:FOLDER_NAME_MAX].strip()
    return name or None


async def _read_capped(response: httpx.Response, cap: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > cap:
            raise DriveError("GoogleResponseTooLarge", transient=True)
        chunks.append(chunk)
    return b"".join(chunks)


def _json(body: bytes) -> Any:
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None


def _token_error(status_code: int, body: Any) -> DriveError:
    error = body.get("error") if isinstance(body, dict) else None
    if status_code in (400, 401) and error == "invalid_grant":
        return ReconnectNeeded()
    if status_code == 429 or status_code >= 500:
        return DriveError("GoogleUnavailable", transient=True)
    if error in ("invalid_client", "unauthorized_client"):
        return DriveError("InvalidClient", transient=False)
    return DriveError("TokenRefused", transient=False)


_RATE_REASONS: Final = frozenset({"rateLimitExceeded", "userRateLimitExceeded"})


def _drive_error(status_code: int, body: Any, *, missing: str) -> DriveError:
    if status_code == 401:
        return DriveError("DriveUnauthorized", transient=True)
    if status_code == 403:
        reasons: set[str] = set()
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict):
            for item in error.get("errors") or []:
                if isinstance(item, dict) and isinstance(item.get("reason"), str):
                    reasons.add(item["reason"])
        if reasons & _RATE_REASONS:
            return DriveError("DriveRateLimited", transient=True)
        return DriveError("DriveForbidden", transient=False)
    if status_code == 404:
        return DriveError(missing, transient=False)
    if status_code == 429:
        return DriveError("DriveRateLimited", transient=True)
    if status_code >= 500:
        return DriveError("DriveUnavailable", transient=True)
    return DriveError("DriveRequestRefused", transient=False)


class GoogleClient:
    """The four Google calls Drive intake makes. Every call is bounded by the client's timeout;
    a poll's calls are also counted against its budget."""

    def __init__(self, oauth: OAuthClient, settings: DriveSettings, http: httpx.AsyncClient):
        self.oauth = oauth
        self.settings = settings
        self.http = http

    async def _token(self, data: dict[str, str]) -> TokenGrant:
        form = {
            "client_id": self.oauth.client_id,
            "client_secret": self.oauth.client_secret.get_secret_value(),
            **data,
        }
        async with self.http.stream("POST", TOKEN_URI, data=form) as response:
            body = await _read_capped(response, _MAX_TOKEN_RESPONSE)
        if response.status_code != 200:
            raise _token_error(response.status_code, _json(body))
        try:
            return TokenGrant.model_validate_json(body)
        except ValidationError:
            raise DriveError("TokenResponseInvalid", transient=True) from None

    async def exchange_code(self, code: str, verifier: str) -> TokenGrant:
        return await self._token(
            {
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": self.settings.redirect_uri,
            }
        )

    async def refresh(self, refresh_token: str, budget: CallBudget) -> TokenGrant:
        budget.take()
        return await self._token({"grant_type": "refresh_token", "refresh_token": refresh_token})

    async def revoke(self, token: str) -> bool:
        """Revoke the grant behind this refresh token at Google: True when Google revoked it,
        False when Google says it is already invalid (`invalid_token`: expired, or revoked by
        the person), which leaves nothing to revoke either. The token goes in the form body,
        never the URL. Anything else is a DriveError, transient for a 429 or a 5xx."""
        async with self.http.stream("POST", REVOKE_URI, data={"token": token}) as response:
            body = await _read_capped(response, _MAX_TOKEN_RESPONSE)
        if response.status_code == 200:
            return True
        parsed = _json(body)
        error = parsed.get("error") if isinstance(parsed, dict) else None
        if response.status_code == 400 and error == "invalid_token":
            return False
        if response.status_code == 429 or response.status_code >= 500:
            raise DriveError("GoogleUnavailable", transient=True)
        raise DriveError("RevokeRefused", transient=False)

    async def list_folder(
        self, access_token: str, folder_id: str, page_token: str | None, budget: CallBudget
    ) -> FilePage:
        if not _FILE_ID.fullmatch(folder_id):
            raise DriveError("FolderIdInvalid", transient=False)
        budget.take()
        params = {
            "q": f"'{folder_id}' in parents and trashed = false",
            "fields": _LIST_FIELDS,
            "pageSize": str(self.settings.page_size),
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if page_token is not None:
            params["pageToken"] = page_token
        headers = {"Authorization": f"Bearer {access_token}"}
        url = f"{DRIVE_API}/files"
        async with self.http.stream("GET", url, params=params, headers=headers) as response:
            body = await _read_capped(response, _MAX_LIST_RESPONSE)
        if response.status_code != 200:
            raise _drive_error(response.status_code, _json(body), missing="FolderNotFound")
        try:
            return FilePage.model_validate_json(body)
        except ValidationError:
            raise DriveError("DriveResponseInvalid", transient=True) from None

    async def list_top_folders(
        self, access_token: str, page_token: str | None, budget: CallBudget
    ) -> FolderPage:
        """One page of the top-level folders of the account's My Drive, by name."""
        budget.take()
        params = {
            "q": _FOLDER_QUERY,
            "fields": _FOLDER_FIELDS,
            "orderBy": "name",
            "pageSize": str(self.settings.page_size),
            "spaces": "drive",
        }
        if page_token is not None:
            params["pageToken"] = page_token
        headers = {"Authorization": f"Bearer {access_token}"}
        url = f"{DRIVE_API}/files"
        async with self.http.stream("GET", url, params=params, headers=headers) as response:
            body = await _read_capped(response, _MAX_LIST_RESPONSE)
        if response.status_code != 200:
            raise _drive_error(response.status_code, _json(body), missing="FolderNotFound")
        try:
            return FolderPage.model_validate_json(body)
        except ValidationError:
            raise DriveError("DriveResponseInvalid", transient=True) from None

    async def download(
        self, access_token: str, file_id: str, max_bytes: int, budget: CallBudget
    ) -> bytes:
        """The file's bytes, read only up to the cap (FileTooLarge past it)."""
        if not _FILE_ID.fullmatch(file_id):
            raise FileGone
        budget.take()
        url = f"{DRIVE_API}/files/{file_id}"
        params = {"alt": "media", "supportsAllDrives": "true"}
        headers = {"Authorization": f"Bearer {access_token}"}
        async with asyncio.timeout(self.settings.timeout_s * 3):
            async with self.http.stream("GET", url, params=params, headers=headers) as response:
                if response.status_code != 200:
                    body = await _read_capped(response, _MAX_TOKEN_RESPONSE)
                    if response.status_code == 404:
                        raise FileGone
                    raise _drive_error(response.status_code, _json(body), missing="FileGone")
                declared = response.headers.get("content-length")
                if declared is not None and declared.isdigit() and int(declared) > max_bytes:
                    raise FileTooLarge
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise FileTooLarge
                    chunks.append(chunk)
        return b"".join(chunks)


# -- OAuth state ------------------------------------------------------------------------------


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def code_challenge(verifier: str) -> str:
    """RFC 7636 S256: BASE64URL(SHA256(ASCII(verifier))), no padding."""
    return _b64url(hashlib.sha256(verifier.encode("ascii")).digest())


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def parse_state(state: str) -> UUID | None:
    """The tenant a state names, or None for anything that isn't a state this API made."""
    match = _STATE.fullmatch(state)
    if match is None:
        return None
    tenant = UUID(hex=match.group(1))
    return None if tenant == PUBLIC_SAMPLES_TENANT_ID else tenant


def file_key(file_id: str, md5: str) -> str:
    """The idempotency key of one version of one Drive file (migration 0019's FILE_KEY)."""
    return f"{KEY_PREFIX}{file_id}:{md5}"


# -- the API --------------------------------------------------------------------------------


class ConnectionOut(BaseModel):
    id: UUID
    status: Literal["active", "reconnect_needed", "failed", "disconnected"]
    scope: str
    folder_id: str | None
    next_poll_at: datetime
    last_polled_at: datetime | None
    last_success_at: datetime | None
    consecutive_failures: int
    last_error_class: str | None
    documents_created: int
    created_at: datetime
    disconnected_at: datetime | None
    # A disconnected connection's revoke at Google (follow-up 148); null while connected.
    # `expired`: past its deadline with no poller, deleted unrevoked (migration 0033).
    revoke_status: (
        Literal["pending", "revoked", "failed", "superseded", "skipped_shared", "expired"] | None
    )
    # When a queued revoke ends unrevoked if no poller has run it: fixed at the disconnect
    # (migration 0034); null for a connection never disconnected, or disconnected before 0034
    # with its revoke already ended.
    revoke_deadline_at: datetime | None = None
    # The chosen folder's name as the picker showed it (migration 0026); null when the folder
    # was given by ID only, or before 0026. Display only: `folder_id` decides.
    folder_name: str | None = None


class DriveStatus(BaseModel):
    configured: bool  # the API has a usable OAuth client file
    scope: str  # the scope a new connection asks for
    # Where a browser starts connecting (`GET`, on the callback's origin); null when not
    # configured. Opened by the browser itself, never fetched by a server: the binding cookie
    # must land in the browser that will consent.
    connect_url: str | None = None
    connection: ConnectionOut | None
    # Files a poll could not download or store (RETRYABLE_SKIPS); retry tries them again. Null
    # when it could not be read.
    files_refused: int | None = None
    # What the person should do next, in words; null when nothing is needed.
    action: str | None
    # A queued revoke's deadline (follow-up 174): if no poller has revoked the grant at Google
    # by then, the token is deleted here unrevoked. Null unless a revoke is pending.
    revoke_deadline_at: datetime | None = None


class ConnectOut(BaseModel):
    authorization_url: str
    expires_at: datetime


class FolderIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    folder_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    # The name the folder list showed, for the status to show back (cleaned and cut to
    # `FOLDER_NAME_MAX` characters); optional, never checked against Drive.
    folder_name: str | None = Field(default=None, max_length=1000)


class FolderOut(BaseModel):
    id: str
    name: str


class FolderList(BaseModel):
    # The account's top-level My Drive folders by name; folders without a usable name or ID
    # are left out.
    folders: list[FolderOut]
    # More folders exist than `FOLDER_PAGES` pages hold: the list is cut, never padded.
    truncated: bool
    # `drive.readonly` can't create a folder (ADR 0024 amendment of 2026-12-27): always false
    # with that scope, so the screen never offers it.
    can_create_folder: bool = False


_CONNECTION_COLUMNS = [drive_connections.c[name] for name in ConnectionOut.model_fields]


def _revoke_deadline(connection: ConnectionOut | None) -> datetime | None:
    """A pending revoke's deadline, as the disconnect stored it (a CHECK makes a pending revoke
    carry one, migration 0034)."""
    if connection is None or connection.revoke_status != "pending":
        return None
    return connection.revoke_deadline_at


def _action(
    configured: bool,
    connection: ConnectionOut | None,
    refused: int | None = None,
    settings: DriveSettings | None = None,
    now: datetime | None = None,
) -> str | None:
    if not configured:
        return "configure the OAuth client (docs/runbooks/google-drive.md)"
    if connection is not None and connection.revoke_status == "expired":
        return (
            "Google access was not revoked: no Drive poller finished the revoke before its"
            " deadline, so the token was deleted here without it. Remove this app at"
            " https://myaccount.google.com/connections, or connect a Google account again"
        )
    if connection is not None and connection.revoke_status == "failed":
        return (
            f"Google access was not revoked ({connection.last_error_class}): remove this app at"
            " https://myaccount.google.com/connections, or connect a Google account again"
        )
    if connection is not None and connection.revoke_status == "skipped_shared":
        return (
            "Google access was not revoked: Google Sheets export uses the same app access. The"
            " Drive token was deleted; to remove the access, disconnect Sheets too, then remove"
            " this app at https://myaccount.google.com/connections"
        )
    deadline = _revoke_deadline(connection)
    if deadline is not None and settings is not None and connection is not None:
        warn_at = deadline
        if connection.disconnected_at is not None:
            warned = connection.disconnected_at + timedelta(seconds=settings.revoke_warn_s)
            warn_at = min(warned, deadline)
        if (now or datetime.now(UTC)) >= warn_at:
            return (
                "the revoke at Google is still pending (the Drive poller runs it, Compose profile"
                " `drive`): if it has not happened by"
                f" {deadline.astimezone(UTC).strftime('%Y-%m-%d %H:%M')} UTC, the token is"
                " deleted here without it and the access must be removed by hand"
            )
    if connection is None or connection.status == "disconnected":
        return "connect a Google account"
    if connection.status == "reconnect_needed":
        return "Google refused the stored access: connect again"
    if connection.status == "failed":
        return f"polling stopped ({connection.last_error_class}): fix it, then retry"
    if connection.folder_id is None:
        return "choose a folder"
    if refused:
        return f"{refused} file(s) could not be downloaded or stored: fix them, then retry"
    return None


async def _refused_count(session: AsyncSession) -> int:
    """The tenant's files refused for a reason a person can fix (RETRYABLE_SKIPS)."""
    query = (
        select(func.count())
        .select_from(drive_skipped_files)
        .where(drive_skipped_files.c.reason.in_(RETRYABLE_SKIPS))
    )
    return int((await session.execute(query)).scalar_one())


def _status_out(
    drive: DriveRuntime, connection: ConnectionOut | None, refused: int | None
) -> DriveStatus:
    configured = drive.oauth is not None
    return DriveStatus(
        configured=configured,
        scope=drive.settings.scope,
        connect_url=drive.settings.connect_url() if configured else None,
        connection=connection,
        files_refused=refused,
        action=_action(configured, connection, refused, drive.settings),
        revoke_deadline_at=_revoke_deadline(connection),
    )


async def _live_connection(session: AsyncSession, *, lock: bool = False) -> ConnectionOut | None:
    query = select(*_CONNECTION_COLUMNS).where(drive_connections.c.status != "disconnected")
    if lock:
        query = query.with_for_update()
    row = (await session.execute(query)).one_or_none()
    return None if row is None else ConnectionOut.model_validate(row._asdict())


def _db_unavailable(exc: DBAPIError, action: str) -> HTTPException:
    log.warning("google drive %s: database error: %s", action, type(exc.orig).__name__)
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "database unavailable, retry later")


@router.get("")
async def drive_status(request: Request, tenant_id: Tenant, drive: Runtime) -> DriveStatus:
    """The tenant's connection, its poll state, and what to do next. A queued revoke past its
    deadline is ended first (`_expire_revokes`, its own transaction), so the status never shows
    it as pending: this GET may write (the connection's revoke state) and delete (its token)."""
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            async with session.begin():
                expired = await _expire_revokes(session)
            _report_expired(expired)
            connection = await _live_connection(session)
            if connection is None:
                row = (
                    await session.execute(
                        select(*_CONNECTION_COLUMNS)
                        .order_by(drive_connections.c.created_at.desc())
                        .limit(1)
                    )
                ).one_or_none()
                if row is not None:
                    connection = ConnectionOut.model_validate(row._asdict())
            refused = await _refused_count(session)
    except DBAPIError as exc:
        raise _db_unavailable(exc, "status") from exc
    return _status_out(drive, connection, refused)


async def _start(
    request: Request, response: Response, tenant_id: UUID, drive: DriveRuntime
) -> ConnectOut:
    if drive.oauth is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Google Drive is not configured (docs/runbooks/google-drive.md)",
        )
    settings: Settings = request.app.state.settings
    state = f"{tenant_id.hex}.{secrets.token_urlsafe(32)}"
    binding = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)  # 86 unreserved characters (RFC 7636: 43 to 128)
    ttl = drive.settings.state_ttl_s
    try:
        # Its own transaction, reported once committed: a refusal below rolls back only the new
        # state, never an expiry already logged and reported.
        async with (
            tenant_session(request.app.state.sessions, tenant_id) as session,
            session.begin(),
        ):
            expired = await _expire_revokes(session)
        _report_expired(expired)
        async with (
            tenant_session(request.app.state.sessions, tenant_id) as session,
            session.begin(),
        ):
            await session.execute(
                drive_oauth_states.delete().where(
                    (drive_oauth_states.c.expires_at < func.now())
                    | drive_oauth_states.c.used_at.is_not(None)
                )
            )
            pending = (
                await session.execute(select(func.count()).select_from(drive_oauth_states))
            ).scalar_one()
            if pending >= MAX_PENDING_STATES:
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    "too many connections started at once; finish one or wait",
                    headers={"Retry-After": str(ttl)},
                )
            expires_at = (
                await session.execute(
                    insert(drive_oauth_states)
                    .values(
                        tenant_id=tenant_id,
                        state_hash=_digest(state),
                        binding_hash=_digest(binding),
                        code_verifier=verifier,
                        caller=caller_scope(request),
                        expires_at=func.now() + timedelta(seconds=ttl),
                    )
                    .returning(drive_oauth_states.c.expires_at)
                )
            ).scalar_one()
    except DBAPIError as exc:
        raise _db_unavailable(exc, "connect") from exc
    query = urlencode(
        {
            "client_id": drive.oauth.client_id,
            "redirect_uri": drive.settings.redirect_uri,
            "response_type": "code",
            "scope": drive.settings.scope,
            "access_type": "offline",  # a refresh token, for the poller
            "prompt": "consent",  # a refresh token on every connect, not only the first
            "state": state,
            "code_challenge": code_challenge(verifier),
            "code_challenge_method": "S256",
        }
    )
    response.set_cookie(
        BINDING_COOKIE,
        binding,
        max_age=ttl,
        path=CALLBACK_PATH,
        httponly=True,
        samesite="lax",  # sent on Google's top-level redirect back; Strict would not be
        secure=settings.session_cookie_secure,
    )
    log.info("google drive: authorization started")
    return ConnectOut(authorization_url=f"{drive.oauth.auth_uri}?{query}", expires_at=expires_at)


@router.post("/connect")
async def connect(
    request: Request, response: Response, tenant_id: RunTenant, drive: Runtime
) -> ConnectOut:
    """Start connecting a Google account: the URL to open, in this same browser (the binding
    cookie set here must come back with Google's redirect)."""
    return await _start(request, response, tenant_id, drive)


@router.get("/connect", status_code=status.HTTP_303_SEE_OTHER, response_class=RedirectResponse)
async def connect_redirect(request: Request, tenant_id: RunTenant, drive: Runtime) -> Response:
    """The same, for a browser: a 303 to Google's consent page."""
    redirect = RedirectResponse("about:blank", status_code=status.HTTP_303_SEE_OTHER)
    out = await _start(request, redirect, tenant_id, drive)
    redirect.headers["location"] = out.authorization_url
    return redirect


# Why a callback did not connect, as a browser is told it (`?drive=<outcome>&reason=<reason>`,
# follow-up 162): fixed words only, never the state, the code, a token or Google's own text.
CallbackReason = Literal[
    "state",  # unknown, malformed or already used: connect again
    "browser",  # no binding cookie, or another browser's: start and finish in one browser
    "expired",  # the attempt outlived `state_ttl_s`
    "access_denied",  # the person did not allow access at Google
    "google",  # Google returned another error (its code is not passed on)
    "no_code",
    "code_refused",  # Google refused the authorization code
    "scope",  # consent without the Drive scope
    "no_refresh_token",
    "unconfigured",  # the API has no OAuth client
    "unreachable",  # the code exchange timed out or Google was unavailable
    "exchange",  # the code exchange failed otherwise
    "conflict",  # two callbacks for one tenant at once
    "database",  # the database was unavailable
    "rate_limit",  # too many callbacks from this address
    "error",  # anything else
]
# The outcome codes (`?drive=<code>`), each reason's.
CallbackOutcome = Literal["connected", "refused", "denied", "failed", "busy"]
_OUTCOME: Final[dict[str, CallbackOutcome]] = {
    "state": "refused",
    "browser": "refused",
    "expired": "refused",
    "access_denied": "denied",
    "google": "refused",
    "no_code": "refused",
    "code_refused": "refused",
    "scope": "refused",
    "no_refresh_token": "failed",
    "unconfigured": "failed",
    "unreachable": "failed",
    "exchange": "failed",
    "conflict": "failed",
    "database": "failed",
    "rate_limit": "busy",
    "error": "failed",
}


class CallbackRefused(HTTPException):
    """A callback that connected nothing, with the reason a browser is sent back with. An API
    client gets the status and the detail, as from any HTTPException."""

    def __init__(
        self,
        status_code: int,
        detail: str,
        reason: CallbackReason,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(status_code, detail, headers=headers)
        self.reason: CallbackReason = reason


def _refused(detail: str, reason: CallbackReason) -> CallbackRefused:
    return CallbackRefused(status.HTTP_400_BAD_REQUEST, detail, reason)


def _reason_of(exc: HTTPException) -> CallbackReason:
    if isinstance(exc, CallbackRefused):
        return exc.reason
    # Raised by shared helpers (`_db_unavailable`, `_save_connection`) without a reason.
    if exc.status_code == status.HTTP_409_CONFLICT:
        return "conflict"
    if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
        return "database"
    return "error"


@router.get("/callback")
async def callback(
    request: Request,
    drive: Runtime,
    state: Annotated[str, Query(max_length=200)] = "",
    code: Annotated[str | None, Query(max_length=2048)] = None,
    error: Annotated[str | None, Query(max_length=200)] = None,
) -> Response:
    """Google's redirect back. Authenticated by the state and the binding cookie, not by a
    session (the session cookie is SameSite=Strict, which a cross-site redirect doesn't send).
    Counted per client address first, before any database work (follow-up 154).

    A browser (it asks for `text/html`) is sent back (303) to the web screen (`return_url`,
    when its origin is one of `allowed_origins`) with `?drive=<outcome>&reason=<reason>`,
    whatever happened (follow-up 162). The
    outcome comes from what the checks found, never from the query alone: a Google `error`
    counts only once the state and the binding are good. Any other client gets the JSON status,
    or the error, as before."""
    back = _return_url(request, drive)
    try:
        response = await _callback(request, drive, state, code, error)
    except HTTPException as exc:
        if back is None:
            raise
        reason = _reason_of(exc)
        query = urlencode({"drive": _OUTCOME[reason], "reason": reason})
        return RedirectResponse(f"{back}?{query}", status_code=status.HTTP_303_SEE_OTHER)
    if back is not None:
        redirect = RedirectResponse(
            f"{back}?drive=connected", status_code=status.HTTP_303_SEE_OTHER
        )
        redirect.delete_cookie(BINDING_COOKIE, path=CALLBACK_PATH)
        return redirect
    return response


def _return_url(request: Request, drive: DriveRuntime) -> str | None:
    """Where to send a person's browser after the callback, or None for the JSON answer: only
    for a browser navigating, and only to a configured URL on an origin the API already trusts
    (`allowed_origins`, `return_url_allowed`; otherwise a warning, once per callback, and JSON,
    as ADR 0024 says)."""
    url = drive.settings.return_url
    if url is None or "text/html" not in request.headers.get("accept", "").lower():
        return None
    settings: Settings = request.app.state.settings
    if not return_url_allowed(url, settings.allowed_origins):
        log.warning("google drive callback: return_url is not on an allowed origin; answering JSON")
        return None
    return url


def _rate_limited(wait: int) -> CallbackRefused:
    log.info("google drive callback refused: rate limit")
    return CallbackRefused(
        status.HTTP_429_TOO_MANY_REQUESTS,
        f"too many callback requests; retry after {wait} s",
        "rate_limit",
        headers={"Retry-After": str(wait)},
    )


async def _callback(
    request: Request,
    drive: DriveRuntime,
    state: str,
    code: str | None,
    error: str | None,
) -> Response:
    client = client_address(request)
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    wait = drive.callbacks.check(client)
    if wait is not None:
        raise _rate_limited(wait)
    if drive.oauth is None:
        raise CallbackRefused(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Google Drive is not configured", "unconfigured"
        )
    tenant_id = parse_state(state)
    if tenant_id is None:
        raise _refused("unknown or malformed state; connect again", "state")
    logs.bind(tenant_id=tenant_id)
    binding = request.cookies.get(BINDING_COOKIE)
    if binding is None:
        log.info("google drive callback refused: no binding cookie")
        raise _refused(
            "this browser did not start the connection; connect again from it", "browser"
        )
    # Counted across API processes before the state is looked up (follow-up 163; ADR 0024
    # amendment of 2026-12-28, proposed). After the cookie's presence check, so a callback
    # refused on that costs no database work.
    wait = await drive.callbacks.check_shared(sessions, tenant_id, client)
    if wait is not None:
        raise _rate_limited(wait)
    try:
        async with tenant_session(sessions, tenant_id) as session, session.begin():
            # Used first, whatever follows: a state works once, even when the rest fails.
            row = (
                await session.execute(
                    update(drive_oauth_states)
                    .where(
                        drive_oauth_states.c.state_hash == _digest(state),
                        drive_oauth_states.c.used_at.is_(None),
                    )
                    .values(used_at=func.now())
                    .returning(
                        drive_oauth_states.c.binding_hash,
                        drive_oauth_states.c.code_verifier,
                        drive_oauth_states.c.caller,
                        (drive_oauth_states.c.expires_at > func.now()).label("live"),
                    )
                )
            ).one_or_none()
    except DBAPIError as exc:
        raise _db_unavailable(exc, "callback") from exc
    if row is None:
        log.info("google drive callback refused: unknown or used state")
        raise _refused("unknown or already used state; connect again", "state")
    if not hmac.compare_digest(bytes(row.binding_hash), _digest(binding)):
        log.warning("google drive callback refused: binding mismatch")
        raise _refused(
            "this browser did not start the connection; connect again from it", "browser"
        )
    if not row.live:
        raise _refused("the connection attempt expired; connect again", "expired")
    if error is not None:
        reason = error if re.fullmatch(r"[a-z_]{1,64}", error) else "error"
        log.info("google drive callback: Google returned %s", reason)
        raise _refused(
            f"Google returned {reason}; nothing was connected",
            "access_denied" if reason == "access_denied" else "google",
        )
    if not code:
        raise _refused("no authorization code; connect again", "no_code")

    async with drive.http() as http:
        try:
            grant = await GoogleClient(drive.oauth, drive.settings, http).exchange_code(
                code, row.code_verifier
            )
        except ReconnectNeeded:
            raise _refused(
                "Google refused the authorization code; connect again", "code_refused"
            ) from None
        except DriveError as exc:
            log.warning("google drive callback: code exchange failed: %s", exc.error_class)
            raise CallbackRefused(
                503 if exc.transient else 502,
                "the code exchange with Google failed; connect again",
                "unreachable" if exc.transient else "exchange",
            ) from None
        except httpx.HTTPError as exc:
            log.warning("google drive callback: code exchange failed: %s", type(exc).__name__)
            raise CallbackRefused(503, "Google unreachable; connect again", "unreachable") from None
    if drive.settings.scope not in grant.scopes():
        raise _refused("Drive access was not granted; connect again and allow it", "scope")
    if grant.refresh_token is None:
        raise CallbackRefused(
            status.HTTP_502_BAD_GATEWAY,
            "Google returned no refresh token; remove the app's access in your Google account"
            " and connect again",
            "no_refresh_token",
        )
    connection = await _save_connection(
        sessions, tenant_id, row.caller, drive.settings.scope, grant.refresh_token
    )
    log.info("google drive: connected (connection %s)", connection.id)
    refused: int | None = None  # unknown: the connection is saved, so this answer still is 200
    try:  # a reconnect keeps the tenant's refused files
        async with tenant_session(sessions, tenant_id) as session:
            refused = await _refused_count(session)
    except DBAPIError as exc:
        log.warning("google drive callback: refused files not counted: %s", type(exc.orig).__name__)
    out = _status_out(drive, connection, refused)
    response = Response(out.model_dump_json(), media_type="application/json")
    response.delete_cookie(BINDING_COOKIE, path=CALLBACK_PATH)
    return response


async def _save_connection(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: UUID,
    caller: str,
    scope: str,
    refresh_token: SecretStr,
) -> ConnectionOut:
    """The tenant's live connection, re-armed with the new token, or a new one."""
    token = refresh_token.get_secret_value()
    try:
        async with tenant_session(sessions, tenant_id) as session, session.begin():
            existing = await _live_connection(session, lock=True)
            values: dict[str, Any] = {
                "status": "active",
                "scope": scope,
                "connected_by": caller,
                "consecutive_failures": 0,
                "last_error_class": None,
                "next_poll_at": func.now(),
                "poll_lease": None,
                "updated_at": func.now(),
            }
            if existing is None:
                connection_id = (
                    await session.execute(
                        insert(drive_connections)
                        .values(tenant_id=tenant_id, **values)
                        .returning(drive_connections.c.id)
                    )
                ).scalar_one()
            else:
                connection_id = existing.id
                await session.execute(
                    update(drive_connections)
                    .where(drive_connections.c.id == connection_id)
                    .values(**values)
                )
            await _supersede_revokes(session)
            statement = insert(drive_tokens).values(
                connection_id=connection_id, tenant_id=tenant_id, refresh_token=token
            )
            await session.execute(
                statement.on_conflict_do_update(
                    index_elements=[drive_tokens.c.connection_id],
                    set_={"refresh_token": token, "updated_at": func.now()},
                )
            )
            saved = await _live_connection(session)
    except IntegrityError as exc:  # two callbacks for one tenant at once
        raise HTTPException(status.HTTP_409_CONFLICT, "connected twice at once; retry") from exc
    except DBAPIError as exc:
        raise _db_unavailable(exc, "callback") from exc
    if saved is None:  # the transaction above committed one
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "connection not saved")
    return saved


async def _supersede_revokes(session: AsyncSession) -> None:
    """The tenant connected again while an earlier disconnect's revoke is still queued: that
    revoke is dropped and its token deleted unrevoked. The new consent may be the same Google
    account's, and revoking the old token could end the new grant as well. A revoke already
    in flight loses its lease and writes nothing more to the database, but if its request has
    reached Google it may still end the new grant: the new connection's first poll then sets
    `reconnect_needed`, and the person connects once more."""
    superseded = (
        (
            await session.execute(
                update(drive_connections)
                .where(drive_connections.c.revoke_status == "pending")
                .values(revoke_status="superseded", poll_lease=None, updated_at=func.now())
                .returning(drive_connections.c.id)
            )
        )
        .scalars()
        .all()
    )
    if superseded:
        await session.execute(
            drive_tokens.delete().where(drive_tokens.c.connection_id.in_(superseded))
        )
        log.info("google drive: %d queued revoke(s) superseded by a reconnect", len(superseded))


async def _expire_revokes(session: AsyncSession) -> list[UUID]:
    """The tenant's queued revokes past their deadline (follow-up 174): the poller is opt-in,
    so with none running a disconnected workspace would keep a usable refresh token for good.
    Past the revoke's stored deadline (`revoke_deadline_at`, set by the disconnect from
    `revoke_deadline_s`, migration 0034) the token is deleted here without a revoke at Google,
    recorded as
    `expired` with `REVOKE_DEADLINE_CLASS`; the status then says to remove the access by hand.
    A revoke a poller holds is left to it: one with a live lease, or one a poller put back with
    a retry time still ahead (`next_poll_at` is set in the future only by a poller's claim or
    its backoff; a disconnect sets it to now), so a revoke in backoff is never taken from the
    poller that would retry it (wave 14 review); its end, or the time lapsing, decides. Run in
    the caller's transaction, for the caller's tenant only (RLS), whenever the tenant's Drive
    status is read or a connection started, so the deadline is enforced on the tenant's next
    visit, not at the minute it passes; the maintenance worker's pass over every tenant
    (`intake_expire_drive_revokes`, migration 0034, follow-up 174) ends the rest by the same
    rules. Returns the expired connections' IDs: the caller reports them (`_report_expired`)
    once the transaction has committed."""
    c = drive_connections.c
    held = c.next_poll_at > func.now()
    expired = (
        (
            await session.execute(
                update(drive_connections)
                .where(
                    c.revoke_status == "pending",
                    c.revoke_deadline_at < func.now(),
                    ~held,
                )
                .values(
                    revoke_status="expired",
                    last_error_class=REVOKE_DEADLINE_CLASS,
                    poll_lease=None,
                    updated_at=func.now(),
                )
                .returning(c.id)
            )
        )
        .scalars()
        .all()
    )
    if expired:
        await session.execute(
            drive_tokens.delete().where(drive_tokens.c.connection_id.in_(expired))
        )
    return list(expired)


def _report_expired(expired: list[UUID]) -> None:
    """One warning and one dead-letter event per revoke `_expire_revokes` ended, called after its
    transaction committed (a rolled-back expiry is never reported)."""
    for connection_id in expired:
        log.warning(
            "google drive revoke: deadline passed with no poller (connection %s); token"
            " deleted unrevoked, the access must be removed by hand",
            connection_id,
        )
        observability.capture_dead(DriveDeadLetter(REVOKE_DEADLINE_CLASS))


@router.get("/folders", responses={404: {}, 409: {}, 429: {}, 502: {}, 503: {}})
async def list_folders(request: Request, tenant_id: RunTenant, drive: Runtime) -> FolderList:
    """The connected account's top-level My Drive folders, by name, to pick the watched one
    from: a token refresh and up to `FOLDER_PAGES` list pages at Google, made now (a person is
    waiting). Counted against the tenant's rate limit, as retry is. Names are untrusted
    display strings (`folder_display_name`); IDs that aren't Drive IDs are left out."""
    if drive.oauth is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Google Drive is not configured")
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    try:
        async with tenant_session(sessions, tenant_id) as session:
            current = await _live_connection(session)
            token = None
            if current is not None:
                token = (
                    await session.execute(
                        select(drive_tokens.c.refresh_token).where(
                            drive_tokens.c.connection_id == current.id
                        )
                    )
                ).scalar_one_or_none()
    except DBAPIError as exc:
        raise _db_unavailable(exc, "folders") from exc
    if current is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no Google Drive connection")
    if current.status == "reconnect_needed" or not token:
        raise HTTPException(status.HTTP_409_CONFLICT, "connect again first")
    budget = CallBudget(2 + FOLDER_PAGES)  # a refresh, its one retry (317) and the pages
    folders: list[FolderOut] = []
    truncated = False
    async with drive.http() as http:
        google = GoogleClient(drive.oauth, drive.settings, http)
        try:
            async with asyncio.timeout(FOLDER_LIST_DEADLINE_S):
                grant, sent = await _refresh(google, sessions, tenant_id, current.id, token, budget)
                if grant.refresh_token is not None:  # Google rotated it
                    await _store_refresh_token(
                        sessions, tenant_id, current.id, grant.refresh_token, used=sent
                    )
                access = grant.access_token.get_secret_value()
                page_token: str | None = None
                for page_number in range(FOLDER_PAGES):
                    page = await google.list_top_folders(access, page_token, budget)
                    for item in page.files:
                        name = folder_display_name(item.name)
                        if name is not None and _FILE_ID.fullmatch(item.id):
                            folders.append(FolderOut(id=item.id, name=name))
                    page_token = page.next_page_token
                    if page_token is None:
                        break
                    truncated = page_number == FOLDER_PAGES - 1
        except TimeoutError:
            log.warning("google drive folders: no answer within %.0f s", FOLDER_LIST_DEADLINE_S)
            raise HTTPException(503, "Google did not answer in time; try again") from None
        except ReconnectNeeded:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "Google refused the stored access: connect again"
            ) from None
        except DriveError as exc:
            log.warning("google drive folders: %s", exc.error_class)
            code = status.HTTP_503_SERVICE_UNAVAILABLE if exc.transient else 502
            raise HTTPException(code, "Google did not list the folders; try again") from None
        except httpx.HTTPError as exc:
            log.warning("google drive folders: %s", type(exc).__name__)
            raise HTTPException(503, "Google unreachable; try again") from None
        except DBAPIError as exc:
            raise _db_unavailable(exc, "folders") from exc
    folders.sort(key=lambda f: (f.name.casefold(), f.id))
    return FolderList(
        folders=folders,
        truncated=truncated,
    )


async def _stored_refresh_token(
    sessions: async_sessionmaker[AsyncSession], tenant_id: UUID, connection_id: UUID
) -> str | None:
    async with tenant_session(sessions, tenant_id) as session:
        token: str | None = (
            await session.execute(
                select(drive_tokens.c.refresh_token).where(
                    drive_tokens.c.connection_id == connection_id
                )
            )
        ).scalar_one_or_none()
    return token


async def _refresh(
    google: GoogleClient,
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: UUID,
    connection_id: UUID,
    token: str,
    budget: CallBudget,
) -> tuple[TokenGrant, str]:
    """Refresh with `token`, the one this caller read, and return the grant with the token it
    was made with. When Google refuses `token` as `invalid_grant` but the stored token is no
    longer `token` (another refresh rotated and stored one meanwhile, follow-up 317), the
    refusal says nothing about the grant: refresh once more with the stored token. Otherwise
    the refusal stands (`ReconnectNeeded`)."""
    try:
        return await google.refresh(token, budget), token
    except ReconnectNeeded:
        stored = await _stored_refresh_token(sessions, tenant_id, connection_id)
        if not stored or stored == token:
            raise
    log.info("google drive: the refresh token was superseded by a concurrent refresh; retrying")
    return await google.refresh(stored, budget), stored


async def _store_refresh_token(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: UUID,
    connection_id: UUID,
    token: SecretStr,
    *,
    used: str,
) -> bool:
    """Keep a refresh token Google rotated, only if the stored one is still `used`, the token
    this refresh sent: when the folder list and the poller refresh at once and Google rotates
    both, the first to store wins and the other keeps it, instead of the last writer putting an
    older token back (review of wave 11). Whether it was stored."""
    async with tenant_session(sessions, tenant_id) as session, session.begin():
        result = await session.execute(
            update(drive_tokens)
            .where(drive_tokens.c.connection_id == connection_id)
            .where(drive_tokens.c.refresh_token == used)
            .values(refresh_token=token.get_secret_value(), updated_at=func.now())
        )
    stored = bool(getattr(result, "rowcount", 0))
    if not stored:
        log.info("google drive: a rotated refresh token was not stored; another refresh stored one")
    return stored


@router.put("/folder")
async def choose_folder(
    body: FolderIn, request: Request, tenant_id: RunTenant, drive: Runtime
) -> DriveStatus:
    """Watch this folder (its ID from `GET .../folders`, or the last part of its Drive URL),
    with the name the list showed, if any. Every receipt file in it is imported, those already
    there included: use a folder kept for receipts. A failed connection is re-armed; the next
    poll checks that the folder exists."""
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            async with session.begin():
                current = await _live_connection(session, lock=True)
                if current is None:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "no Google Drive connection")
                values: dict[str, Any] = {
                    "folder_id": body.folder_id,
                    "folder_name": (
                        None if body.folder_name is None else folder_display_name(body.folder_name)
                    ),
                    "page_token": None,
                    "next_poll_at": func.now(),
                    "updated_at": func.now(),
                }
                if current.status == "failed":
                    values |= {"status": "active", "consecutive_failures": 0}
                    values["last_error_class"] = None
                await session.execute(
                    update(drive_connections)
                    .where(drive_connections.c.id == current.id)
                    .values(**values)
                )
            connection = await _live_connection(session)
            refused = await _refused_count(session)
    except DBAPIError as exc:
        raise _db_unavailable(exc, "folder") from exc
    return _status_out(drive, connection, refused)


@router.post("/retry")
async def retry(request: Request, tenant_id: RunTenant, drive: Runtime) -> DriveStatus:
    """Poll again now: a failed connection (the dead letter) is re-armed with its failures
    cleared, and the files a poll could not download or store (RETRYABLE_SKIPS) are forgotten,
    so the next poll tries them again. A connection that needs reconnecting is a 409: only a new
    consent fixes it."""
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            async with session.begin():
                current = await _live_connection(session, lock=True)
                if current is None:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "no Google Drive connection")
                if current.status == "reconnect_needed":
                    raise HTTPException(status.HTTP_409_CONFLICT, "connect again first")
                await session.execute(
                    update(drive_connections)
                    .where(drive_connections.c.id == current.id)
                    .values(
                        status="active",
                        consecutive_failures=0,
                        last_error_class=None,
                        next_poll_at=func.now(),
                        updated_at=func.now(),
                    )
                )
                await session.execute(
                    drive_skipped_files.delete().where(
                        drive_skipped_files.c.reason.in_(RETRYABLE_SKIPS)
                    )
                )
            connection = await _live_connection(session)
            refused = await _refused_count(session)
    except DBAPIError as exc:
        raise _db_unavailable(exc, "retry") from exc
    return _status_out(drive, connection, refused)


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect(request: Request, tenant_id: RunTenant, drive: Runtime) -> Response:
    """Stop polling at once and queue the revoke of the grant at Google: the poller revokes it
    with the stored refresh token, then deletes the token (`revoke_status`, follow-up 148). No
    Google call is made in this request. Documents already imported stay. The revoke's
    deadline is fixed here, from this API's `revoke_deadline_s` (follow-up 174, migration
    0034): the maintenance worker's pass reads it from the row, not from its own settings."""
    try:
        async with (
            tenant_session(request.app.state.sessions, tenant_id) as session,
            session.begin(),
        ):
            current = await _live_connection(session, lock=True)
            if current is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "no Google Drive connection")
            # A poll in flight loses its lease (`poll_lease`), so it writes nothing more.
            await session.execute(
                update(drive_connections)
                .where(drive_connections.c.id == current.id)
                .values(
                    status="disconnected",
                    disconnected_at=func.now(),
                    revoke_status="pending",
                    revoke_deadline_at=func.now()
                    + timedelta(seconds=drive.settings.revoke_deadline_s),
                    next_poll_at=func.now(),
                    consecutive_failures=0,
                    last_error_class=None,
                    poll_lease=None,
                    page_token=None,
                    updated_at=func.now(),
                )
            )
    except DBAPIError as exc:
        raise _db_unavailable(exc, "disconnect") from exc
    log.info("google drive: disconnected (connection %s), revoke queued", current.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# -- the poller -----------------------------------------------------------------------------


PollOutcome = Literal[
    "not_due",
    "ok",
    "partial",
    "retrying",
    "failed",
    "reconnect_needed",
    "swept_wait",  # the orphan sweep's guard refused a file's row (follow-up 315)
    # A disconnected connection's queued revoke (follow-up 148).
    "revoked",
    "revoke_retrying",
    "revoke_failed",
    "revoke_skipped",  # the tenant has a Sheets target on the same OAuth client
]


@dataclass
class PollReport:
    outcome: PollOutcome = "ok"
    created: int = 0
    replayed: int = 0  # already a document: skipped without a download
    skipped: Counter[str] = field(default_factory=Counter)
    error_class: str | None = None
    calls: int = 0
    incomplete: bool = False  # Drive flagged a listing `incompleteSearch`
    # Files the store refused one after another in this poll (follow-up 159).
    store_refusal_streak: int = 0


@dataclass(frozen=True)
class _Claim:
    lease: UUID
    folder_id: str | None
    page_token: str | None
    failures: int
    refresh_token: str
    revoke: bool = False  # a disconnected connection whose grant is to be revoked
    # The tenant has a Google Sheets target, which uses the same OAuth client: the revoke at
    # Google is skipped, as it may end that grant too (ADR 0024, ADR 0025).
    sheets_shared: bool = False


@dataclass
class Poller:
    """Polls one connection at a time; shared by the loop and the tests."""

    sessions: async_sessionmaker[AsyncSession]
    store: BlobStore
    drive: DriveRuntime
    http: httpx.AsyncClient
    upload_max_bytes: int
    rng: random.Random = field(default_factory=random.Random)

    @property
    def settings(self) -> DriveSettings:
        return self.drive.settings

    async def due(self) -> list[tuple[UUID, UUID]]:
        async with self.sessions() as session:
            rows = await session.execute(
                text("SELECT tenant_id, connection_id FROM intake_drive_due(:limit)"),
                {"limit": self.settings.due_batch},
            )
            return [(r.tenant_id, r.connection_id) for r in rows]

    async def poll_due(self) -> list[PollReport]:
        reports = []
        for tenant_id, connection_id in await self.due():
            reports.append(await self.poll(tenant_id, connection_id))
        return reports

    async def _claim(self, tenant_id: UUID, connection_id: UUID) -> _Claim | None:
        lease = uuid4()
        c = drive_connections.c
        polling = (c.status == "active") & c.folder_id.is_not(None)
        async with tenant_session(self.sessions, tenant_id) as session, session.begin():
            row = (
                await session.execute(
                    update(drive_connections)
                    .where(
                        c.id == connection_id,
                        polling | (c.revoke_status == "pending"),
                        c.next_poll_at <= func.now(),
                    )
                    .values(
                        poll_lease=lease,
                        next_poll_at=func.now() + timedelta(seconds=self.settings.lease_s),
                        last_polled_at=case((polling, func.now()), else_=c.last_polled_at),
                        updated_at=func.now(),
                    )
                    .returning(
                        c.folder_id,
                        c.page_token,
                        c.consecutive_failures,
                        (c.revoke_status == "pending").label("revoke"),
                    )
                )
            ).one_or_none()
            if row is None:
                return None
            token = (
                await session.execute(
                    select(drive_tokens.c.refresh_token).where(
                        drive_tokens.c.connection_id == connection_id
                    )
                )
            ).scalar_one_or_none()
            shared = bool(row.revoke) and bool(
                (await session.execute(select(exists(select(sheets_targets.c.id))))).scalar_one()
            )
        # An active connection always has a token: none is treated as reconnect (a revoke
        # without one has nothing to send and fails).
        return _Claim(
            lease,
            row.folder_id,
            row.page_token,
            row.consecutive_failures,
            token or "",
            revoke=bool(row.revoke),
            sheets_shared=shared,
        )

    async def _fenced(
        self, tenant_id: UUID, connection_id: UUID, lease: UUID, **values: Any
    ) -> bool:
        async with tenant_session(self.sessions, tenant_id) as session, session.begin():
            result = await session.execute(
                update(drive_connections)
                .where(
                    drive_connections.c.id == connection_id,
                    drive_connections.c.poll_lease == lease,
                )
                .values(updated_at=func.now(), **values)
            )
        if result.rowcount != 1:  # type: ignore[attr-defined]
            log.warning("google drive poll: lease lost (connection %s)", connection_id)
            return False
        return True

    async def poll(self, tenant_id: UUID, connection_id: UUID) -> PollReport:
        """One poll of one connection: claim, scan, record the outcome."""
        with logs.bound(tenant_id=tenant_id):
            claim = await self._claim(tenant_id, connection_id)
            if claim is None:
                return PollReport(outcome="not_due")
            if claim.revoke:
                return await self._revoke(tenant_id, connection_id, claim)
            report = PollReport()
            budget = CallBudget(self.settings.max_calls_per_poll)
            try:
                async with asyncio.timeout(self.settings.poll_deadline_s):
                    complete = await self._scan(tenant_id, connection_id, claim, budget, report)
            except ReconnectNeeded:
                return await self._reconnect(tenant_id, connection_id, claim, report)
            except DriveError as exc:
                return await self._failed(
                    tenant_id, connection_id, claim, report, exc.error_class, exc.transient
                )
            except SweptObjectError as exc:
                return await self._swept_wait(
                    tenant_id, connection_id, claim, report, exc.retry_after_s
                )
            except IntakeError as exc:
                name = "StoreUnavailable" if exc.transient else "StoreRefused"
                return await self._failed(
                    tenant_id, connection_id, claim, report, name, exc.transient
                )
            except httpx.TimeoutException:
                return await self._failed(
                    tenant_id, connection_id, claim, report, "GoogleTimeout", True
                )
            except httpx.HTTPError:
                return await self._failed(
                    tenant_id, connection_id, claim, report, "NetworkError", True
                )
            except TimeoutError:
                return await self._failed(
                    tenant_id, connection_id, claim, report, "PollTimeout", True
                )
            except DBAPIError:
                raise  # the loop logs it and the lease lapses: the poll is tried again
            except Exception as exc:  # a bug, or a Google answer of a shape no check expected
                # The class only, never the message (it may quote a response). Dead-lettered so
                # one bad connection can't stop the loop on every tick.
                log.error("google drive poll: unexpected %s", type(exc).__name__)
                return await self._failed(
                    tenant_id, connection_id, claim, report, "UnexpectedError", False
                )
            finally:
                report.calls = self.settings.max_calls_per_poll - budget.left
            report.outcome = "ok" if complete else "partial"
            values: dict[str, Any] = {
                "poll_lease": None,
                "consecutive_failures": 0,
                "last_error_class": None,
                "last_success_at": func.now(),
                "documents_created": drive_connections.c.documents_created + report.created,
                "next_poll_at": func.now() + timedelta(seconds=self.settings.poll_interval_s),
            }
            await self._fenced(tenant_id, connection_id, claim.lease, **values)
            log.info(
                "google drive poll: %s, %d created, %d already imported, %d skipped, %d calls",
                report.outcome,
                report.created,
                report.replayed,
                sum(report.skipped.values()),
                report.calls,
            )
            return report

    async def _revoke(self, tenant_id: UUID, connection_id: UUID, claim: _Claim) -> PollReport:
        """Revoke a disconnected connection's grant at Google, then delete its token. Transient
        failures back off as a poll does; a refusal, or `max_failures` in a row, ends it as
        `failed` (the token is deleted anyway: it is no use to keep, and the status tells the
        person to remove the access by hand)."""
        report = PollReport(outcome="revoked")
        if claim.sheets_shared:
            # Same OAuth client as the tenant's Sheets export: Google's revoke may end the whole
            # grant, Sheets' included. Delete the Drive token unrevoked instead (no Google call).
            report.outcome = "revoke_skipped"
            if await self._end_revoke(
                tenant_id, connection_id, claim.lease, "skipped_shared", None
            ):
                log.info("google drive revoke: skipped, a Sheets target shares the grant")
            return report
        if not claim.refresh_token:
            error_class, transient = "TokenMissing", False
        else:
            try:
                google = GoogleClient(self._oauth(), self.settings, self.http)
                async with asyncio.timeout(self.settings.timeout_s * 2):
                    revoked = await google.revoke(claim.refresh_token)
            except DriveError as exc:
                error_class, transient = exc.error_class, exc.transient
            except httpx.TimeoutException:
                error_class, transient = "GoogleTimeout", True
            except httpx.HTTPError:
                error_class, transient = "NetworkError", True
            except TimeoutError:
                error_class, transient = "GoogleTimeout", True
            except DBAPIError:
                raise
            except Exception as exc:  # as in `poll`: the class only, and a dead letter
                log.error("google drive revoke: unexpected %s", type(exc).__name__)
                error_class, transient = "UnexpectedError", False
            else:
                report.calls = 1
                if await self._end_revoke(tenant_id, connection_id, claim.lease, "revoked", None):
                    log.info(
                        "google drive revoke: %s; token deleted",
                        "revoked" if revoked else "Google says the token was already invalid",
                    )
                return report
            report.calls = 1
        report.error_class = error_class
        failures = claim.failures + 1
        if transient and failures < self.settings.max_failures:
            policy = RetryPolicy(
                base_s=self.settings.backoff_base_s, cap_s=self.settings.backoff_cap_s, rng=self.rng
            )
            wait = policy.wait_s(failures)
            report.outcome = "revoke_retrying"
            await self._fenced(
                tenant_id,
                connection_id,
                claim.lease,
                poll_lease=None,
                consecutive_failures=failures,
                last_error_class=error_class,
                next_poll_at=func.now() + timedelta(seconds=wait),
            )
            log.warning(
                "google drive revoke failed (%s), attempt %d; next in %.0f s",
                error_class,
                failures,
                wait,
            )
            return report
        report.outcome = "revoke_failed"
        if await self._end_revoke(tenant_id, connection_id, claim.lease, "failed", error_class):
            log.error(
                "google drive revoke failed (%s); token deleted, the access must be removed"
                " by hand",
                error_class,
            )
            observability.capture_dead(DriveDeadLetter(error_class))
        return report

    async def _end_revoke(
        self,
        tenant_id: UUID,
        connection_id: UUID,
        lease: UUID,
        outcome: Literal["revoked", "failed", "skipped_shared"],
        error_class: str | None,
    ) -> bool:
        """Record the revoke's end and delete the token, in one transaction, if this poller
        still holds the lease (a reconnect may have superseded it meanwhile)."""
        async with tenant_session(self.sessions, tenant_id) as session, session.begin():
            ended = (
                await session.execute(
                    update(drive_connections)
                    .where(
                        drive_connections.c.id == connection_id,
                        drive_connections.c.poll_lease == lease,
                        drive_connections.c.revoke_status == "pending",
                    )
                    .values(
                        revoke_status=outcome,
                        poll_lease=None,
                        last_error_class=error_class,
                        updated_at=func.now(),
                    )
                    .returning(drive_connections.c.id)
                )
            ).one_or_none()
            if ended is None:
                log.warning("google drive revoke: lease lost (connection %s)", connection_id)
                return False
            await session.execute(
                drive_tokens.delete().where(drive_tokens.c.connection_id == connection_id)
            )
        return True

    async def _reconnect(
        self, tenant_id: UUID, connection_id: UUID, claim: _Claim, report: PollReport
    ) -> PollReport:
        report.outcome = "reconnect_needed"
        report.error_class = "InvalidGrant"
        await self._fenced(
            tenant_id,
            connection_id,
            claim.lease,
            status="reconnect_needed",
            poll_lease=None,
            last_error_class="InvalidGrant",
            documents_created=drive_connections.c.documents_created + report.created,
        )
        log.warning("google drive poll: Google refused the refresh token; reconnect needed")
        return report

    async def _swept_wait(
        self,
        tenant_id: UUID,
        connection_id: UUID,
        claim: _Claim,
        report: PollReport,
        wait_s: int,
    ) -> PollReport:
        """The orphan sweep removed a file's stored copy moments before its row (migration
        0026's guard, follow-up 315): not the connection's fault, so no failure is counted and
        the next poll comes once the guard's window is over; the page token stays, so the file
        is listed again (the files stored before it replay by their keys)."""
        report.outcome = "swept_wait"
        await self._fenced(
            tenant_id,
            connection_id,
            claim.lease,
            poll_lease=None,
            documents_created=drive_connections.c.documents_created + report.created,
            next_poll_at=func.now() + timedelta(seconds=wait_s),
        )
        log.info("google drive poll: a file's stored copy was just swept; next in %d s", wait_s)
        return report

    async def _failed(
        self,
        tenant_id: UUID,
        connection_id: UUID,
        claim: _Claim,
        report: PollReport,
        error_class: str,
        transient: bool,
    ) -> PollReport:
        failures = claim.failures + 1
        report.error_class = error_class
        values: dict[str, Any] = {
            "poll_lease": None,
            "consecutive_failures": failures,
            "last_error_class": error_class,
            "documents_created": drive_connections.c.documents_created + report.created,
        }
        if transient and failures < self.settings.max_failures:
            policy = RetryPolicy(
                base_s=self.settings.backoff_base_s, cap_s=self.settings.backoff_cap_s, rng=self.rng
            )
            wait = policy.wait_s(failures)
            values["next_poll_at"] = func.now() + timedelta(seconds=wait)
            report.outcome = "retrying"
            log.warning(
                "google drive poll failed (%s), attempt %d; next in %.0f s",
                error_class,
                failures,
                wait,
            )
        else:
            values["status"] = "failed"
            report.outcome = "failed"
            log.error("google drive poll failed (%s); polling stopped (dead letter)", error_class)
        if await self._fenced(tenant_id, connection_id, claim.lease, **values) and (
            report.outcome == "failed"
        ):
            # Once per transition: a failed connection is never claimed again until a retry.
            observability.capture_dead(DriveDeadLetter(error_class))
        return report

    async def _scan(
        self,
        tenant_id: UUID,
        connection_id: UUID,
        claim: _Claim,
        budget: CallBudget,
        report: PollReport,
    ) -> bool:
        """List the folder from the stored page on; True when the scan reached its end."""
        if not claim.refresh_token:
            raise ReconnectNeeded
        if claim.folder_id is None:  # the claim's condition rules this out
            raise DriveError("FolderIdInvalid", transient=False)
        folder_id = claim.folder_id
        google = GoogleClient(self._oauth(), self.settings, self.http)
        try:
            grant, sent = await _refresh(
                google, self.sessions, tenant_id, connection_id, claim.refresh_token, budget
            )
        except BudgetSpent:
            return False
        access = grant.access_token.get_secret_value()
        if grant.refresh_token is not None:  # Google rotated it
            await _store_refresh_token(
                self.sessions, tenant_id, connection_id, grant.refresh_token, used=sent
            )
        page_token = claim.page_token
        complete = True
        while True:
            try:
                page = await google.list_folder(access, folder_id, page_token, budget)
            except BudgetSpent:
                return False
            except DriveError as exc:
                if page_token is not None and exc.error_class == "DriveRequestRefused":
                    # A stale page token: start the scan over next time.
                    await self._fenced(tenant_id, connection_id, claim.lease, page_token=None)
                    raise DriveError("PageTokenRefused", transient=True) from None
                raise
            if page.incomplete_search:
                # Drive says this listing may have left files out (shared drives): the scan
                # counts as partial, and the next full scan lists the folder again.
                report.incomplete = True
                complete = False
            if not await self._page(tenant_id, google, access, page, budget, report):
                return False
            page_token = page.next_page_token
            if not await self._fenced(tenant_id, connection_id, claim.lease, page_token=page_token):
                return False
            if page_token is None:
                if not complete:
                    log.warning("google drive poll: Drive reported an incomplete listing")
                return complete

    def _oauth(self) -> OAuthClient:
        if self.drive.oauth is None:
            raise DriveError("NotConfigured", transient=True)
        return self.drive.oauth

    async def _known(self, tenant_id: UUID, keys: list[str]) -> tuple[set[str], set[str]]:
        """Of these keys: those a document holds, and those a poll already refused."""
        if not keys:
            return set(), set()
        async with tenant_session(self.sessions, tenant_id) as session:
            held = await session.execute(
                select(documents.c.idempotency_key).where(documents.c.idempotency_key.in_(keys))
            )
            refused = await session.execute(
                select(drive_skipped_files.c.file_key).where(
                    drive_skipped_files.c.file_key.in_(keys)
                )
            )
            return {k for (k,) in held}, {k for (k,) in refused}

    async def _refuse(self, tenant_id: UUID, key: str, reason: SkipReason) -> None:
        async with tenant_session(self.sessions, tenant_id) as session, session.begin():
            await session.execute(
                insert(drive_skipped_files)
                .values(tenant_id=tenant_id, file_key=key, reason=reason)
                .on_conflict_do_nothing()
            )

    def _eligible(self, file: DriveFile, report: PollReport) -> str | None:
        """The file's key if its metadata allows an import; else counted as skipped. The
        metadata is Google's word, never trusted for the type: the bytes decide that later."""
        if file.mime_type.startswith(_GOOGLE_NATIVE):
            report.skipped["google_native"] += 1  # a Doc, Sheet or folder: no bytes to fetch
            return None
        if file.mime_type not in ACCEPTED_TYPES:
            report.skipped["unsupported_type"] += 1
            return None
        if file.size is not None and file.size > self.upload_max_bytes:
            report.skipped["too_large"] += 1
            return None
        md5 = (file.md5 or "").lower()
        if not _FILE_ID.fullmatch(file.id) or not _MD5.fullmatch(md5):
            report.skipped["no_checksum"] += 1
            return None
        return file_key(file.id, md5)

    async def _page(
        self,
        tenant_id: UUID,
        google: GoogleClient,
        access: str,
        page: FilePage,
        budget: CallBudget,
        report: PollReport,
    ) -> bool:
        """Import one page's new files; False when the budget ran out part way."""
        candidates = [(f, k) for f in page.files if (k := self._eligible(f, report))]
        held, refused = await self._known(tenant_id, [k for _, k in candidates])
        for drive_file, key in candidates:
            if key in held:
                report.replayed += 1
                continue
            if key in refused:
                report.skipped["refused_before"] += 1
                continue
            try:
                data = await google.download(access, drive_file.id, self.upload_max_bytes, budget)
            except BudgetSpent:
                return False
            except FileGone:
                report.skipped["gone"] += 1
                continue
            except FileTooLarge:
                await self._refuse(tenant_id, key, "too_large")
                report.skipped["too_large"] += 1
                continue
            except DriveError as exc:
                if exc.transient:  # a rate limit, a 5xx, a 401: the whole poll backs off
                    raise
                # This file only (a 403 such as an abuse flag or blocked downloads): recorded,
                # so the next scan doesn't stop on it again; retry forgets the record.
                log.warning("google drive poll: a file was not served (%s)", exc.error_class)
                await self._refuse(tenant_id, key, "download_refused")
                report.skipped["download_refused"] += 1
                continue
            md5 = key.rsplit(":", 1)[1]
            if hashlib.md5(data, usedforsecurity=False).hexdigest() != md5:
                # Not the listed version. Edited since it was listed: the next scan lists the new
                # checksum, a new key. Bytes that never match their checksum: recorded, so they
                # aren't downloaded on every poll.
                await self._refuse(tenant_id, key, "checksum_mismatch")
                report.skipped["checksum_mismatch"] += 1
                continue
            try:
                await self._import(tenant_id, drive_file, key, data, report)
            except IntakeError as exc:
                if exc.transient:  # the store or the database is down: the whole poll backs off
                    raise
                log.error("google drive poll: the %s refused a file", exc.what)
                report.store_refusal_streak += 1
                limit = self.settings.max_store_refusals_in_a_row
                if limit and report.store_refusal_streak >= limit:
                    # Several in a row: the store, not the files. This one is not recorded, so
                    # once the store is fixed a retry imports it (`StoreRefused`, dead letter).
                    raise
                await self._refuse(tenant_id, key, "store_refused")
                report.skipped["store_refused"] += 1
            else:
                report.store_refusal_streak = 0
        return True

    async def _import(
        self, tenant_id: UUID, drive_file: DriveFile, key: str, data: bytes, report: PollReport
    ) -> None:
        if not data:
            await self._refuse(tenant_id, key, "empty")
            report.skipped["empty"] += 1
            return
        content_type = sniff_content_type(data)
        if content_type is None:
            await self._refuse(tenant_id, key, "unsupported_type")
            report.skipped["unsupported_type"] += 1
            return
        with logs.bound():
            document, created = await store_document(
                self.sessions,
                self.store,
                tenant_id,
                data,
                content_type,
                filename=clean_filename(drive_file.name) or "drive-file",
                source=SOURCE,
                idempotency_key=key,
            )
            logs.bind(document_id=document.id)
            if document.sha256 != sha256_hex(data):
                # The key was already held by other bytes (client uploads may no longer name a
                # `drive:` key, `documents.RESERVED_KEY_PREFIXES`; a key taken before that was
                # enforced): never attach this file to it.
                log.error("google drive poll: idempotency key held by another file")
                await self._refuse(tenant_id, key, "key_clash")
                report.skipped["key_clash"] += 1
                return
            if created:
                report.created += 1
                log.info("document received")
            else:
                report.replayed += 1


# -- the poller process ---------------------------------------------------------------------


@asynccontextmanager
async def _poller(settings: Settings, drive: DriveRuntime) -> AsyncIterator[Poller]:
    from intake_api.blobstore import open_s3
    from intake_api.db import create_engine
    from intake_api.tenancy import session_factory

    engine = create_engine(settings.database_url)
    try:
        async with open_s3(settings) as store, drive.http() as http:
            yield Poller(session_factory(engine), store, drive, http, settings.upload_max_bytes)
    finally:
        await engine.dispose()


async def run_poller(*, once: bool = False) -> int:
    from intake_api.settings import load_settings

    settings = load_settings("api")
    logs.configure(logging.INFO, settings.log_format)
    # A background process: it reports to the workers' Sentry project (S7.1), tagged
    # `queue=drive`; a connection that dead-letters is reported once (`_failed`).
    observability.init("worker", queue="drive")
    drive_settings = load_drive_settings()
    try:
        oauth = load_oauth_client(drive_settings)
    except DriveConfigError as exc:
        log.error("google drive poller: %s", exc)
        return 2
    if oauth is None:
        log.error("google drive poller: no %s in the API's credentials folder", CLIENT_FILE)
        return 2
    drive = DriveRuntime(drive_settings, oauth)
    async with _poller(settings, drive) as poller:
        log.info("google drive poller starting")
        while True:
            try:
                await poller.poll_due()
            except DBAPIError as exc:
                log.warning("google drive poller: database error: %s", type(exc.orig).__name__)
            if once:
                return 0
            await asyncio.sleep(drive_settings.tick_s)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m intake_api.drive")
    sub = parser.add_subparsers(dest="command", required=True)
    poll = sub.add_parser("poll", help="poll due Drive connections (the API service's poller)")
    poll.add_argument("--once", action="store_true", help="one round, then exit")
    args = parser.parse_args(argv)
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    return asyncio.run(run_poller(once=args.once), loop_factory=loop_factory)


if __name__ == "__main__":
    raise SystemExit(main())
