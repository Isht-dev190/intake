"""Google Sheets export (S6.5; ADR 0025, proposed): every accepted receipt, the reviewer-approved
ones included, is appended as one row to a Google Sheet the app creates in the tenant's Drive.

Pieces:
- **Scope** `drive.file`: the app sees only files it created (or a person opened with it), so
  the token can't read or change any other file in the account. The sheet is therefore one the
  app makes itself.
- **Connect** (`GET` or `POST /integrations/google-sheets/connect`) and **callback**
  (`GET .../callback`): the same authorization-code flow with PKCE and a browser-binding cookie
  as Drive intake (ADR 0024), with its own state table, so a state can't be spent on the other
  integration's callback. The callback is the one Google call made in a request (the code
  exchange, through `drive.GoogleClient`). A grant without `drive.file`, or carrying any broader
  Drive or Sheets scope, stores nothing.
- **Tokens** live where Sheets is called (CLAUDE.md §8): the deliver service. The API may only
  INSERT a refresh token into `sheets_tokens` (migration 0021), as it inserts webhook secrets
  (ADR 0018); it can never read one back. Access tokens are never stored.
- **Outbox**: `DeliverStageWithSheets`, the deliver stage's work, writes one `sheet_exports`
  row per accepted document generation when the tenant has a target, before it sends the
  webhooks: the deliver job enqueued in the commit that accepted the document (ADR 0018) is the
  outbox entry for both. The row holds the exact cells every attempt sends.
- **Exporter** (`intake-worker sheets`, role `deliver`, the deliver service's own credentials
  folder): every `tick_s` it asks `intake_sheets_due` for due targets and runs each: claim (a
  lease), refresh the access token, create the sheet if it has none (found again by a private
  Drive app property if an earlier create timed out, so never two), write the header, then
  append pending rows in batches with `valueInputOption=RAW`.
- **Idempotency**: the first cell of each row is its key, `intake:<document hex>:<generation>`.
  A row that has been attempted before is looked for in the sheet's key column before it is
  appended again, so a timeout after Google applied an append, a crash, or a lost lease never
  writes a second row (`exported_range` is empty for rows found that way).
- **Failures** (ADR 0015's rules on the target row, as Drive's poller keeps them): per-call
  timeout, a run deadline under the lease, at most `max_calls_per_run` Google calls per run.
  A 429, 5xx, 401, a rate-limit 403, a timeout or a network error backs the target off with
  full jitter (`queue.RetryPolicy`); after `max_failures` in a row, or at once for one that
  can't succeed (a 404, another 403, a 400), the target is `failed` (the dead letter) and the
  rows of the batch in flight are `dead`; `POST .../retry` re-arms both. `invalid_grant` sets
  `reconnect_needed`: no attempt is used up and pending rows wait for a new consent.
- **Disconnect** deletes the target, its tokens and its export log. With
  `INTAKE_SHEETS_REVOKE_ON_DISCONNECT` (follow-up 168; the ADR 0025 amendment of 2026-12-30,
  proposed, off by default: ADR 0025 as accepted does not revoke) it first moves the newest
  refresh token into a queued revoke (`sheets_revokes`, `intake_sheets_queue_revoke`, migration
  0033; the API never reads the token), which the exporter sends to Google's revoke endpoint
  with Drive's rules (follow-up 148): transient failures back off, a refusal or `max_failures`
  in a row ends it `failed` (the status says to remove the access by hand), and the token is
  deleted when it ends. The mirror of Drive's `skipped_shared`: while the tenant has a live
  Drive connection, which uses the same OAuth client, the revoke is skipped (Google's revoke
  may end that grant too). Connecting Sheets again first supersedes it
  (`intake_sheets_supersede_revokes`), or is a 409 while an exporter is sending it. The
  exporter reaches the token only through its claim (`intake_sheets_claim_revoke`).
- **Cells** are untrusted document text (CLAUDE.md §8): RAW input is never parsed as a formula
  by Sheets, and `guard_cell` (rule `sheet-cell-guard-v1`) also prefixes an apostrophe to any
  value starting with `=`, `+`, `-`, `@`, a tab, CR or LF (or their full-width forms), so a
  CSV or Excel export of the sheet doesn't run it either. A plain number with a sign, as a
  printed discount, is left as printed.

Threat model: docs/security/threat-model.md §9. Logs carry IDs and error classes only: never
a token, a cell value or a Google response body.
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import random
import re
import secrets
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Final, Literal
from urllib.parse import quote, urlencode
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import Row, Update, case, exists, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api import logs, observability
from intake_api.deliver import DeliverStage, build_event
from intake_api.documents import RunTenant, Tenant
from intake_api.drive import (
    SCOPE_FILE,
    BudgetSpent,
    CallbackLimiter,
    CallBudget,
    DriveConfigError,
    DriveError,
    DriveSettings,
    GoogleClient,
    NoCredentialsFolder,
    OAuthClient,
    ReconnectNeeded,
    TokenGrant,
    client_file_path,
    code_challenge,
    parse_oauth_client,
    parse_state,
)
from intake_api.queue import RetryPolicy
from intake_api.ratelimit import caller_scope, client_address
from intake_api.schema import (
    drive_outputs,
    sheet_exports,
    sheets_oauth_states,
    sheets_revokes,
    sheets_targets,
    sheets_tokens,
)
from intake_api.settings import Settings
from intake_api.stages import Document, StageJob, StageResult
from intake_api.tenancy import tenant_session
from intake_schemas.events import DocumentAcceptedEvent, event_json

log = logging.getLogger(__name__)
router = APIRouter(prefix="/integrations/google-sheets", tags=["integrations"])

SCOPE: Final = SCOPE_FILE
# Scopes a grant may carry besides `drive.file`: sign-in identity only. Anything else (all of
# Drive, all spreadsheets) is broader than the export needs, and the callback refuses it.
_IDENTITY_SCOPES: Final = frozenset(
    {
        "openid",
        "email",
        "profile",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
    }
)
CALLBACK_PATH: Final = "/integrations/google-sheets/callback"
CONNECT_PATH: Final = "/integrations/google-sheets/connect"
BINDING_COOKIE: Final = "intake_sheets_oauth"
SHEETS_API: Final = "https://sheets.googleapis.com/v4/spreadsheets"
DRIVE_FILES: Final = "https://www.googleapis.com/drive/v3/files"
SPREADSHEET_MIME: Final = "application/vnd.google-apps.spreadsheet"
# The private Drive app property that names the target a sheet was made for (key plus value is
# 43 bytes; Drive allows 124 per property).
APP_PROPERTY: Final = "intakeSheet"
TAB: Final = "Receipts"
ROW_KEY_PREFIX: Final = "intake:"
CELL_RULE: Final = "sheet-cell-guard-v1"
# A bound per cell, far above any receipt value (follow-up 89 bounds those at 64 and 256
# characters); Google's own per-cell limit is 50,000 characters (not re-read for this module).
MAX_CELL_CHARS: Final = 50_000
MAX_PENDING_STATES: Final = 10  # live authorizations per tenant at once; a first value
_SHEET_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,128}")
_ERROR_CLASS: Final = re.compile(r"[A-Za-z]{1,64}")
_MAX_RESPONSE: Final = 64 * 1024
_MAX_KEYS_RESPONSE: Final = 8 * 1024 * 1024
# The row a recorded append ended on, from the range Google answered (`Receipts!A12:Q14`).
_RANGE_END_ROW: Final = re.compile(
    r"!\$?[A-Z]{1,3}\$?(?P<first>[0-9]{1,7})(?::\$?[A-Z]{1,3}\$?(?P<last>[0-9]{1,7}))?$"
)
# Rows above the last recorded append that a retried batch's fallback key read covers too
# (follow-up 169; only when the whole column is over its cap): a person who deleted, cleared or
# sorted up to this many rows above it doesn't hide an applied append. A first value; each row
# is one key of about 50 bytes.
KEY_SCAN_MARGIN_ROWS: Final = 1000
_TRUNCATED: Final = "…[truncated]"

HEADER: Final = (
    "Intake row key",
    "Document ID",
    "Generation",
    "Accepted by",
    "Recorded at (UTC)",
    "Total",
    "Subtotal",
    "Tax",
    "Service charge",
    "Discount",
    "Cash",
    "Change",
    "Line items",
    "Items (JSON)",
    "Rules version",
    "Schema version",
    "Pipeline version",
)
_LAST_COLUMN: Final = chr(ord("A") + len(HEADER) - 1)


# -- configuration --------------------------------------------------------------------------


class SheetsSettings(BaseSettings):
    """Sheets export settings (INTAKE_SHEETS_*), read by the API and the exporter. Every number
    is a first value, not measured."""

    model_config = SettingsConfigDict(env_prefix="INTAKE_SHEETS_", extra="ignore")

    redirect_uri: str = f"http://127.0.0.1:8000{CALLBACK_PATH}"
    # The client JSON (the same Google client as Drive intake); default
    # `<the service's credentials folder>/google_oauth_client.json`.
    client_file: Path | None = None
    default_title: str = Field(default="Intake receipts", min_length=1, max_length=100)
    state_ttl_s: int = Field(default=600, ge=60, le=1800)
    timeout_s: float = Field(default=20.0, gt=0, le=60)
    tick_s: float = Field(default=30.0, gt=0, le=600)
    # A claimed target is due again after this long, so a crashed run is retried; a run's own
    # deadline stays below it.
    lease_s: int = Field(default=600, ge=120, le=3600)
    # Sheets allows 60 reads and 60 writes a minute per user per project (Google's usage-limits
    # page, 2026-12-26): 20 calls every 30 s stays under both.
    max_calls_per_run: int = Field(default=20, ge=6, le=1000)
    batch_rows: int = Field(default=50, ge=1, le=500)
    max_failures: int = Field(default=8, ge=1, le=100)
    backoff_base_s: float = Field(default=30.0, gt=0, le=3600)
    backoff_cap_s: float = Field(default=3600.0, gt=0, le=86_400)
    due_batch: int = Field(default=50, ge=1, le=1000)
    # Callback requests per client address per window, in this API process, as Drive's
    # (follow-ups 154, 167); 0 is off. First values, not measured.
    callback_limit: int = Field(default=20, ge=0, le=10_000)
    callback_window_s: int = Field(default=60, ge=1, le=3600)
    # The ADR 0025 amendment of 2026-12-29 (proposed; follow-up 163, its Sheets part), which
    # points to ADR 0024's of 2026-12-28: also count callbacks in Postgres across API processes
    # (`cb:sheets:...`, migration 0030) and group an IPv6 client by its /64. Off by default
    # until the maintainer accepts it: the accepted ADR counts per process, by the TCP peer,
    # before any database work.
    callback_shared: bool = False
    # Follow-up 168, the ADR 0025 amendment of 2026-12-30 (proposed, waiting for the maintainer):
    # disconnect queues a revoke of the grant at Google, which the exporter runs (skipped while
    # the tenant has a live Drive connection). Off by default: ADR 0025 as accepted deletes the
    # token at disconnect and does not revoke (the runbook says where to remove the access).
    # The exporter runs whatever revokes are queued, whatever its own value.
    revoke_on_disconnect: bool = False

    @property
    def run_deadline_s(self) -> float:
        return self.lease_s - 60.0

    def token_settings(self) -> DriveSettings:
        """What `drive.GoogleClient` needs for the token calls: the redirect URI the code was
        issued for and the timeout. Built without reading INTAKE_DRIVE_* (Drive's own)."""
        return DriveSettings.model_construct(
            redirect_uri=self.redirect_uri, timeout_s=self.timeout_s, client_file=self.client_file
        )


def load_oauth_client(settings: SheetsSettings, service: str) -> OAuthClient | None:
    """The OAuth client from the service's credentials folder (`api` for the callback,
    `deliver` for the exporter), or None when there is no file. It must list this export's
    redirect URI."""
    path = client_file_path(settings.token_settings(), service)
    if not path.is_file():
        return None
    return parse_oauth_client(path.read_bytes(), settings.redirect_uri)


@dataclass
class SheetsRuntime:
    """Settings, the OAuth client (None: not configured) and, in tests, a scripted transport."""

    settings: SheetsSettings
    oauth: OAuthClient | None
    transport: httpx.AsyncBaseTransport | None = None
    callbacks: CallbackLimiter = field(init=False)

    def __post_init__(self) -> None:
        self.callbacks = CallbackLimiter(
            self.settings.callback_limit,
            self.settings.callback_window_s,
            integration="sheets",
            shared=self.settings.callback_shared,
        )

    def http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self.transport,
            timeout=httpx.Timeout(self.settings.timeout_s),
            follow_redirects=False,
            trust_env=False,
            headers={"User-Agent": "intake-sheets-export"},
        )


def runtime(request: Request) -> SheetsRuntime:
    """Loaded on first use and kept on the app; a test sets `app.state.sheets` itself."""
    found = getattr(request.app.state, "sheets", None)
    if isinstance(found, SheetsRuntime):
        return found
    settings = SheetsSettings()
    try:
        oauth = load_oauth_client(settings, "api")
    except NoCredentialsFolder as exc:
        # Not configured, a normal state for a deployment without Sheets: no ERROR line
        # (follow-up 801; the exporter still exits 2 on it).
        log.info("google sheets: not configured (%s)", exc)
        oauth = None
    except DriveConfigError as exc:
        log.error("google sheets: %s", exc)
        oauth = None
    found = SheetsRuntime(settings, oauth)
    request.app.state.sheets = found
    return found


Runtime = Annotated[SheetsRuntime, Depends(runtime)]


# -- cells ------------------------------------------------------------------------------------

Cell = str | int

# OWASP's CSV-injection list (accessed 2026-12-26): = + - @, tab, CR, LF and the full-width
# forms some locales treat as formulas.
_FORMULA_START: Final = frozenset("=+-@\t\r\n\uff1d\uff0b\uff0d\uff20")
# Digits with separators and at most a leading sign: no spreadsheet reads that as a formula.
_PLAIN_NUMBER: Final = re.compile(r"[+-]?[0-9][0-9.,]*")


def guard_cell(value: str) -> str:
    """Rule `sheet-cell-guard-v1`: a value whose first character after spaces could start a
    formula gets a leading apostrophe; a plain signed number is left as printed. Bounded to
    `MAX_CELL_CHARS`."""
    head = value.lstrip(" ")
    if head and head[0] in _FORMULA_START and not _PLAIN_NUMBER.fullmatch(head):
        value = "'" + value
    if len(value) > MAX_CELL_CHARS:
        value = value[: MAX_CELL_CHARS - len(_TRUNCATED)] + _TRUNCATED
    return value


def row_key(document_id: UUID, generation: int) -> str:
    """The row's first cell and its idempotency key (migration 0021's ROW_KEY)."""
    return f"{ROW_KEY_PREFIX}{document_id.hex}:{generation}"


def _text(value: object) -> str:
    return "" if value is None else guard_cell(str(value))


def row_cells(event: dict[str, Any]) -> list[Cell]:
    """The row for one `document.accepted` event (`deliver.build_event`): the same receipt and
    provenance a webhook receives, in `HEADER` order. No filename, bytes or parsed text. The
    schema version is the one the row's own cells follow (`receipt_schema_version`), as the
    items cell does, not the one the receipt was extracted under (follow-up 983)."""
    data = event["data"]
    receipt = data["receipt"]
    provenance = data["provenance"]
    items = receipt.get("line_items") or []
    document_id = UUID(data["document_id"])
    generation = int(data["generation"])
    return [
        row_key(document_id, generation),
        str(document_id),
        generation,
        "review" if provenance.get("source") == "review" else "rules",
        _text(event.get("timestamp")),
        *(
            _text(receipt.get(name))
            for name in ("total", "subtotal", "tax", "service_charge", "discount", "cash", "change")
        ),
        len(items),
        guard_cell(json.dumps(items, ensure_ascii=False, separators=(",", ":"))),
        _text(provenance.get("rules_version")),
        _text(data.get("receipt_schema_version")),
        _text(provenance.get("pipeline_version")),
    ]


# -- the outbox, in the deliver stage -------------------------------------------------------


async def find_row(session: AsyncSession, target_id: UUID, doc: Document) -> Row[Any, Any] | None:
    """The target's `sheet_exports` row (`id`, `status`) of this document generation."""
    return (
        await session.execute(
            select(sheet_exports.c.id, sheet_exports.c.status).where(
                sheet_exports.c.target_id == target_id,
                sheet_exports.c.document_id == doc.id,
                sheet_exports.c.generation == doc.generation,
            )
        )
    ).one_or_none()


async def add_row(
    session: AsyncSession, target_id: UUID, doc: Document, event: DocumentAcceptedEvent
) -> bool:
    """The one writer of new `sheet_exports` rows, for the deliver stage and a push alike
    (follow-up 966): a `pending` row with the event's cells. False when the generation has its
    row already (a concurrent writer), which is left as it is."""
    result = await session.execute(
        insert(sheet_exports)
        .values(
            tenant_id=doc.tenant_id,
            target_id=target_id,
            document_id=doc.id,
            generation=doc.generation,
            row_key=row_key(doc.id, doc.generation),
            cells=row_cells(json.loads(event_json(event))),
        )
        .on_conflict_do_nothing(index_elements=["target_id", "document_id", "generation"])
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


async def rearm_dead_row(session: AsyncSession, target_id: UUID, row_id: UUID) -> None:
    """A push of a `dead` row (its dead letter): `pending` again, and the target's back-off cut
    short, so the exporter takes it on its next tick (follow-up 960). The failure count stays,
    so a target still failing backs off further; one that needs a reconnect or has `failed`
    holds the row until the person acts (ADR 0025), and one an exporter is running is left to
    it. Each dead row wakes the target once, so pushing one row again and again can't defeat the
    back-off; pushing several dead rows can cut it short once each, which the kept failure count
    bounds: the target ends `failed` sooner. The target is written first, the order `_rearm`
    locks in."""
    await session.execute(
        update(sheets_targets)
        .where(
            sheets_targets.c.id == target_id,
            sheets_targets.c.status.in_(["creating", "active"]),
            sheets_targets.c.run_lease.is_(None),
            sheets_targets.c.next_run_at > func.now(),
        )
        .values(next_run_at=func.now(), updated_at=func.now())
    )
    await session.execute(
        update(sheet_exports)
        .where(sheet_exports.c.id == row_id, sheet_exports.c.status == "dead")
        .values(status="pending", updated_at=func.now())
    )


async def write_outbox(sessions: async_sessionmaker[AsyncSession], doc: Document) -> bool:
    """The export row of this accepted generation, when the tenant has a sheet target; written
    once (a second deliver run finds it). True when this call wrote it."""
    if doc.is_public_sample:
        return False
    async with tenant_session(sessions, doc.tenant_id) as session, session.begin():
        target_id: UUID | None = (
            await session.execute(select(sheets_targets.c.id))
        ).scalar_one_or_none()
        if target_id is None:
            return False
        if await find_row(session, target_id, doc) is not None:
            return False
        written = await add_row(session, target_id, doc, await build_event(session, doc))
    if written:
        log.info("sheet export queued (target %s)", target_id, extra={"document_id": str(doc.id)})
    return written


@dataclass(frozen=True)
class DeliverStageWithSheets(DeliverStage):
    """The deliver stage (ADR 0018) plus the Sheets outbox write: the export row is written
    first, so a webhook failure never holds the sheet back, and a failed write (a database
    error) fails the run before any webhook is sent."""

    async def __call__(self, job: StageJob) -> StageResult:
        await write_outbox(self.sessions, job.document)
        return await super().__call__(job)


# -- Google calls -----------------------------------------------------------------------------


class SheetsError(DriveError):
    """A Sheets or Drive call failed: a letters-only class and whether a retry can help."""

    def __init__(
        self, error_class: str, *, transient: bool, status_code: int | None = None
    ) -> None:
        super().__init__(error_class, transient=transient)
        self.status_code = status_code


class SheetsDeadLetter(Exception):
    """Reported to Sentry when a target's export stops (`failed`); the error class only."""

    def __init__(self, error_class: str) -> None:
        super().__init__(error_class)
        self.error_class = error_class


_RATE_REASONS: Final = frozenset(
    {"rateLimitExceeded", "userRateLimitExceeded", "RATE_LIMIT_EXCEEDED", "RESOURCE_EXHAUSTED"}
)


def _reasons(body: Any) -> set[str]:
    error = body.get("error") if isinstance(body, dict) else None
    found: set[str] = set()
    if not isinstance(error, dict):
        return found
    if isinstance(error.get("status"), str):
        found.add(error["status"])
    for key in ("errors", "details"):
        items = error.get(key)
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and isinstance(item.get("reason"), str):
                found.add(item["reason"])
    return found


def google_error(status_code: int, body: Any, *, missing: str) -> SheetsError:
    """The class of a refused Sheets or Drive call, from its status and Google's reason codes."""
    if status_code == 429 or (status_code == 403 and _reasons(body) & _RATE_REASONS):
        return SheetsError("SheetsRateLimited", transient=True, status_code=status_code)
    if status_code == 401:
        return SheetsError("SheetsUnauthorized", transient=True, status_code=status_code)
    if status_code == 403:
        return SheetsError("SheetsForbidden", transient=False, status_code=status_code)
    if status_code == 404:
        return SheetsError(missing, transient=False, status_code=status_code)
    if status_code >= 500:
        return SheetsError("SheetsUnavailable", transient=True, status_code=status_code)
    return SheetsError("SheetsRequestRefused", transient=False, status_code=status_code)


async def _read_capped(response: httpx.Response, cap: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > cap:
            raise SheetsError("GoogleResponseTooLarge", transient=True)
        chunks.append(chunk)
    return b"".join(chunks)


def _json(body: bytes) -> Any:
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None


def _range(a1: str) -> str:
    return quote(a1, safe="!:")


def range_end_row(a1: str | None) -> int | None:
    """The last row of an A1 range Google answered for an append (`Receipts!A12:Q14` is 14);
    None for no range or one of another shape."""
    if a1 is None:
        return None
    match = _RANGE_END_ROW.search(a1)
    if match is None:
        return None
    return int(match.group("last") or match.group("first"))


def key_range(after_row: int | None) -> str:
    """The key column a retried batch reads: the whole column (`after_row` None), or for the
    fallback of follow-up 169 from `KEY_SCAN_MARGIN_ROWS` above the end of the last append
    recorded before the batch, never above row 2 (row 1 is the header)."""
    if after_row is None:
        return f"{TAB}!A:A"
    return f"{TAB}!A{max(2, after_row + 1 - KEY_SCAN_MARGIN_ROWS)}:A"


@dataclass
class SheetsClient:
    """The Drive and Sheets calls the exporter makes with one access token; each is bounded by
    the HTTP client's timeout and counted against the run's budget."""

    http: httpx.AsyncClient
    access_token: str
    budget: CallBudget

    async def _call(
        self,
        method: str,
        url: str,
        *,
        missing: str,
        params: dict[str, str] | None = None,
        body: Any = None,
        cap: int = _MAX_RESPONSE,
    ) -> dict[str, Any]:
        self.budget.take()
        headers = {"Authorization": f"Bearer {self.access_token}"}
        async with self.http.stream(
            method, url, params=params, json=body, headers=headers
        ) as response:
            raw = await _read_capped(response, cap)
        if response.status_code != 200:
            raise google_error(response.status_code, _json(raw), missing=missing)
        parsed = _json(raw)
        if not isinstance(parsed, dict):
            raise SheetsError("GoogleResponseInvalid", transient=True)
        return parsed

    @staticmethod
    def _sheet_id(value: object) -> str:
        if not isinstance(value, str) or not _SHEET_ID.fullmatch(value):
            raise SheetsError("GoogleResponseInvalid", transient=True)
        return value

    async def find_sheet(self, create_key: UUID) -> str | None:
        """The sheet an earlier create made for this target (its private app property), if any:
        a create that timed out may still have happened."""
        query = (
            f"appProperties has {{ key='{APP_PROPERTY}' and value='{create_key.hex}' }}"
            " and trashed = false"
        )
        params = {"q": query, "fields": "files(id)", "pageSize": "10", "spaces": "drive"}
        found = await self._call("GET", DRIVE_FILES, missing="DriveNotFound", params=params)
        files = found.get("files")
        if not isinstance(files, list) or not files or not isinstance(files[0], dict):
            return None
        return self._sheet_id(files[0].get("id"))

    async def create_sheet(self, title: str, create_key: UUID) -> str:
        created = await self._call(
            "POST",
            DRIVE_FILES,
            missing="DriveNotFound",
            params={"fields": "id"},
            body={
                "name": title,
                "mimeType": SPREADSHEET_MIME,
                "appProperties": {APP_PROPERTY: create_key.hex},
            },
        )
        return self._sheet_id(created.get("id"))

    async def prepare_tab(self, spreadsheet_id: str) -> None:
        """Name the first tab `Receipts` (unless one is), freeze its first row and write the
        header there. Each part sets a fixed value, so a repeat changes nothing."""
        url = f"{SHEETS_API}/{spreadsheet_id}"
        found = await self._call(
            "GET",
            url,
            missing="SheetNotFound",
            params={"fields": "sheets.properties(sheetId,title)"},
        )
        tabs = [
            s["properties"]
            for s in found.get("sheets") or []
            if isinstance(s, dict) and isinstance(s.get("properties"), dict)
        ]
        if not tabs:
            raise SheetsError("GoogleResponseInvalid", transient=True)
        tab = next((t for t in tabs if t.get("title") == TAB), tabs[0])
        sheet_id = tab.get("sheetId")
        if not isinstance(sheet_id, int):
            raise SheetsError("GoogleResponseInvalid", transient=True)
        header = [{"userEnteredValue": {"stringValue": h}} for h in HEADER]
        requests = [
            {
                "updateSheetProperties": {
                    "properties": {
                        "sheetId": sheet_id,
                        "title": TAB,
                        "gridProperties": {"frozenRowCount": 1},
                    },
                    "fields": "title,gridProperties.frozenRowCount",
                }
            },
            {
                "updateCells": {
                    "start": {"sheetId": sheet_id, "rowIndex": 0, "columnIndex": 0},
                    "rows": [{"values": header}],
                    "fields": "userEnteredValue",
                }
            },
        ]
        await self._call(
            "POST", f"{url}:batchUpdate", missing="SheetNotFound", body={"requests": requests}
        )

    async def keys_in_sheet(self, spreadsheet_id: str, after_row: int | None = None) -> set[str]:
        """The row keys in the tab's first column, from `key_range(after_row)` down."""
        found = await self._call(
            "GET",
            f"{SHEETS_API}/{spreadsheet_id}/values/{_range(key_range(after_row))}",
            missing="SheetNotFound",
            params={"majorDimension": "COLUMNS", "valueRenderOption": "UNFORMATTED_VALUE"},
            cap=_MAX_KEYS_RESPONSE,
        )
        columns = found.get("values") or []
        column = columns[0] if isinstance(columns, list) and columns else []
        if not isinstance(column, list):
            return set()
        return {v for v in column if isinstance(v, str) and v.startswith(ROW_KEY_PREFIX)}

    async def append(self, spreadsheet_id: str, rows: list[list[Cell]]) -> str | None:
        """Append the rows after the tab's table, as RAW values (never parsed as formulas).
        Returns the range Google says it wrote."""
        a1 = f"{TAB}!A1:{_LAST_COLUMN}1"
        result = await self._call(
            "POST",
            f"{SHEETS_API}/{spreadsheet_id}/values/{_range(a1)}:append",
            missing="SheetNotFound",
            params={
                "valueInputOption": "RAW",
                "insertDataOption": "INSERT_ROWS",
                "includeValuesInResponse": "false",
            },
            body={"range": a1, "majorDimension": "ROWS", "values": rows},
        )
        updates = result.get("updates")
        written = updates.get("updatedRange") if isinstance(updates, dict) else None
        return written[:256] if isinstance(written, str) else None


# -- the API --------------------------------------------------------------------------------

TargetStatus = Literal["creating", "active", "reconnect_needed", "failed"]


class TargetOut(BaseModel):
    id: UUID
    status: TargetStatus
    spreadsheet_id: str | None
    sheet_title: str
    header_written: bool
    consecutive_failures: int
    last_error_class: str | None
    rows_exported: int
    next_run_at: datetime
    last_run_at: datetime | None
    last_success_at: datetime | None
    created_at: datetime


SheetsRevokeStatus = Literal["pending", "revoked", "failed", "superseded", "skipped_shared"]


class RevokeOut(BaseModel):
    """A disconnect's queued revoke at Google (follow-up 168); never its token."""

    id: UUID
    status: SheetsRevokeStatus
    last_error_class: str | None
    created_at: datetime
    finished_at: datetime | None


_REVOKE_COLUMNS = [sheets_revokes.c[name] for name in RevokeOut.model_fields]


class ExportCounts(BaseModel):
    pending: int = 0
    exported: int = 0
    dead: int = 0


class SheetsStatus(BaseModel):
    configured: bool  # the API has a usable OAuth client file
    scope: str
    target: TargetOut | None
    spreadsheet_url: str | None
    exports: ExportCounts | None
    # What the person should do next, in words; null when nothing is needed.
    action: str | None
    # The tenant's latest queued revoke at Google, if a disconnect queued one (follow-up 168).
    revoke: RevokeOut | None = None


class ConnectOut(BaseModel):
    authorization_url: str
    expires_at: datetime


class SheetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=100)


_TARGET_COLUMNS = [sheets_targets.c[name] for name in TargetOut.model_fields]


def _clean_title(title: str | None, settings: SheetsSettings) -> str:
    """A sheet title: printable, trimmed, bounded; the default when none is left."""
    cleaned = "".join(c for c in (title or "") if c.isprintable()).strip()[:100]
    return cleaned or settings.default_title


def _action(
    configured: bool,
    target: TargetOut | None,
    counts: ExportCounts | None,
    revoke: RevokeOut | None = None,
) -> str | None:
    if not configured:
        return "configure the OAuth client (docs/runbooks/google-sheets.md)"
    if target is None and revoke is not None and revoke.status == "failed":
        return (
            f"Google access was not revoked ({revoke.last_error_class}): remove this app at"
            " https://myaccount.google.com/connections, or connect a Google account again"
        )
    if target is None and revoke is not None and revoke.status == "skipped_shared":
        return (
            "Google access was not revoked: Google Drive intake uses the same app access. The"
            " Sheets token was deleted; to remove the access, disconnect Drive too, then remove"
            " this app at https://myaccount.google.com/connections"
        )
    if target is None:
        return "connect a Google account"
    if target.status == "reconnect_needed":
        return "Google refused the stored access: connect again"
    if target.status == "failed":
        if target.last_error_class in ("SheetNotFound", "SheetsForbidden"):
            return "the sheet is gone or the app lost access to it: set up a new sheet"
        return f"export stopped ({target.last_error_class}): fix it, then retry"
    if counts is not None and counts.dead:
        return f"{counts.dead} row(s) were not exported: retry"
    return None


async def _target(session: AsyncSession, *, lock: bool = False) -> TargetOut | None:
    query = select(*_TARGET_COLUMNS)
    if lock:
        query = query.with_for_update()
    row = (await session.execute(query)).one_or_none()
    return None if row is None else TargetOut.model_validate(row._asdict())


async def _latest_revoke(session: AsyncSession) -> RevokeOut | None:
    row = (
        await session.execute(
            select(*_REVOKE_COLUMNS)
            .order_by(sheets_revokes.c.created_at.desc(), sheets_revokes.c.id.desc())
            .limit(1)
        )
    ).one_or_none()
    return None if row is None else RevokeOut.model_validate(row._asdict())


async def _counts(session: AsyncSession) -> ExportCounts:
    rows = await session.execute(
        select(sheet_exports.c.status, func.count()).group_by(sheet_exports.c.status)
    )
    return ExportCounts(**{s: int(n) for s, n in rows})


def _status_out(
    sheets: SheetsRuntime,
    target: TargetOut | None,
    counts: ExportCounts | None,
    revoke: RevokeOut | None = None,
) -> SheetsStatus:
    configured = sheets.oauth is not None
    url = None
    if target is not None and target.spreadsheet_id is not None:
        url = f"https://docs.google.com/spreadsheets/d/{target.spreadsheet_id}/edit"
    return SheetsStatus(
        configured=configured,
        scope=SCOPE,
        target=target,
        spreadsheet_url=url,
        exports=counts,
        action=_action(configured, target, counts, revoke),
        revoke=revoke,
    )


def _db_unavailable(exc: DBAPIError, action: str) -> HTTPException:
    log.warning("google sheets %s: database error: %s", action, type(exc.orig).__name__)
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "database unavailable, retry later")


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _b64_verifier() -> str:
    return secrets.token_urlsafe(64)  # 86 unreserved characters (RFC 7636: 43 to 128)


async def _status_now(request: Request, tenant_id: UUID, sheets: SheetsRuntime) -> SheetsStatus:
    async with tenant_session(request.app.state.sessions, tenant_id) as session:
        target = await _target(session)
        counts = await _counts(session)
        revoke = await _latest_revoke(session)
    return _status_out(sheets, target, counts, revoke)


@router.get("")
async def sheets_status(request: Request, tenant_id: Tenant, sheets: Runtime) -> SheetsStatus:
    """The tenant's sheet target, its export counts, and what to do next."""
    try:
        return await _status_now(request, tenant_id, sheets)
    except DBAPIError as exc:
        raise _db_unavailable(exc, "status") from exc


async def _start(
    request: Request, response: Response, tenant_id: UUID, sheets: SheetsRuntime, title: str
) -> ConnectOut:
    if sheets.oauth is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Google Sheets is not configured (docs/runbooks/google-sheets.md)",
        )
    settings: Settings = request.app.state.settings
    state = f"{tenant_id.hex}.{secrets.token_urlsafe(32)}"
    binding = secrets.token_urlsafe(32)
    verifier = _b64_verifier()
    ttl = sheets.settings.state_ttl_s
    try:
        async with (
            tenant_session(request.app.state.sessions, tenant_id) as session,
            session.begin(),
        ):
            await session.execute(
                sheets_oauth_states.delete().where(
                    (sheets_oauth_states.c.expires_at < func.now())
                    | sheets_oauth_states.c.used_at.is_not(None)
                )
            )
            pending = (
                await session.execute(select(func.count()).select_from(sheets_oauth_states))
            ).scalar_one()
            if pending >= MAX_PENDING_STATES:
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    "too many connections started at once; finish one or wait",
                    headers={"Retry-After": str(ttl)},
                )
            expires_at = (
                await session.execute(
                    insert(sheets_oauth_states)
                    .values(
                        tenant_id=tenant_id,
                        state_hash=_digest(state),
                        binding_hash=_digest(binding),
                        code_verifier=verifier,
                        caller=caller_scope(request),
                        sheet_title=title,
                        expires_at=func.now() + timedelta(seconds=ttl),
                    )
                    .returning(sheets_oauth_states.c.expires_at)
                )
            ).scalar_one()
    except DBAPIError as exc:
        raise _db_unavailable(exc, "connect") from exc
    query = urlencode(
        {
            "client_id": sheets.oauth.client_id,
            "redirect_uri": sheets.settings.redirect_uri,
            "response_type": "code",
            # drive.file alone, and no `include_granted_scopes`: this token must not carry the
            # Drive intake's broader grant (ADR 0025).
            "scope": SCOPE,
            "access_type": "offline",  # a refresh token, for the exporter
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
    log.info("google sheets: authorization started")
    return ConnectOut(authorization_url=f"{sheets.oauth.auth_uri}?{query}", expires_at=expires_at)


@router.post("/connect")
async def connect(
    request: Request,
    response: Response,
    tenant_id: RunTenant,
    sheets: Runtime,
    body: SheetIn | None = None,
) -> ConnectOut:
    """Start connecting a Google account for the export: the URL to open, in this same browser.
    `title` names the sheet the exporter creates (a reconnect keeps the existing sheet)."""
    title = _clean_title(body.title if body else None, sheets.settings)
    return await _start(request, response, tenant_id, sheets, title)


@router.get("/connect", status_code=status.HTTP_303_SEE_OTHER, response_class=RedirectResponse)
async def connect_redirect(request: Request, tenant_id: RunTenant, sheets: Runtime) -> Response:
    """The same, for a browser: a 303 to Google's consent page."""
    redirect = RedirectResponse("about:blank", status_code=status.HTTP_303_SEE_OTHER)
    title = _clean_title(None, sheets.settings)
    out = await _start(request, redirect, tenant_id, sheets, title)
    redirect.headers["location"] = out.authorization_url
    return redirect


def _refused(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_400_BAD_REQUEST, detail)


def _rate_limited(wait: int) -> HTTPException:
    log.info("google sheets callback refused: rate limit")
    return HTTPException(
        status.HTTP_429_TOO_MANY_REQUESTS,
        f"too many callback requests; retry after {wait} s",
        headers={"Retry-After": str(wait)},
    )


def grant_refusal(scopes: set[str]) -> str | None:
    """Why a grant can't be stored, or None: it must carry `drive.file` and nothing broader."""
    if SCOPE not in scopes:
        return "access to the app's own files was not granted; connect again and allow it"
    broader = scopes - _IDENTITY_SCOPES - {SCOPE}
    if broader:
        return (
            "Google granted more than this export needs (it asks for drive.file only); remove"
            " the app's access in your Google account and connect again"
        )
    return None


@router.get("/callback")
async def callback(
    request: Request,
    sheets: Runtime,
    state: Annotated[str, Query(max_length=200)] = "",
    code: Annotated[str | None, Query(max_length=2048)] = None,
    error: Annotated[str | None, Query(max_length=200)] = None,
) -> Response:
    """Google's redirect back. Authenticated by the state and the binding cookie, not by a
    session (the session cookie is SameSite=Strict, which a cross-site redirect doesn't send).
    Counted per client address first, before any database work (follow-up 167); with
    `callback_shared` on, also across API processes once the binding cookie is present
    (follow-up 163, the proposed ADR 0025 amendment)."""
    client = client_address(request)
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    wait = sheets.callbacks.check(client)
    if wait is not None:
        raise _rate_limited(wait)
    if sheets.oauth is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Google Sheets is not configured")
    tenant_id = parse_state(state)
    if tenant_id is None:
        raise _refused("unknown or malformed state; connect again")
    logs.bind(tenant_id=tenant_id)
    binding = request.cookies.get(BINDING_COOKIE)
    if binding is None:
        raise _refused("this browser did not start the connection; connect again from it")
    # Counted across API processes before the state is looked up (follow-up 163; proposed ADR
    # 0025 amendment, off by default). After the cookie's presence check, so a callback refused
    # on that costs no database work.
    wait = await sheets.callbacks.check_shared(sessions, tenant_id, client)
    if wait is not None:
        raise _rate_limited(wait)
    try:
        async with tenant_session(sessions, tenant_id) as session, session.begin():
            # Used first, whatever follows: a state works once, even when the rest fails.
            row = (
                await session.execute(
                    update(sheets_oauth_states)
                    .where(
                        sheets_oauth_states.c.state_hash == _digest(state),
                        sheets_oauth_states.c.used_at.is_(None),
                    )
                    .values(used_at=func.now())
                    .returning(
                        sheets_oauth_states.c.binding_hash,
                        sheets_oauth_states.c.code_verifier,
                        sheets_oauth_states.c.caller,
                        sheets_oauth_states.c.sheet_title,
                        (sheets_oauth_states.c.expires_at > func.now()).label("live"),
                    )
                )
            ).one_or_none()
    except DBAPIError as exc:
        raise _db_unavailable(exc, "callback") from exc
    if row is None:
        raise _refused("unknown or already used state; connect again")
    if not hmac.compare_digest(bytes(row.binding_hash), _digest(binding)):
        log.warning("google sheets callback refused: binding mismatch")
        raise _refused("this browser did not start the connection; connect again from it")
    if not row.live:
        raise _refused("the connection attempt expired; connect again")
    if error is not None:
        reason = error if re.fullmatch(r"[a-z_]{1,64}", error) else "error"
        raise _refused(f"Google returned {reason}; nothing was connected")
    if not code:
        raise _refused("no authorization code; connect again")

    async with sheets.http() as http:
        google = GoogleClient(sheets.oauth, sheets.settings.token_settings(), http)
        try:
            grant = await google.exchange_code(code, row.code_verifier)
        except ReconnectNeeded:
            raise _refused("Google refused the authorization code; connect again") from None
        except DriveError as exc:
            log.warning("google sheets callback: code exchange failed: %s", exc.error_class)
            raise HTTPException(
                503 if exc.transient else 502, "the code exchange with Google failed; connect again"
            ) from None
        except httpx.HTTPError as exc:
            log.warning("google sheets callback: code exchange failed: %s", type(exc).__name__)
            raise HTTPException(503, "Google unreachable; connect again") from None
    refusal = grant_refusal(grant.scopes())
    if refusal is not None:
        log.warning("google sheets callback refused: the grant's scopes")
        raise _refused(refusal)
    if grant.refresh_token is None:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            "Google returned no refresh token; remove the app's access in your Google account"
            " and connect again",
        )
    target = await _save_target(sessions, tenant_id, row.caller, row.sheet_title, grant)
    log.info("google sheets: connected (target %s)", target.id)
    counts: ExportCounts | None = None  # unknown: the target is saved, so this is still a 200
    try:
        async with tenant_session(sessions, tenant_id) as session:
            counts = await _counts(session)
    except DBAPIError as exc:
        log.warning("google sheets callback: counts not read: %s", type(exc.orig).__name__)
    out = _status_out(sheets, target, counts)
    response = Response(out.model_dump_json(), media_type="application/json")
    response.delete_cookie(BINDING_COOKIE, path=CALLBACK_PATH)
    return response


async def _save_target(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: UUID,
    caller: str,
    title: str,
    grant: TokenGrant,
) -> TargetOut:
    """The tenant's target, re-armed (its sheet kept), or a new one; and the new refresh token,
    inserted where the API can never read it back. A run in flight keeps its lease and its
    `next_run_at` (it ends as it would have; the next run uses the new token): clearing them
    would let a second exporter claim the target and append the same rows again."""
    token = grant.refresh_token
    if token is None:  # the callback checked
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "no refresh token")
    try:
        async with tenant_session(sessions, tenant_id) as session, session.begin():
            existing = await _target(session, lock=True)
            await _supersede_revokes(session)
            values: dict[str, Any] = {
                "connected_by": caller,
                "consecutive_failures": 0,
                "last_error_class": None,
                "next_run_at": func.now(),
                "run_lease": None,
                "updated_at": func.now(),
            }
            if existing is None:
                target_id = (
                    await session.execute(
                        insert(sheets_targets)
                        .values(tenant_id=tenant_id, sheet_title=title, **values)
                        .returning(sheets_targets.c.id)
                    )
                ).scalar_one()
            else:
                target_id = existing.id
                ready = existing.spreadsheet_id is not None and existing.header_written
                busy = _run_in_flight()
                values |= {
                    "next_run_at": case((busy, sheets_targets.c.next_run_at), else_=func.now()),
                    "run_lease": case((busy, sheets_targets.c.run_lease), else_=None),
                }
                await session.execute(
                    update(sheets_targets)
                    .where(sheets_targets.c.id == target_id)
                    .values(status="active" if ready else "creating", **values)
                )
            # The ID is made here, so the insert needs no RETURNING: `api` can't read tokens.
            await session.execute(
                insert(sheets_tokens).values(
                    id=uuid4(),
                    tenant_id=tenant_id,
                    target_id=target_id,
                    refresh_token=token.get_secret_value(),
                )
            )
            # A Drive output waiting for this reconnect (it shares the grant; ADR 0026) runs on
            # the exporter's next tick instead of at the end of its back-off.
            await session.execute(
                update(drive_outputs)
                .where(
                    drive_outputs.c.status != "failed",
                    drive_outputs.c.last_error_class == "InvalidGrant",
                )
                .values(next_run_at=func.now(), updated_at=func.now())
            )
            saved = await _target(session)
    except IntegrityError as exc:  # two callbacks for one tenant at once
        raise HTTPException(status.HTTP_409_CONFLICT, "connected twice at once; retry") from exc
    except DBAPIError as exc:
        raise _db_unavailable(exc, "callback") from exc
    if saved is None:  # the transaction above committed one
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "target not saved")
    return saved


_SUPERSEDE_REVOKES = text("SELECT superseded, in_flight FROM intake_sheets_supersede_revokes()")


async def _supersede_revokes(session: AsyncSession) -> None:
    """A revoke an earlier disconnect queued (follow-up 168) would end this new grant too (the
    same OAuth client, likely the same account), as Drive's reconnect supersedes its own: it is
    `superseded` and its token cleared, through `intake_sheets_supersede_revokes` (the API has
    no write on `sheets_revokes`). One an exporter holds a live lease on may be at Google right
    now, so it is left alone and the reconnect is a 409 (the transaction rolls back, nothing of
    the new grant is kept): connecting again once the revoke has ended works. A revoke already
    sent can't be called back; the new grant's first run then sets `reconnect_needed`."""
    row = (await session.execute(_SUPERSEDE_REVOKES)).one()
    if row.superseded:
        log.info("google sheets: %d queued revoke(s) superseded by a reconnect", row.superseded)
    if row.in_flight:
        log.warning("google sheets: reconnect refused, a queued revoke is being sent")
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "a revoke of the earlier grant is in progress; connect again shortly",
        )


def _run_in_flight() -> Any:
    """An exporter holds the target's lease and it has not lapsed (a crashed run's lease lapses
    when `next_run_at` passes, as `_claim` sets it)."""
    return sheets_targets.c.run_lease.is_not(None) & (sheets_targets.c.next_run_at > func.now())


async def _rearm(
    request: Request, tenant_id: UUID, sheets: SheetsRuntime, *, new_sheet: str | None
) -> SheetsStatus:
    """Re-arm the target (and its dead rows); with `new_sheet`, forget the current sheet so the
    exporter creates a new one with that title. A 409 while a run is in flight: clearing its
    lease would let a second exporter claim the target and append rows the first one is
    still sending."""
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            async with session.begin():
                current = await _target(session, lock=True)
                if current is None:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "no Google Sheets target")
                if current.status == "reconnect_needed":
                    raise HTTPException(status.HTTP_409_CONFLICT, "connect again first")
                busy = (
                    await session.execute(
                        select(_run_in_flight()).where(sheets_targets.c.id == current.id)
                    )
                ).scalar_one()
                if busy:
                    raise HTTPException(
                        status.HTTP_409_CONFLICT, "an export run is in progress; retry when it ends"
                    )
                values: dict[str, Any] = {
                    "consecutive_failures": 0,
                    "last_error_class": None,
                    "next_run_at": func.now(),
                    "run_lease": None,
                    "updated_at": func.now(),
                }
                if new_sheet is not None:
                    values |= {
                        "status": "creating",
                        "spreadsheet_id": None,
                        "header_written": False,
                        "create_key": uuid4(),
                        "sheet_title": new_sheet,
                    }
                else:
                    ready = current.spreadsheet_id is not None and current.header_written
                    values["status"] = "active" if ready else "creating"
                await session.execute(
                    update(sheets_targets).where(sheets_targets.c.id == current.id).values(**values)
                )
                # `api` can't write `sheet_exports`: a definer sets dead rows pending
                # (follow-up 968).
                await session.execute(
                    text("SELECT intake_rearm_sheet_exports(:id)"), {"id": current.id}
                )
            target = await _target(session)
            counts = await _counts(session)
    except DBAPIError as exc:
        raise _db_unavailable(exc, "rearm") from exc
    return _status_out(sheets, target, counts)


@router.post("/sheet")
async def new_sheet(
    request: Request, tenant_id: RunTenant, sheets: Runtime, body: SheetIn | None = None
) -> SheetsStatus:
    """Set up a new sheet: the exporter creates it on its next run and sends every row not yet
    exported there (rows already in the old sheet stay there). For a sheet that was deleted or
    that the app lost access to, or to start a fresh one."""
    title = _clean_title(body.title if body else None, sheets.settings)
    return await _rearm(request, tenant_id, sheets, new_sheet=title)


@router.post("/retry")
async def retry(request: Request, tenant_id: RunTenant, sheets: Runtime) -> SheetsStatus:
    """Run again now: a failed target (the dead letter) is re-armed with its failures cleared,
    and dead rows are pending again. A target that needs reconnecting is a 409."""
    return await _rearm(request, tenant_id, sheets, new_sheet=None)


_QUEUE_REVOKE = text("SELECT target_id, revoke_id FROM intake_sheets_queue_revoke()")
_CLAIM_REVOKE = text("SELECT lease, token, failures FROM intake_sheets_claim_revoke(:id, :lease_s)")


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect(request: Request, tenant_id: RunTenant, sheets: Runtime) -> Response:
    """Stop exporting: the target, its refresh tokens and its export log are deleted. The sheet
    stays in the Google account. The grant at Google is not revoked by this call; with
    `revoke_on_disconnect` (follow-up 168, proposed, off by default) a revoke is queued for the
    exporter, with no Google call in the request. Otherwise docs/runbooks/google-sheets.md says
    where to remove it."""
    queued = False
    try:
        async with (
            tenant_session(request.app.state.sessions, tenant_id) as session,
            session.begin(),
        ):
            if sheets.settings.revoke_on_disconnect:
                row = (await session.execute(_QUEUE_REVOKE)).one_or_none()
                deleted = None if row is None else row.target_id
                queued = row is not None and row.revoke_id is not None
            else:
                deleted = (
                    await session.execute(sheets_targets.delete().returning(sheets_targets.c.id))
                ).scalar_one_or_none()
    except DBAPIError as exc:
        raise _db_unavailable(exc, "disconnect") from exc
    if deleted is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no Google Sheets target")
    log.info(
        "google sheets: disconnected (target %s)%s",
        deleted,
        "; revoke at Google queued" if queued else "",
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# -- the exporter ---------------------------------------------------------------------------

RunOutcome = Literal["not_due", "ok", "partial", "retrying", "failed", "reconnect_needed"]


@dataclass
class RunReport:
    outcome: RunOutcome = "ok"
    exported: int = 0  # appended by this run
    found: int = 0  # already in the sheet from an earlier attempt: marked, not appended
    created_sheet: bool = False
    error_class: str | None = None
    calls: int = 0
    in_flight: list[UUID] = field(default_factory=list)


RevokeOutcome = Literal["not_due", "revoked", "revoke_retrying", "revoke_failed", "revoke_skipped"]


@dataclass
class RevokeReport:
    outcome: RevokeOutcome = "revoked"
    error_class: str | None = None
    calls: int = 0


@dataclass(frozen=True)
class _Claim:
    lease: UUID
    status: str
    spreadsheet_id: str | None
    header_written: bool
    create_key: UUID
    sheet_title: str
    failures: int
    token_id: UUID | None
    refresh_token: str


@dataclass(frozen=True)
class _Row:
    id: UUID
    row_key: str
    cells: list[Cell]
    attempts: int
    created_at: datetime


@dataclass
class Exporter:
    """Runs one target at a time; shared by the loop and the tests. `sessions` connect as
    `deliver`."""

    sessions: async_sessionmaker[AsyncSession]
    sheets: SheetsRuntime
    http: httpx.AsyncClient
    rng: random.Random = field(default_factory=random.Random)

    @property
    def settings(self) -> SheetsSettings:
        return self.sheets.settings

    async def due(self) -> list[tuple[UUID, UUID]]:
        async with self.sessions() as session:
            rows = await session.execute(
                text("SELECT tenant_id, target_id FROM intake_sheets_due(:limit)"),
                {"limit": self.settings.due_batch},
            )
            return [(r.tenant_id, r.target_id) for r in rows]

    async def run_due(self) -> list[RunReport]:
        return [await self.run(t, target) for t, target in await self.due()]

    # -- queued revokes (follow-up 168) ----------------------------------------------------

    async def revokes_due(self) -> list[tuple[UUID, UUID]]:
        async with self.sessions() as session:
            rows = await session.execute(
                text("SELECT tenant_id, revoke_id FROM intake_sheets_revokes_due(:limit)"),
                {"limit": self.settings.due_batch},
            )
            return [(r.tenant_id, r.revoke_id) for r in rows]

    async def revoke_due(self) -> list[RevokeReport]:
        return [await self.revoke(t, revoke_id) for t, revoke_id in await self.revokes_due()]

    async def revoke(self, tenant_id: UUID, revoke_id: UUID) -> RevokeReport:
        """Revoke a disconnected target's grant at Google, then delete its token, with Drive's
        rules (`drive.Poller._revoke`): transient failures back off with full jitter; a refusal,
        or `max_failures` in a row, ends it `failed` (the token is deleted anyway, and the status
        tells the person to remove the access by hand). While the tenant has a live Drive
        connection, which uses the same OAuth client, it is `skipped_shared` with no Google
        call: Google's revoke may end that grant too (the mirror of Drive's rule)."""
        with logs.bound(tenant_id=tenant_id):
            r = sheets_revokes.c
            async with tenant_session(self.sessions, tenant_id) as session, session.begin():
                # The only way to the token: `deliver` has no SELECT on it (review M2).
                row = (
                    await session.execute(
                        _CLAIM_REVOKE, {"id": revoke_id, "lease_s": self.settings.lease_s}
                    )
                ).one_or_none()
                if row is None:
                    return RevokeReport(outcome="not_due")
                lease = row.lease
                shared = bool(
                    (await session.execute(text("SELECT intake_drive_shares_grant()"))).scalar_one()
                )
            if shared:
                if await self._end_revoke(tenant_id, revoke_id, lease, "skipped_shared", None):
                    log.info("google sheets revoke: skipped, a Drive connection shares the grant")
                return RevokeReport(outcome="revoke_skipped")
            report = RevokeReport()
            try:
                google = GoogleClient(self._oauth(), self.settings.token_settings(), self.http)
                async with asyncio.timeout(self.settings.timeout_s * 2):
                    revoked = await google.revoke(row.token)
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
            except Exception as exc:  # as in `run`: the class only, and a dead letter
                log.error("google sheets revoke: unexpected %s", type(exc).__name__)
                error_class, transient = "UnexpectedError", False
            else:
                report.calls = 1
                if await self._end_revoke(tenant_id, revoke_id, lease, "revoked", None):
                    log.info(
                        "google sheets revoke: %s; token deleted",
                        "revoked" if revoked else "Google says the token was already invalid",
                    )
                return report
            report.calls = 0 if error_class == "NotConfigured" else 1
            if not _ERROR_CLASS.fullmatch(error_class):
                error_class = "GoogleError"
            report.error_class = error_class
            failures = row.failures + 1
            if transient and failures < self.settings.max_failures:
                wait = RetryPolicy(
                    base_s=self.settings.backoff_base_s,
                    cap_s=self.settings.backoff_cap_s,
                    rng=self.rng,
                ).wait_s(failures)
                report.outcome = "revoke_retrying"
                async with tenant_session(self.sessions, tenant_id) as session, session.begin():
                    held = await session.execute(
                        update(sheets_revokes)
                        .where(r.id == revoke_id, r.run_lease == lease, r.status == "pending")
                        .values(
                            run_lease=None,
                            consecutive_failures=failures,
                            last_error_class=error_class,
                            next_run_at=func.now() + timedelta(seconds=wait),
                            updated_at=func.now(),
                        )
                    )
                if held.rowcount != 1:  # type: ignore[attr-defined]
                    log.warning("google sheets revoke: lease lost (revoke %s)", revoke_id)
                else:
                    log.warning(
                        "google sheets revoke failed (%s), attempt %d; next in %.0f s",
                        error_class,
                        failures,
                        wait,
                    )
                return report
            report.outcome = "revoke_failed"
            if await self._end_revoke(tenant_id, revoke_id, lease, "failed", error_class):
                log.error(
                    "google sheets revoke failed (%s); token deleted, the access must be removed"
                    " by hand",
                    error_class,
                )
                observability.capture_dead(SheetsDeadLetter(error_class))
            return report

    async def _end_revoke(
        self,
        tenant_id: UUID,
        revoke_id: UUID,
        lease: UUID,
        outcome: Literal["revoked", "failed", "skipped_shared"],
        error_class: str | None,
    ) -> bool:
        """Record the revoke's end and clear its token, if this exporter still holds the lease
        (a reconnect may have superseded it meanwhile)."""
        r = sheets_revokes.c
        async with tenant_session(self.sessions, tenant_id) as session, session.begin():
            ended = (
                await session.execute(
                    update(sheets_revokes)
                    .where(r.id == revoke_id, r.run_lease == lease, r.status == "pending")
                    .values(
                        status=outcome,
                        refresh_token=None,
                        run_lease=None,
                        last_error_class=error_class,
                        finished_at=func.now(),
                        updated_at=func.now(),
                    )
                    .returning(r.id)
                )
            ).one_or_none()
        if ended is None:
            log.warning("google sheets revoke: lease lost (revoke %s)", revoke_id)
            return False
        return True

    async def _claim(self, tenant_id: UUID, target_id: UUID) -> _Claim | None:
        lease = uuid4()
        async with tenant_session(self.sessions, tenant_id) as session, session.begin():
            row = (
                await session.execute(
                    update(sheets_targets)
                    .where(
                        sheets_targets.c.id == target_id,
                        # As `intake_sheets_due`: an active target only with a row to send.
                        or_(
                            sheets_targets.c.status == "creating",
                            (sheets_targets.c.status == "active")
                            & exists().where(
                                sheet_exports.c.target_id == sheets_targets.c.id,
                                sheet_exports.c.status == "pending",
                            ),
                        ),
                        sheets_targets.c.next_run_at <= func.now(),
                    )
                    .values(
                        run_lease=lease,
                        next_run_at=func.now() + timedelta(seconds=self.settings.lease_s),
                        last_run_at=func.now(),
                        updated_at=func.now(),
                    )
                    .returning(
                        sheets_targets.c.status,
                        sheets_targets.c.spreadsheet_id,
                        sheets_targets.c.header_written,
                        sheets_targets.c.create_key,
                        sheets_targets.c.sheet_title,
                        sheets_targets.c.consecutive_failures,
                    )
                )
            ).one_or_none()
            if row is None:
                return None
            token = (
                await session.execute(
                    select(
                        sheets_tokens.c.id,
                        sheets_tokens.c.refresh_token,
                        sheets_tokens.c.created_at,
                    )
                    .where(sheets_tokens.c.target_id == target_id)
                    .order_by(sheets_tokens.c.created_at.desc(), sheets_tokens.c.id.desc())
                    .limit(1)
                )
            ).one_or_none()
            if token is not None:
                # A reconnect inserted a newer token: the older ones are no longer used.
                await session.execute(
                    sheets_tokens.delete().where(
                        sheets_tokens.c.target_id == target_id,
                        sheets_tokens.c.id != token.id,
                        sheets_tokens.c.created_at <= token.created_at,
                    )
                )
        return _Claim(
            lease=lease,
            status=row.status,
            spreadsheet_id=row.spreadsheet_id,
            header_written=row.header_written,
            create_key=row.create_key,
            sheet_title=row.sheet_title,
            failures=row.consecutive_failures,
            token_id=None if token is None else token.id,
            refresh_token="" if token is None else token.refresh_token,
        )

    async def _fenced(
        self,
        tenant_id: UUID,
        target_id: UUID,
        lease: UUID,
        *,
        rows: Update | None = None,
        **values: Any,
    ) -> bool:
        """Write the target's state if this run still holds its lease, and `rows` in the same
        transaction: a retry between two would leave dead rows under a re-armed target."""
        async with tenant_session(self.sessions, tenant_id) as session, session.begin():
            result = await session.execute(
                update(sheets_targets)
                .where(sheets_targets.c.id == target_id, sheets_targets.c.run_lease == lease)
                .values(updated_at=func.now(), **values)
            )
            fenced: bool = result.rowcount == 1  # type: ignore[attr-defined]
            if fenced and rows is not None:
                await session.execute(rows)
        if not fenced:
            log.warning("google sheets run: lease lost (target %s)", target_id)
            return False
        return True

    async def run(self, tenant_id: UUID, target_id: UUID) -> RunReport:
        """One run of one target: claim, create the sheet if needed, append, record."""
        with logs.bound(tenant_id=tenant_id):
            claim = await self._claim(tenant_id, target_id)
            if claim is None:
                return RunReport(outcome="not_due")
            report = RunReport()
            budget = CallBudget(self.settings.max_calls_per_run)
            try:
                async with asyncio.timeout(self.settings.run_deadline_s):
                    complete = await self._work(tenant_id, target_id, claim, budget, report)
            except ReconnectNeeded:
                return await self._reconnect(tenant_id, target_id, claim, report)
            except DriveError as exc:
                code = exc.status_code if isinstance(exc, SheetsError) else None
                return await self._failed(
                    tenant_id, target_id, claim, report, exc.error_class, exc.transient, code
                )
            except httpx.TimeoutException:
                return await self._failed(
                    tenant_id, target_id, claim, report, "GoogleTimeout", True, None
                )
            except httpx.HTTPError:
                return await self._failed(
                    tenant_id, target_id, claim, report, "NetworkError", True, None
                )
            except TimeoutError:
                return await self._failed(
                    tenant_id, target_id, claim, report, "RunTimeout", True, None
                )
            except DBAPIError:
                raise  # the loop logs it and the lease lapses: the run is tried again
            except Exception as exc:  # a bug, or a Google answer of a shape no check expected
                # The class only, never the message (it may quote a response). Dead-lettered so
                # one bad target can't stop the loop on every tick (the target is due again
                # once the lease lapses).
                log.error("google sheets run: unexpected %s", type(exc).__name__)
                return await self._failed(
                    tenant_id, target_id, claim, report, "UnexpectedError", False, None
                )
            finally:
                report.calls = self.settings.max_calls_per_run - budget.left
            report.outcome = "ok" if complete else "partial"
            await self._fenced(
                tenant_id,
                target_id,
                claim.lease,
                run_lease=None,
                consecutive_failures=0,
                last_error_class=None,
                last_success_at=func.now(),
                next_run_at=func.now(),
                rows_exported=sheets_targets.c.rows_exported + report.exported + report.found,
            )
            log.info(
                "google sheets run: %s, %d appended, %d already in the sheet, %d calls",
                report.outcome,
                report.exported,
                report.found,
                report.calls,
            )
            return report

    def _oauth(self) -> OAuthClient:
        if self.sheets.oauth is None:
            raise SheetsError("NotConfigured", transient=True)
        return self.sheets.oauth

    async def _work(
        self,
        tenant_id: UUID,
        target_id: UUID,
        claim: _Claim,
        budget: CallBudget,
        report: RunReport,
    ) -> bool:
        """True when no pending row is left; False when the budget or the lease ran out."""
        if not claim.refresh_token or claim.token_id is None:
            raise ReconnectNeeded
        google = GoogleClient(self._oauth(), self.settings.token_settings(), self.http)
        try:
            grant = await google.refresh(claim.refresh_token, budget)
        except BudgetSpent:
            return False
        if grant.refresh_token is not None:  # Google rotated it
            await self._store_rotated(tenant_id, claim.token_id, grant.refresh_token)
        sheets = SheetsClient(self.http, grant.access_token.get_secret_value(), budget)
        fence = (tenant_id, target_id, claim.lease)
        try:
            spreadsheet_id = claim.spreadsheet_id
            if spreadsheet_id is None:
                spreadsheet_id = await sheets.find_sheet(claim.create_key)
                if spreadsheet_id is None:
                    spreadsheet_id = await sheets.create_sheet(claim.sheet_title, claim.create_key)
                report.created_sheet = True
                if not await self._fenced(*fence, spreadsheet_id=spreadsheet_id):
                    return False
            if not claim.header_written:
                await sheets.prepare_tab(spreadsheet_id)
                if not await self._fenced(*fence, header_written=True, status="active"):
                    return False
            while True:
                rows = await self._pending(tenant_id, target_id)
                if not rows:
                    return True
                retried = {r.row_key for r in rows if r.attempts > 0}
                if retried:
                    # An earlier attempt may have reached the sheet: look before appending.
                    oldest = min(r.created_at for r in rows if r.attempts > 0)
                    present = await self._keys_present(
                        sheets, tenant_id, target_id, spreadsheet_id, oldest
                    )
                    present &= retried
                    if present:
                        found = [r.id for r in rows if r.row_key in present]
                        await self._exported(tenant_id, found, None)
                        report.found += len(found)
                        rows = [r for r in rows if r.row_key not in present]
                        if not rows:
                            continue
                if budget.left <= 0:
                    return False
                ids = [r.id for r in rows]
                if not await self._attempting(tenant_id, target_id, claim.lease, ids):
                    return False
                report.in_flight = ids
                written = await sheets.append(spreadsheet_id, [r.cells for r in rows])
                await self._exported(tenant_id, ids, written)
                report.exported += len(ids)
                report.in_flight = []
        except BudgetSpent:
            return False

    async def _pending(self, tenant_id: UUID, target_id: UUID) -> list[_Row]:
        async with tenant_session(self.sessions, tenant_id) as session:
            rows = await session.execute(
                select(
                    sheet_exports.c.id,
                    sheet_exports.c.row_key,
                    sheet_exports.c.cells,
                    sheet_exports.c.attempts,
                    sheet_exports.c.created_at,
                )
                .where(sheet_exports.c.target_id == target_id, sheet_exports.c.status == "pending")
                .order_by(sheet_exports.c.created_at, sheet_exports.c.id)
                .limit(self.settings.batch_rows)
            )
            return [_Row(r.id, r.row_key, list(r.cells), r.attempts, r.created_at) for r in rows]

    async def _keys_present(
        self,
        sheets: SheetsClient,
        tenant_id: UUID,
        target_id: UUID,
        spreadsheet_id: str,
        oldest: datetime,
    ) -> set[str]:
        """The row keys in the sheet, for a retried batch whose oldest row was made at
        `oldest`. The whole key column first, as ADR 0025 records (no row is missed however
        the sheet was edited). Only when that answer is over its cap (`GoogleResponseTooLarge`,
        follow-up 169: a sheet past about 8 MiB of keys would otherwise fail every retry) is
        the column read again from `KEY_SCAN_MARGIN_ROWS` above the last append recorded
        before `oldest`; with no such append, the error stands, as before."""
        try:
            return await sheets.keys_in_sheet(spreadsheet_id)
        except SheetsError as exc:
            if exc.error_class != "GoogleResponseTooLarge":
                raise
            after_row = await self._last_row_before(tenant_id, target_id, oldest)
            if after_row is None:
                raise
            log.warning(
                "google sheets run: key column over its cap; reading from row %d",
                max(2, after_row + 1 - KEY_SCAN_MARGIN_ROWS),
            )
            return await sheets.keys_in_sheet(spreadsheet_id, after_row)

    async def _last_row_before(
        self, tenant_id: UUID, target_id: UUID, before: datetime
    ) -> int | None:
        """The sheet row the last append recorded before `before` ended on (follow-up 169). A
        row created after that append was made can only have been appended below it (appends
        insert after the table) unless a person edited the rows above it, so the fallback read
        looks from there down. None when no such append was recorded or its range has another
        shape."""
        e = sheet_exports.c
        async with tenant_session(self.sessions, tenant_id) as session:
            written = (
                await session.execute(
                    select(e.exported_range)
                    .where(
                        e.target_id == target_id,
                        e.exported_range.is_not(None),
                        e.exported_at < before,
                    )
                    .order_by(e.exported_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
        return range_end_row(written)

    async def _attempting(
        self, tenant_id: UUID, target_id: UUID, lease: UUID, ids: list[UUID]
    ) -> bool:
        """Count the attempt before it is made, under the lease: a later run then knows these
        rows may already be in the sheet."""
        async with tenant_session(self.sessions, tenant_id) as session, session.begin():
            held = await session.execute(
                update(sheets_targets)
                .where(sheets_targets.c.id == target_id, sheets_targets.c.run_lease == lease)
                .values(updated_at=func.now())
            )
            if held.rowcount != 1:  # type: ignore[attr-defined]
                log.warning("google sheets run: lease lost (target %s)", target_id)
                return False
            await session.execute(
                update(sheet_exports)
                .where(sheet_exports.c.id.in_(ids), sheet_exports.c.status == "pending")
                .values(
                    attempts=sheet_exports.c.attempts + 1,
                    last_attempt_at=func.now(),
                    updated_at=func.now(),
                )
            )
        return True

    async def _exported(self, tenant_id: UUID, ids: list[UUID], written: str | None) -> None:
        """Mark rows exported. Not fenced: once Google has the rows, that is true whoever holds
        the lease."""
        async with tenant_session(self.sessions, tenant_id) as session, session.begin():
            await session.execute(
                update(sheet_exports)
                .where(sheet_exports.c.id.in_(ids), sheet_exports.c.status != "exported")
                .values(
                    status="exported",
                    exported_at=func.now(),
                    exported_range=written,
                    last_error_class=None,
                    last_status_code=200,
                    updated_at=func.now(),
                )
            )

    async def _store_rotated(self, tenant_id: UUID, token_id: UUID, token: SecretStr) -> None:
        async with tenant_session(self.sessions, tenant_id) as session, session.begin():
            await session.execute(
                update(sheets_tokens)
                .where(sheets_tokens.c.id == token_id)
                .values(refresh_token=token.get_secret_value(), updated_at=func.now())
            )

    async def _reconnect(
        self, tenant_id: UUID, target_id: UUID, claim: _Claim, report: RunReport
    ) -> RunReport:
        report.outcome = "reconnect_needed"
        report.error_class = "InvalidGrant"
        await self._fenced(
            tenant_id,
            target_id,
            claim.lease,
            status="reconnect_needed",
            run_lease=None,
            last_error_class="InvalidGrant",
        )
        log.warning("google sheets run: Google refused the refresh token; reconnect needed")
        return report

    async def _failed(
        self,
        tenant_id: UUID,
        target_id: UUID,
        claim: _Claim,
        report: RunReport,
        error_class: str,
        transient: bool,
        status_code: int | None,
    ) -> RunReport:
        if not _ERROR_CLASS.fullmatch(error_class):
            error_class = "GoogleError"
        failures = claim.failures + 1
        report.error_class = error_class
        values: dict[str, Any] = {
            "run_lease": None,
            "consecutive_failures": failures,
            "last_error_class": error_class,
            "rows_exported": sheets_targets.c.rows_exported + report.exported + report.found,
        }
        dead = not (transient and failures < self.settings.max_failures)
        if dead:
            values["status"] = "failed"
            report.outcome = "failed"
            log.error("google sheets run failed (%s); export stopped (dead letter)", error_class)
        else:
            wait = RetryPolicy(
                base_s=self.settings.backoff_base_s, cap_s=self.settings.backoff_cap_s, rng=self.rng
            ).wait_s(failures)
            values["next_run_at"] = func.now() + timedelta(seconds=wait)
            report.outcome = "retrying"
            log.warning(
                "google sheets run failed (%s), attempt %d; next in %.0f s",
                error_class,
                failures,
                wait,
            )
        in_flight = (
            update(sheet_exports)
            .where(sheet_exports.c.id.in_(report.in_flight), sheet_exports.c.status == "pending")
            .values(
                last_error_class=error_class, last_status_code=status_code, updated_at=func.now()
            )
        )
        fenced = await self._fenced(
            tenant_id,
            target_id,
            claim.lease,
            rows=in_flight.values(status="dead") if dead else in_flight,
            **values,
        )
        if not fenced and report.in_flight:
            # Another exporter has the target: the attempt's error only.
            async with tenant_session(self.sessions, tenant_id) as session, session.begin():
                await session.execute(in_flight)
        if dead and fenced:
            # Once per transition: a failed target is never claimed again until a retry.
            observability.capture_dead(SheetsDeadLetter(error_class))
        return report


# -- the exporter process -------------------------------------------------------------------


@asynccontextmanager
async def _exporter(settings: Settings, sheets: SheetsRuntime) -> AsyncIterator[Exporter]:
    from intake_api.db import create_engine
    from intake_api.tenancy import session_factory

    engine = create_engine(settings.database_url)
    try:
        async with sheets.http() as http:
            yield Exporter(session_factory(engine), sheets, http)
    finally:
        await engine.dispose()


async def run_passes(passes: Mapping[str, Callable[[], Awaitable[object]]]) -> None:
    """One tick of the exporter: every pass runs, whatever the database did to one before it;
    a pass that met a database error is logged by name and runs again on the next tick. Any
    other exception is a bug and ends the process, as before."""
    for name, run in passes.items():
        try:
            await run()
        except DBAPIError as exc:
            log.warning(
                "google sheets exporter: %s: database error: %s", name, type(exc.orig).__name__
            )


async def run_exporter(*, once: bool = False) -> int:
    """`intake-worker sheets`: the deliver service's Sheets exporter, as the `deliver` role
    with the deliver service's credentials folder (its database password and the OAuth client
    file); it needs no object store."""
    from intake_api.settings import load_settings

    settings = load_settings("deliver")
    logs.configure(logging.INFO, settings.log_format)
    observability.init("worker", queue="sheets")
    sheets_settings = SheetsSettings()
    try:
        oauth = load_oauth_client(sheets_settings, "deliver")
    except DriveConfigError as exc:
        log.error("google sheets exporter: %s", exc)
        return 2
    if oauth is None:
        log.error("google sheets exporter: no OAuth client file in the deliver credentials folder")
        return 2
    sheets = SheetsRuntime(sheets_settings, oauth)
    # 6.6 (ADR 0026): the Drive output connector writes with the same grant, so it runs here.
    from intake_api.drive_output import OutputExporter

    async with _exporter(settings, sheets) as exporter:
        outputs = OutputExporter(exporter.sessions, sheets, exporter.http)
        log.info("google sheets exporter starting")
        passes = {
            "sheet exports": exporter.run_due,
            "revokes": exporter.revoke_due,
            "drive output": outputs.run_due,
        }
        while True:
            await run_passes(passes)
            if once:
                return 0
            await asyncio.sleep(sheets_settings.tick_s)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m intake_api.sheets")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("export", help="export due Sheets targets (the deliver service)")
    run.add_argument("--once", action="store_true", help="one round, then exit")
    args = parser.parse_args(argv)
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    return asyncio.run(run_exporter(once=args.once), loop_factory=loop_factory)


if __name__ == "__main__":
    raise SystemExit(main())
