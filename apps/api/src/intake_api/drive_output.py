"""The Drive output connector (6.6; ADR 0026; migration 0036): each delivered receipt written
as one JSON file, the output contract's event (`intake_schemas.events`), into a Drive folder.

- **Grant.** It uses the Sheets connection's `drive.file` grant (ADR 0025): no new OAuth flow,
  scope or token. `drive.file` reaches only files the app created, so the connector creates
  its own folder and writes there; it can't write into a folder a person made, nor read any
  other file. A Sheets disconnect deletes the output and its log (cascade, migration 0036).
- **Enable** (`POST /integrations/google-drive-output`, needs a Sheets connection), **status**
  (`GET`), **retry** (`POST .../retry`, re-arms a failed output and its dead files) and
  **remove** (`DELETE`). The API never sees a token: `sheets_tokens` is readable by `deliver`
  only.
- **Outbox.** `write_outbox` (the deliver stage, `connectors.DeliverStageWithConnectors`) and
  `hand_off` (a push, `intake.export`) write one `drive_files` row per document generation,
  holding the event exactly as every connector carries it. A second write finds the row.
- **Exporter** (`OutputExporter`, run by the Sheets exporter process, `intake-worker sheets`,
  role `deliver`): claims a due output with a lease, refreshes the access token, finds or
  creates the folder (looked for by a private app property first, so a create that timed out
  is found rather than repeated), then uploads pending files one by one. A file attempted
  before is looked for by its own app property before it is uploaded again, so a timeout after
  Google stored it doesn't make a second file, as long as Drive's search already lists it
  (whether it lists a file created seconds before is not verified against Google; follow-up
  967).
- **Failures** as the Sheets exporter's (ADR 0015's rules on the output row): a 429, 5xx, 401,
  a rate-limit 403, a timeout or a network error backs off with full jitter; after
  `max_failures` in a row, or at once for a refusal that can't pass (403, 404, 400), the output
  is `failed` and the file in flight `dead`. A missing folder (deleted by a person) also forgets
  the folder, so a retry makes a new one. `invalid_grant` waits for the Sheets reconnect and
  uses no attempt.

Every value in a file was read from a document and is untrusted text (CLAUDE.md §8): a JSON
file is not run by Drive, and the file's name is built from IDs only. Logs carry IDs and error
classes only: never a token, a value or a Google response body.
"""

import asyncio
import json
import logging
import random
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Annotated, Any, Final, Literal
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import Update, exists, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api import logs, observability
from intake_api.deliver import build_event
from intake_api.documents import RunTenant, Tenant, _db_error
from intake_api.drive import (
    BudgetSpent,
    CallBudget,
    DriveError,
    GoogleClient,
    ReconnectNeeded,
)
from intake_api.queue import RetryPolicy
from intake_api.ratelimit import caller_scope
from intake_api.schema import drive_files, drive_outputs, sheets_targets, sheets_tokens
from intake_api.sheets import (
    DRIVE_FILES,
    SheetsClient,
    SheetsDeadLetter,
    SheetsError,
    SheetsRuntime,
    SheetsSettings,
    _json,
    _read_capped,
    google_error,
)
from intake_api.stages import Document
from intake_api.tenancy import tenant_session
from intake_schemas.events import event_json

log = logging.getLogger(__name__)
router = APIRouter(prefix="/integrations/google-drive-output", tags=["integrations"])

FOLDER_MIME: Final = "application/vnd.google-apps.folder"
FILE_MIME: Final = "application/json"
UPLOAD_FILES: Final = "https://www.googleapis.com/upload/drive/v3/files"
# Private to the app (Drive `appProperties`): how a folder or file is found again.
FOLDER_PROPERTY: Final = "intakeOutput"
FILE_PROPERTY: Final = "intakeFile"
DEFAULT_FOLDER: Final = "Intake receipts"
_DRIVE_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,128}")
_ERROR_CLASS: Final = re.compile(r"[A-Za-z]{1,64}")
_MAX_RESPONSE: Final = 64 * 1024
FOLDER_GONE: Final = "DriveFolderNotFound"


class DriveOutputDeadLetter(SheetsDeadLetter):
    """Reported to Sentry when a tenant's Drive output stops (`failed`); the error class only."""


def file_key(document_id: UUID, generation: int) -> str:
    """The file's private app property and idempotency key (migration 0036's FILE_KEY)."""
    return f"{document_id.hex}-{generation}"


def file_name(document_id: UUID, generation: int) -> str:
    """IDs only: never a filename or a value read from the document."""
    return f"intake-receipt-{document_id}-{generation}.json"


# -- the outbox ---------------------------------------------------------------------------------


async def hand_off(session: AsyncSession, output_id: UUID, doc: Document, body: str) -> UUID:
    """The `drive_files` row of this document generation for the output, written once with the
    event `body`; a `dead` row is set `pending` again (a push re-arms it) and the output's
    back-off cut short, by the rules of `sheets.rearm_dead_row` (follow-up 960). Returns its
    ID."""
    mine = [
        drive_files.c.output_id == output_id,
        drive_files.c.document_id == doc.id,
        drive_files.c.generation == doc.generation,
    ]
    existing = (
        await session.execute(select(drive_files.c.id, drive_files.c.status).where(*mine))
    ).one_or_none()
    if existing is None:
        await session.execute(
            insert(drive_files)
            .values(
                tenant_id=doc.tenant_id,
                output_id=output_id,
                document_id=doc.id,
                generation=doc.generation,
                file_key=file_key(doc.id, doc.generation),
                body=body,
            )
            .on_conflict_do_nothing(index_elements=["output_id", "document_id", "generation"])
        )
        existing = (
            await session.execute(select(drive_files.c.id, drive_files.c.status).where(*mine))
        ).one()
    if existing.status == "dead":
        await session.execute(  # the output first, the order `retry` locks in
            update(drive_outputs)
            .where(
                drive_outputs.c.id == output_id,
                drive_outputs.c.status.in_(["creating", "active"]),
                drive_outputs.c.run_lease.is_(None),
                drive_outputs.c.next_run_at > func.now(),
            )
            .values(next_run_at=func.now(), updated_at=func.now())
        )
        await session.execute(
            update(drive_files)
            .where(drive_files.c.id == existing.id, drive_files.c.status == "dead")
            .values(status="pending", updated_at=func.now())
        )
    row_id: UUID = existing.id
    return row_id


async def write_outbox(sessions: async_sessionmaker[AsyncSession], doc: Document) -> bool:
    """The file row of this accepted generation, when the tenant has a Drive output; written
    once (a second deliver run finds it). True when the tenant has one."""
    if doc.is_public_sample:
        return False
    async with tenant_session(sessions, doc.tenant_id) as session, session.begin():
        output_id: UUID | None = (
            await session.execute(select(drive_outputs.c.id))
        ).scalar_one_or_none()
        if output_id is None:
            return False
        done = (
            await session.execute(
                select(drive_files.c.id).where(
                    drive_files.c.output_id == output_id,
                    drive_files.c.document_id == doc.id,
                    drive_files.c.generation == doc.generation,
                )
            )
        ).first()
        if done is None:
            await hand_off(session, output_id, doc, event_json(await build_event(session, doc)))
            log.info("drive output file queued", extra={"document_id": str(doc.id)})
    return True


# -- Google calls -------------------------------------------------------------------------------


@dataclass
class DriveOutputClient(SheetsClient):
    """The Drive calls the output exporter makes with the Sheets grant's access token."""

    @staticmethod
    def _id(value: object) -> str:
        if not isinstance(value, str) or not _DRIVE_ID.fullmatch(value):
            raise SheetsError("GoogleResponseInvalid", transient=True)
        return value

    async def _find(self, query: str, missing: str = "DriveNotFound") -> str | None:
        params = {"q": query, "fields": "files(id)", "pageSize": "10", "spaces": "drive"}
        found = await self._call("GET", DRIVE_FILES, missing=missing, params=params)
        files = found.get("files")
        if not isinstance(files, list) or not files or not isinstance(files[0], dict):
            return None
        return self._id(files[0].get("id"))

    async def find_folder(self, create_key: UUID) -> str | None:
        return await self._find(
            f"appProperties has {{ key='{FOLDER_PROPERTY}' and value='{create_key.hex}' }}"
            f" and mimeType = '{FOLDER_MIME}' and trashed = false"
        )

    async def create_folder(self, name: str, create_key: UUID) -> str:
        created = await self._call(
            "POST",
            DRIVE_FILES,
            missing="DriveNotFound",
            params={"fields": "id"},
            body={
                "name": name,
                "mimeType": FOLDER_MIME,
                "appProperties": {FOLDER_PROPERTY: create_key.hex},
            },
        )
        return self._id(created.get("id"))

    async def find_file(self, folder_id: str, key: str) -> str | None:
        # Both values match strict patterns (Drive ID, file key), so nothing here is quoted text.
        return await self._find(
            f"'{self._id(folder_id)}' in parents"
            f" and appProperties has {{ key='{FILE_PROPERTY}' and value='{key}' }}"
            " and trashed = false",
            # A 404 here names the parent: the folder is gone, so a retry makes a new one.
            missing=FOLDER_GONE,
        )

    async def upload(self, folder_id: str, name: str, key: str, body: str) -> str:
        """One multipart upload: the file's metadata, then the event as its content."""
        metadata = json.dumps(
            {
                "name": name,
                "mimeType": FILE_MIME,
                "parents": [self._id(folder_id)],
                "appProperties": {FILE_PROPERTY: key},
            }
        )
        boundary = "intake-" + secrets.token_hex(16)
        while boundary in body:  # pragma: no cover - 128 random bits
            boundary = "intake-" + secrets.token_hex(16)
        part = "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        content = (
            f"--{boundary}\r\n{part}{metadata}\r\n--{boundary}\r\n{part}{body}\r\n--{boundary}--\r\n"
        ).encode()
        self.budget.take()
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": f"multipart/related; boundary={boundary}",
        }
        async with self.http.stream(
            "POST",
            UPLOAD_FILES,
            params={"uploadType": "multipart", "fields": "id"},
            content=content,
            headers=headers,
        ) as response:
            raw = await _read_capped(response, _MAX_RESPONSE)
        if response.status_code != 200:
            raise google_error(response.status_code, _json(raw), missing=FOLDER_GONE)
        parsed = _json(raw)
        if not isinstance(parsed, dict):
            raise SheetsError("GoogleResponseInvalid", transient=True)
        return self._id(parsed.get("id"))


# -- the exporter -------------------------------------------------------------------------------

OutputOutcome = Literal["ok", "partial", "not_due", "retrying", "failed", "waiting_reconnect"]


@dataclass
class OutputReport:
    outcome: OutputOutcome = "ok"
    written: int = 0  # uploaded by this run
    found: int = 0  # already in Drive from an earlier attempt: marked, not uploaded
    created_folder: bool = False
    error_class: str | None = None
    calls: int = 0
    in_flight: list[UUID] = field(default_factory=list)


@dataclass(frozen=True)
class _Claim:
    lease: UUID
    target_id: UUID
    folder_id: str | None
    folder_name: str
    create_key: UUID
    failures: int


@dataclass(frozen=True)
class _File:
    id: UUID
    document_id: UUID
    generation: int
    file_key: str
    body: str
    attempts: int


@dataclass
class OutputExporter:
    """Runs one Drive output at a time; shared by the Sheets exporter loop and the tests.
    `sessions` connect as `deliver`."""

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
                text("SELECT tenant_id, output_id FROM intake_drive_outputs_due(:limit)"),
                {"limit": self.settings.due_batch},
            )
            return [(r.tenant_id, r.output_id) for r in rows]

    async def run_due(self) -> list[OutputReport]:
        return [await self.run(t, output) for t, output in await self.due()]

    async def run(self, tenant_id: UUID, output_id: UUID) -> OutputReport:
        with logs.bound(tenant_id=tenant_id):
            claim = await self._claim(tenant_id, output_id)
            if claim is None:
                return OutputReport(outcome="not_due")
            report = OutputReport()
            budget = CallBudget(self.settings.max_calls_per_run)
            try:
                async with asyncio.timeout(self.settings.run_deadline_s):
                    complete = await self._work(tenant_id, output_id, claim, budget, report)
            except ReconnectNeeded:
                return await self._wait_reconnect(tenant_id, output_id, claim, report)
            except DriveError as exc:
                code = exc.status_code if isinstance(exc, SheetsError) else None
                return await self._failed(
                    tenant_id, output_id, claim, report, exc.error_class, exc.transient, code
                )
            except httpx.TimeoutException:
                return await self._failed(
                    tenant_id, output_id, claim, report, "GoogleTimeout", True, None
                )
            except httpx.HTTPError:
                return await self._failed(
                    tenant_id, output_id, claim, report, "NetworkError", True, None
                )
            except TimeoutError:
                return await self._failed(
                    tenant_id, output_id, claim, report, "RunTimeout", True, None
                )
            except DBAPIError:
                raise  # the loop logs it and the lease lapses
            except Exception as exc:  # a bug, or an answer of a shape no check expected
                log.error("drive output run: unexpected %s", type(exc).__name__)
                return await self._failed(
                    tenant_id, output_id, claim, report, "UnexpectedError", False, None
                )
            finally:
                report.calls = self.settings.max_calls_per_run - budget.left
            report.outcome = "ok" if complete else "partial"
            await self._fenced(
                tenant_id,
                output_id,
                claim.lease,
                run_lease=None,
                consecutive_failures=0,
                last_error_class=None,
                last_success_at=func.now(),
                next_run_at=func.now(),
                files_written=drive_outputs.c.files_written + report.written + report.found,
            )
            log.info(
                "drive output run: %s, %d written, %d already there, %d calls",
                report.outcome,
                report.written,
                report.found,
                report.calls,
            )
            return report

    async def _claim(self, tenant_id: UUID, output_id: UUID) -> _Claim | None:
        lease = uuid4()
        async with tenant_session(self.sessions, tenant_id) as session, session.begin():
            row = (
                await session.execute(
                    update(drive_outputs)
                    .where(
                        drive_outputs.c.id == output_id,
                        # As `intake_drive_outputs_due`.
                        or_(
                            drive_outputs.c.status == "creating",
                            (drive_outputs.c.status == "active")
                            & exists().where(
                                drive_files.c.output_id == drive_outputs.c.id,
                                drive_files.c.status == "pending",
                            ),
                        ),
                        drive_outputs.c.next_run_at <= func.now(),
                    )
                    .values(
                        run_lease=lease,
                        next_run_at=func.now() + timedelta(seconds=self.settings.lease_s),
                        last_run_at=func.now(),
                        updated_at=func.now(),
                    )
                    .returning(
                        drive_outputs.c.target_id,
                        drive_outputs.c.folder_id,
                        drive_outputs.c.folder_name,
                        drive_outputs.c.create_key,
                        drive_outputs.c.consecutive_failures,
                    )
                )
            ).one_or_none()
        if row is None:
            return None
        return _Claim(
            lease=lease,
            target_id=row.target_id,
            folder_id=row.folder_id,
            folder_name=row.folder_name,
            create_key=row.create_key,
            failures=row.consecutive_failures,
        )

    async def _token(self, tenant_id: UUID, target_id: UUID) -> tuple[UUID, str] | None:
        """The Sheets connection's newest refresh token (the Sheets exporter prunes older)."""
        async with tenant_session(self.sessions, tenant_id) as session:
            token = (
                await session.execute(
                    select(sheets_tokens.c.id, sheets_tokens.c.refresh_token)
                    .where(sheets_tokens.c.target_id == target_id)
                    .order_by(sheets_tokens.c.created_at.desc(), sheets_tokens.c.id.desc())
                    .limit(1)
                )
            ).one_or_none()
        return None if token is None else (token.id, token.refresh_token)

    async def _fenced(
        self,
        tenant_id: UUID,
        output_id: UUID,
        lease: UUID,
        *,
        rows: Update | None = None,
        **values: Any,
    ) -> bool:
        """Write the output's state if this run still holds its lease, and `rows` in the same
        transaction: a retry between two would leave dead rows under a re-armed output."""
        async with tenant_session(self.sessions, tenant_id) as session, session.begin():
            result = await session.execute(
                update(drive_outputs)
                .where(drive_outputs.c.id == output_id, drive_outputs.c.run_lease == lease)
                .values(updated_at=func.now(), **values)
            )
            fenced: bool = result.rowcount == 1  # type: ignore[attr-defined]
            if fenced and rows is not None:
                await session.execute(rows)
        if not fenced:
            log.warning("drive output run: lease lost (output %s)", output_id)
            return False
        return True

    async def _work(
        self,
        tenant_id: UUID,
        output_id: UUID,
        claim: _Claim,
        budget: CallBudget,
        report: OutputReport,
    ) -> bool:
        """True when no pending file is left; False when the budget or the lease ran out."""
        if self.sheets.oauth is None:
            raise SheetsError("NotConfigured", transient=True)
        token = await self._token(tenant_id, claim.target_id)
        if token is None:
            raise ReconnectNeeded
        token_id, refresh_token = token
        google = GoogleClient(self.sheets.oauth, self.settings.token_settings(), self.http)
        try:
            grant = await google.refresh(refresh_token, budget)
        except BudgetSpent:
            return False
        if grant.refresh_token is not None:  # Google rotated it
            await self._store_rotated(tenant_id, token_id, grant.refresh_token)
        client = DriveOutputClient(self.http, grant.access_token.get_secret_value(), budget)
        fence = (tenant_id, output_id, claim.lease)
        try:
            folder = claim.folder_id
            if folder is None:
                folder = await client.find_folder(claim.create_key)
                if folder is None:
                    folder = await client.create_folder(claim.folder_name, claim.create_key)
                    report.created_folder = True
                if not await self._fenced(*fence, folder_id=folder, status="active"):
                    return False
            while True:
                files = await self._pending(tenant_id, output_id)
                if not files:
                    return True
                for file in files:
                    # A retried file is looked for before it is uploaded: two calls.
                    if budget.left < (2 if file.attempts else 1):
                        return False
                    if not await self._attempting(*fence, file.id):
                        return False
                    report.in_flight = [file.id]
                    found = await client.find_file(folder, file.file_key) if file.attempts else None
                    if found is None:
                        name = file_name(file.document_id, file.generation)
                        found = await client.upload(folder, name, file.file_key, file.body)
                        report.written += 1
                    else:
                        report.found += 1
                    await self._exported(tenant_id, file.id, found)
                    report.in_flight = []
        except BudgetSpent:
            return False

    async def _pending(self, tenant_id: UUID, output_id: UUID) -> list[_File]:
        async with tenant_session(self.sessions, tenant_id) as session:
            rows = await session.execute(
                select(
                    drive_files.c.id,
                    drive_files.c.document_id,
                    drive_files.c.generation,
                    drive_files.c.file_key,
                    drive_files.c.body,
                    drive_files.c.attempts,
                )
                .where(drive_files.c.output_id == output_id, drive_files.c.status == "pending")
                .order_by(drive_files.c.created_at, drive_files.c.id)
                .limit(self.settings.batch_rows)
            )
            return [
                _File(r.id, r.document_id, r.generation, r.file_key, r.body, r.attempts)
                for r in rows
            ]

    async def _attempting(
        self, tenant_id: UUID, output_id: UUID, lease: UUID, file_id: UUID
    ) -> bool:
        """Count the attempt before it is made, under the lease: a later run then looks for the
        file before uploading it again."""
        async with tenant_session(self.sessions, tenant_id) as session, session.begin():
            held = await session.execute(
                update(drive_outputs)
                .where(drive_outputs.c.id == output_id, drive_outputs.c.run_lease == lease)
                .values(updated_at=func.now())
            )
            if held.rowcount != 1:  # type: ignore[attr-defined]
                log.warning("drive output run: lease lost (output %s)", output_id)
                return False
            await session.execute(
                update(drive_files)
                .where(drive_files.c.id == file_id, drive_files.c.status == "pending")
                .values(
                    attempts=drive_files.c.attempts + 1,
                    last_attempt_at=func.now(),
                    updated_at=func.now(),
                )
            )
        return True

    async def _exported(self, tenant_id: UUID, row_id: UUID, drive_id: str) -> None:
        """Not fenced: once Drive has the file, that is true whoever holds the lease."""
        async with tenant_session(self.sessions, tenant_id) as session, session.begin():
            await session.execute(
                update(drive_files)
                .where(drive_files.c.id == row_id, drive_files.c.status != "exported")
                .values(
                    status="exported",
                    file_id=drive_id,
                    exported_at=func.now(),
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

    def _policy(self) -> RetryPolicy:
        return RetryPolicy(
            base_s=self.settings.backoff_base_s, cap_s=self.settings.backoff_cap_s, rng=self.rng
        )

    async def _wait_reconnect(
        self, tenant_id: UUID, output_id: UUID, claim: _Claim, report: OutputReport
    ) -> OutputReport:
        """The Sheets grant is gone: wait for its reconnect, using no attempt."""
        report.outcome = "waiting_reconnect"
        report.error_class = "InvalidGrant"
        wait = self.settings.backoff_cap_s
        await self._fenced(
            tenant_id,
            output_id,
            claim.lease,
            run_lease=None,
            last_error_class="InvalidGrant",
            next_run_at=func.now() + timedelta(seconds=wait),
        )
        log.warning("drive output run: the Sheets connection needs a reconnect")
        return report

    async def _failed(
        self,
        tenant_id: UUID,
        output_id: UUID,
        claim: _Claim,
        report: OutputReport,
        error_class: str,
        transient: bool,
        status_code: int | None,
    ) -> OutputReport:
        if not _ERROR_CLASS.fullmatch(error_class):
            error_class = "GoogleError"
        failures = claim.failures + 1
        report.error_class = error_class
        values: dict[str, Any] = {
            "run_lease": None,
            "consecutive_failures": failures,
            "last_error_class": error_class,
            "files_written": drive_outputs.c.files_written + report.written + report.found,
        }
        if error_class == FOLDER_GONE:
            # A person deleted the folder: a retry makes a new one.
            values["folder_id"] = None
            values["status"] = "creating"
        dead = not (transient and failures < self.settings.max_failures)
        if dead:
            values["status"] = "failed"
            report.outcome = "failed"
            log.error("drive output run failed (%s); output stopped (dead letter)", error_class)
        else:
            wait = self._policy().wait_s(failures)
            values["next_run_at"] = func.now() + timedelta(seconds=wait)
            report.outcome = "retrying"
            log.warning(
                "drive output run failed (%s), attempt %d; next in %.0f s",
                error_class,
                failures,
                wait,
            )
        in_flight = (
            update(drive_files)
            .where(drive_files.c.id.in_(report.in_flight), drive_files.c.status == "pending")
            .values(
                last_error_class=error_class, last_status_code=status_code, updated_at=func.now()
            )
        )
        fenced = await self._fenced(
            tenant_id,
            output_id,
            claim.lease,
            rows=in_flight.values(status="dead") if dead else in_flight,
            **values,
        )
        if not fenced and report.in_flight:
            # Another exporter has the output: the attempt's error only.
            async with tenant_session(self.sessions, tenant_id) as session, session.begin():
                await session.execute(in_flight)
        if dead and fenced:
            # Once per transition, as `sheets.Exporter` (follow-up 961).
            observability.capture_dead(DriveOutputDeadLetter(error_class))
        return report


# -- the API ------------------------------------------------------------------------------------


class OutputOut(BaseModel):
    id: UUID
    status: str
    # The person's own text: shown as text only.
    folder_name: str
    folder_ready: bool
    consecutive_failures: int
    last_error_class: str | None
    files_written: int
    connected_by: str
    created_at: datetime
    updated_at: datetime
    last_run_at: datetime | None
    last_success_at: datetime | None


class FileCounts(BaseModel):
    pending: int = 0
    exported: int = 0
    dead: int = 0


class OutputStatus(BaseModel):
    output: OutputOut | None
    files: FileCounts
    # The Sheets connection the output writes with; null: none, so it can't be enabled.
    sheets_status: str | None


class OutputIn(BaseModel):
    folder_name: Annotated[str | None, Field(min_length=1, max_length=100)] = None


_OUT_COLUMNS = [drive_outputs.c[name] for name in OutputOut.model_fields if name in drive_outputs.c]


async def _status(session: AsyncSession) -> OutputStatus:
    row = (await session.execute(select(*_OUT_COLUMNS, drive_outputs.c.folder_id))).one_or_none()
    output = None
    if row is not None:
        fields = row._asdict()
        fields["folder_ready"] = fields.pop("folder_id") is not None
        output = OutputOut.model_validate(fields)
    counts = FileCounts()
    for state, count in await session.execute(
        select(drive_files.c.status, func.count()).group_by(drive_files.c.status)
    ):
        setattr(counts, state, int(count))
    sheets_status = (await session.execute(select(sheets_targets.c.status))).scalar_one_or_none()
    return OutputStatus(output=output, files=counts, sheets_status=sheets_status)


def _clean_name(name: str | None) -> str:
    cleaned = " ".join((name or "").split())
    return cleaned[:100] if cleaned else DEFAULT_FOLDER


@router.get("", responses={503: {"description": "Database unavailable"}})
async def output_status(request: Request, tenant_id: Tenant) -> OutputStatus:
    """The tenant's Drive output, its files' counts and its Sheets connection's state."""
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            return await _status(session)
    except DBAPIError as exc:
        raise _db_error(exc, "read the Drive output") from exc


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"description": "Already enabled: the output as it is"},
        409: {"description": "No Sheets connection to write with"},
        503: {"description": "Database unavailable"},
    },
)
async def enable(
    request: Request,
    response: Response,
    tenant_id: RunTenant,
    body: OutputIn | None = None,
) -> OutputStatus:
    """Write every delivered receipt from now on as a JSON file into a new Drive folder the app
    creates, with the Sheets connection's `drive.file` grant (it sees no other file). Earlier
    documents are sent with a push (`POST /documents/{id}/exports`)."""
    try:
        async with (
            tenant_session(request.app.state.sessions, tenant_id) as session,
            session.begin(),
        ):
            target = (await session.execute(select(sheets_targets.c.id))).scalar_one_or_none()
            if target is None:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "connect Google Sheets first: the Drive output writes with its grant",
                )
            created = (
                await session.execute(
                    insert(drive_outputs)
                    .values(
                        tenant_id=tenant_id,
                        target_id=target,
                        folder_name=_clean_name(body.folder_name if body else None),
                        connected_by=caller_scope(request),
                    )
                    .on_conflict_do_nothing(index_elements=["tenant_id"])
                    .returning(drive_outputs.c.id)
                )
            ).scalar_one_or_none()
            if created is None:
                response.status_code = status.HTTP_200_OK
            else:
                log.info("drive output enabled")
            return await _status(session)
    except DBAPIError as exc:
        raise _db_error(exc, "enable the Drive output") from exc


@router.post("/retry", responses={409: {}, 503: {"description": "Database unavailable"}})
async def retry(request: Request, tenant_id: RunTenant) -> OutputStatus:
    """Re-arm a failed output and its dead files; the exporter takes them on its next tick."""
    try:
        async with (
            tenant_session(request.app.state.sessions, tenant_id) as session,
            session.begin(),
        ):
            row = (
                await session.execute(
                    select(
                        drive_outputs.c.id, drive_outputs.c.status, drive_outputs.c.folder_id
                    ).with_for_update()
                )
            ).one_or_none()
            if row is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "no Drive output")
            if row.status != "failed":
                raise HTTPException(status.HTTP_409_CONFLICT, "the Drive output has not failed")
            await session.execute(
                update(drive_outputs)
                .where(drive_outputs.c.id == row.id)
                .values(
                    status="creating" if row.folder_id is None else "active",
                    consecutive_failures=0,
                    last_error_class=None,
                    next_run_at=func.now(),
                    updated_at=func.now(),
                )
            )
            # `api` can't write `drive_files`: a definer sets dead rows pending (follow-up 968).
            await session.execute(text("SELECT intake_rearm_drive_files(:id)"), {"id": row.id})
            return await _status(session)
    except DBAPIError as exc:
        raise _db_error(exc, "retry the Drive output") from exc


@router.delete(
    "", status_code=status.HTTP_204_NO_CONTENT, responses={503: {"description": "Unavailable"}}
)
async def remove(request: Request, tenant_id: RunTenant) -> Response:
    """Stop the Drive output and forget its log. Files already in Drive stay there."""
    try:
        async with (
            tenant_session(request.app.state.sessions, tenant_id) as session,
            session.begin(),
        ):
            await session.execute(drive_outputs.delete())
    except DBAPIError as exc:
        raise _db_error(exc, "remove the Drive output") from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)
