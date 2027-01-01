"""Pushing a delivered document's output to one destination on request (6.6; ADR 0026;
migration 0035). The Intake MCP server's one write (`intake_api.mcp_server.push_document`), and
an ordinary API route for any other client.

Intake does its job as before: a document is parsed, extracted, validated and, once accepted by
the rules or approved by a reviewer, delivered to every enabled webhook endpoint and the Sheets
target of its tenant (ADR 0018, ADR 0025). A push sends that same output again, to one named
destination: an endpoint or a sheet added after the document was delivered, or a delivery row
that went dead while the document still reached `delivered` (its endpoint was disabled during
delivery, or an earlier push's last attempt failed). A document whose deliver stage went dead
stays `accepted`, so it can't be pushed: its recovery is the stage retry (ADR 0018).

- `GET /destinations`: every registered connector's destinations (enabled webhook endpoints,
  the Sheets target, the Drive output), by ID. A webhook is labelled by its host only: a URL's
  path or query can carry a receiver's token (ADR 0018), and an MCP client hands this answer to
  a model.
- `POST /documents/{id}/exports` (`Idempotency-Key` required): one push, queued. Only a
  `delivered` document is pushed (a 409 otherwise), so only values the rules accepted or a
  reviewer approved ever leave. Another tenant's document or destination, or one that doesn't
  exist, is a 404 (RLS decides, ADR 0017); a disabled endpoint is a 409. It is a write: it
  counts against the caller's and the tenant's write limits (`documents.RunTenant`). The key is
  unique per tenant: the same key for the same document and destination replays the first
  export (200, `Idempotent-Replayed: true`, no second job); for another one it is a 422, as for
  uploads.
- `GET /documents/{id}/exports`: the document's pushes, newest first, each with the status of
  the outbox row it was handed to.

The API writes the request and its job only (`intake_enqueue_export`, in the same
transaction). It writes no outbox row, body or cell, and holds no new credential: webhook
signing secrets and Sheets refresh tokens stay readable by `deliver` alone (CLAUDE.md §8).

The job (`ExportJob`, task `intake.export` on queue `export`, run by the deliver worker as the
`deliver` role, with the deliver stage's retry policy, ADR 0015):
1. Hand-off, once, in one transaction: a generation a reprocess made stale is `superseded`; a
   destination now gone or disabled is `refused`; otherwise the connector of the export's kind
   (`intake_api.connectors`: webhook, Sheets, Drive) takes the output contract's event
   (`deliver.build_event`, `intake_schemas.events`) into its own outbox, finding the row of
   this document generation and destination or writing it, and the export is `handed_off` to
   it. The outbox's unique keys make it one row whatever the number of pushes: a receiver gets
   the same `webhook-id`, a sheet the same row key, a Drive folder the same file key. The job
   runs under the document's queue lock
   (the stage jobs' lock, migration 0035), so two pushes of one document, or a push and that
   document's stage job, never send at the same time. A hand-off that can't be done (the
   accepted result no longer builds an event, or an error on the last attempt) closes the
   export as `failed` with the error's class.
2. Webhook: the row, when not delivered yet and still of the document's current generation, is
   sent once per job attempt by the deliver stage's sender (SSRF checks, signing, no redirects)
   and recorded as the stage records it; a transient failure is retried by the queue with
   backoff and jitter, and the last attempt (or an interrupted one the queue won't retry) marks
   the row `dead`. Sheets: a `dead` row is set `pending` again, waking a target that is backing off
   (`sheets.rearm_dead_row`), and the Sheets exporter (`intake-worker sheets`) appends it with
   its own leases, backoff and idempotency; a target waiting for a reconnect or failed holds it
   until the person acts (ADR 0025). Drive: the same, by the Drive output exporter, which runs
   in the same process. `GET /documents/{id}/exports` shows such a wait (`connection_status`,
   `waits_until`).

A job maintenance ends as stalled out of attempts first has its export closed as its own last
attempt would (`intake_end_stalled_export`, migration 0038, follow-up 962): a `queued` export
`failed` (`StalledOutOfAttempts`), a handed-off webhook delivery not yet delivered `dead`.
Another push sends a dead row again.

Logs carry IDs and error classes only: never a URL, a secret, a body or a cell.
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any, Final
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import Select, case, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api import logs
from intake_api.connectors import CONNECTORS, Kind, Refused, all_destinations
from intake_api.deliver import (
    DeliverStage,
    DeliveryFailed,
    SendResult,
    WebhookSender,
    build_event,
)
from intake_api.documents import IDEMPOTENCY_KEY, REPLAYED, RunTenant, Tenant, _db_error
from intake_api.queue import JobInfo, PermanentError, RetryPolicy, enqueue_export
from intake_api.ratelimit import caller_scope
from intake_api.schema import (
    deliveries,
    documents,
    drive_files,
    drive_outputs,
    exports,
    sheet_exports,
    sheets_targets,
    webhook_endpoints,
    webhook_secrets,
)
from intake_api.stages import Document
from intake_api.tenancy import tenant_session

log = logging.getLogger(__name__)
router = APIRouter(tags=["exports"])

# The only position a push takes: the document's output was accepted (rules or review) and its
# own delivery ran.
PUSHABLE: Final = "delivered"

ExportKey = Annotated[
    str,
    Header(
        alias=IDEMPOTENCY_KEY,
        min_length=1,
        max_length=255,
        pattern=r"^[\x20-\x7e]+$",
        description="Required; 1-255 printable ASCII, unique per tenant. A retry with the same"
        " key for the same document and destination returns the first export (200) and queues"
        " nothing; the same key for another one is a 422. Send a UUID per push.",
    ),
]


class DestinationOut(BaseModel):
    id: UUID
    kind: Kind
    # A webhook's host (never its path or query, which can carry a token), or the sheet's
    # title as the tenant chose it.
    label: str
    # Sheets only: the target's own status (`active`, `creating`, `reconnect_needed`, `failed`).
    status: str | None = None


class ExportIn(BaseModel):
    destination_id: UUID


class ExportOut(BaseModel):
    id: UUID
    document_id: UUID
    generation: int
    destination_kind: Kind
    destination_id: UUID
    # `queued` (the deliver service hasn't taken it yet), `handed_off` (the outbox row below
    # holds the outcome), `refused` (`error_class` says why), `superseded` (a reprocess made the
    # generation stale before the hand-off), `failed` (the hand-off couldn't be done;
    # `error_class` says why).
    status: str
    error_class: str | None
    requested_by: str
    created_at: datetime
    updated_at: datetime
    # The outbox row's own state once handed off: a delivery's `pending`, `failed`, `delivered`
    # or `dead`; a sheet row's or Drive file's `pending`, `exported` or `dead`.
    destination_status: str | None = None
    # Sheets and Drive only (follow-up 960), as they are now: the target's or output's own status
    # (`creating`, `active`, `reconnect_needed`, `failed`). A `pending` row goes out only under
    # the first two; the others hold it until a person acts.
    connection_status: str | None = None
    # When a `pending` row's target or output is backing off after a failure: its next run.
    waits_until: datetime | None = None
    attempts: int | None = None
    sent_at: datetime | None = None


def _error_class(exc: BaseException) -> str:
    """An error's class name as `exports.error_class` takes it (letters only, 1-64)."""
    name = "".join(c for c in type(exc).__name__ if c.isascii() and c.isalpha())[:64]
    return name or "Error"


def _waits_until(target: Any, row_status: Any) -> Any:
    """The target's (or output's) next run while it backs off with this row pending. A held
    lease is a run in flight, whose `next_run_at` is when the lease lapses: no wait."""
    return case(
        (
            (row_status == "pending")
            & target.status.in_(["creating", "active"])
            & target.run_lease.is_(None)
            & (target.next_run_at > func.now()),
            target.next_run_at,
        )
    )


def _read_exports() -> Select[Any]:
    return (
        select(
            *(exports.c[name] for name in ExportOut.model_fields if name in exports.c),
            func.coalesce(deliveries.c.status, sheet_exports.c.status, drive_files.c.status).label(
                "destination_status"
            ),
            func.coalesce(
                deliveries.c.attempts, sheet_exports.c.attempts, drive_files.c.attempts
            ).label("attempts"),
            func.coalesce(
                deliveries.c.delivered_at, sheet_exports.c.exported_at, drive_files.c.exported_at
            ).label("sent_at"),
            func.coalesce(sheets_targets.c.status, drive_outputs.c.status).label(
                "connection_status"
            ),
            func.coalesce(
                _waits_until(sheets_targets.c, sheet_exports.c.status),
                _waits_until(drive_outputs.c, drive_files.c.status),
            ).label("waits_until"),
        )
        .select_from(
            exports.outerjoin(deliveries, deliveries.c.id == exports.c.delivery_id)
            .outerjoin(sheet_exports, sheet_exports.c.id == exports.c.sheet_export_id)
            .outerjoin(drive_files, drive_files.c.id == exports.c.drive_file_id)
            .outerjoin(
                sheets_targets,
                (exports.c.destination_kind == "sheets")
                & (sheets_targets.c.id == exports.c.destination_id),
            )
            .outerjoin(
                drive_outputs,
                (exports.c.destination_kind == "drive")
                & (drive_outputs.c.id == exports.c.destination_id),
            )
        )
        .order_by(exports.c.created_at.desc(), exports.c.id.desc())
    )


async def _keyed(session: AsyncSession, key: str) -> ExportOut | None:
    row = (
        await session.execute(_read_exports().where(exports.c.idempotency_key == key))
    ).one_or_none()
    return None if row is None else ExportOut.model_validate(row._asdict())


def _replay(found: ExportOut, document_id: UUID, body: ExportIn, response: Response) -> ExportOut:
    if found.document_id != document_id or found.destination_id != body.destination_id:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"{IDEMPOTENCY_KEY} was already used for another document or destination",
        )
    response.status_code = status.HTTP_200_OK
    response.headers[REPLAYED] = "true"
    log.info("export replayed", extra={"document_id": str(document_id), "export_id": str(found.id)})
    return found


async def _destination(session: AsyncSession, destination_id: UUID) -> tuple[Kind, bool] | None:
    """The destination's kind and whether it takes a push now, or None if the tenant has none
    by that ID (RLS: another tenant's is None too)."""
    enabled = (
        await session.execute(
            select(webhook_endpoints.c.enabled).where(webhook_endpoints.c.id == destination_id)
        )
    ).scalar_one_or_none()
    if enabled is not None:
        return "webhook", bool(enabled)
    target = (
        await session.execute(
            select(sheets_targets.c.id).where(sheets_targets.c.id == destination_id)
        )
    ).scalar_one_or_none()
    if target is not None:
        return "sheets", True
    output = (
        await session.execute(
            select(drive_outputs.c.id).where(drive_outputs.c.id == destination_id)
        )
    ).scalar_one_or_none()
    return None if output is None else ("drive", True)


@router.get("/destinations", responses={503: {"description": "Database unavailable"}})
async def list_destinations(request: Request, tenant_id: Tenant) -> list[DestinationOut]:
    """Where a delivered document can be pushed: every registered connector's destinations
    (`intake_api.connectors`): the tenant's enabled webhook endpoints, oldest first, labelled by
    host only (a URL's path or query can carry a receiver's token), then its Sheets target and
    its Drive output."""
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            found = await all_destinations(session)
    except DBAPIError as exc:
        raise _db_error(exc, "list destinations") from exc
    return [DestinationOut(id=d.id, kind=d.kind, label=d.label, status=d.status) for d in found]


@router.post(
    "/documents/{document_id}/exports",
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        200: {"description": "Replayed: the export an earlier request with this key queued"},
        404: {"description": "No such document or destination for this tenant"},
        409: {"description": "The document is not delivered, or the endpoint is disabled"},
        422: {},
        429: {},
        503: {"description": "Database unavailable"},
    },
)
async def push_document(
    request: Request,
    response: Response,
    tenant_id: RunTenant,
    document_id: UUID,
    body: ExportIn,
    idempotency_key: ExportKey,
) -> ExportOut:
    """Queue a push of the document's delivered output to one destination (202). The deliver
    service sends it: the same receipt and provenance the destination would have had at
    delivery, never the file, its text or its filename. Every value in it was read from a
    document and is untrusted text, reviewed or not."""
    try:
        async with (
            tenant_session(request.app.state.sessions, tenant_id) as session,
            session.begin(),
        ):
            found = await _keyed(session, idempotency_key)
            if found is not None:
                return _replay(found, document_id, body, response)
            doc = (
                await session.execute(
                    select(documents.c.generation, documents.c.position).where(
                        documents.c.id == document_id
                    )
                )
            ).one_or_none()
            if doc is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "document not found")
            destination = await _destination(session, body.destination_id)
            if destination is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "destination not found")
            kind, takes_push = destination
            if doc.position != PUSHABLE:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "only a delivered document is pushed: its values were accepted or approved",
                )
            if not takes_push:
                raise HTTPException(status.HTTP_409_CONFLICT, "destination is disabled")
            created = (
                await session.execute(
                    insert(exports)
                    .values(
                        tenant_id=tenant_id,
                        document_id=document_id,
                        generation=doc.generation,
                        destination_kind=kind,
                        destination_id=body.destination_id,
                        idempotency_key=idempotency_key,
                        requested_by=caller_scope(request),
                    )
                    .on_conflict_do_nothing(index_elements=["tenant_id", "idempotency_key"])
                    .returning(exports.c.id)
                )
            ).scalar_one_or_none()
            if created is None:
                # A concurrent request with the same key inserted first: replay it.
                raced = await _keyed(session, idempotency_key)
                if raced is None:
                    raise HTTPException(status.HTTP_409_CONFLICT, "retry the request")
                return _replay(raced, document_id, body, response)
            await enqueue_export(session, created)
            out = await _keyed(session, idempotency_key)
    except DBAPIError as exc:
        raise _db_error(exc, "push document") from exc
    if out is None:  # read back in the transaction that wrote it
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "export not read back")
    response.headers["Location"] = f"/documents/{document_id}/exports"
    log.info("export queued", extra={"document_id": str(document_id), "export_id": str(out.id)})
    return out


@router.get(
    "/documents/{document_id}/exports",
    responses={404: {}, 503: {"description": "Database unavailable"}},
)
async def list_exports(
    request: Request,
    tenant_id: Tenant,
    document_id: UUID,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[ExportOut]:
    """The document's pushes, newest first, each with its outbox row's status."""
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            exists = (
                await session.execute(select(documents.c.id).where(documents.c.id == document_id))
            ).one_or_none()
            if exists is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "document not found")
            rows = (
                await session.execute(
                    _read_exports().where(exports.c.document_id == document_id).limit(limit)
                )
            ).all()
    except DBAPIError as exc:
        raise _db_error(exc, "list exports") from exc
    return [ExportOut.model_validate(r._asdict()) for r in rows]


# -- the job, in the deliver worker ---------------------------------------------------------

_DOC_COLUMNS = [documents.c[f] for f in Document.__dataclass_fields__]


@dataclass(frozen=True)
class _HandedOff:
    kind: Kind
    document: Document  # at the export's generation
    delivery_id: UUID | None  # a webhook's row, sent by this job; other plugs' exporters send


@dataclass(frozen=True)
class ExportJob:
    """The export task's work (`queue.register_export`). `sessions` connect as `deliver`, the
    only role that reads webhook secrets; `sender` and `policy` are the deliver stage's."""

    sessions: async_sessionmaker[AsyncSession]
    sender: WebhookSender
    policy: RetryPolicy = field(default_factory=RetryPolicy)
    # As `StageRunner.on_dead` (follow-up 961): called once, after the state is written, when an
    # export ends without a retry: its hand-off or its delivery failed for good, or its delivery
    # row is gone. Not for a refusal, a superseded export or a disabled endpoint, which are the
    # destination's state, nor for an end maintenance already reported (`_lock`).
    on_dead: Callable[[BaseException], None] | None = field(default=None, compare=False, repr=False)

    def _report_dead(self, exc: BaseException) -> None:
        if self.on_dead is None:
            return
        try:
            self.on_dead(exc)
        except Exception as error:
            log.warning("dead-export hook failed (%s)", type(error).__name__)

    async def __call__(self, job: JobInfo, tenant_id: UUID, export_id: UUID) -> None:
        await self.run(job, tenant_id, export_id)

    async def run(self, job: JobInfo, tenant_id: UUID, export_id: UUID) -> str:
        """The export's outcome: `superseded`, `refused`, or the outbox row's status after
        this attempt (`delivered`, `dead`, a sheet row's `pending`). A transient webhook failure
        raises, so the queue retries."""
        with logs.bound(tenant_id=tenant_id, job_id=job.job_id):
            try:
                handed = await self._hand_off(tenant_id, export_id)
            except Exception as exc:
                final = not self.policy.will_retry(exc, job.attempt)
                if final and await self._fail(tenant_id, export_id, exc):
                    self._report_dead(exc)
                raise
            if isinstance(handed, str):
                return handed
            if handed.kind != "webhook" or handed.delivery_id is None:
                return "pending"
            doc, delivery_id = handed.document, handed.delivery_id
            with logs.bound(document_id=doc.id):
                try:
                    sent = await self._send(doc, delivery_id)
                except BaseException as error:
                    # Whatever failed, a database write around the send too: when the queue
                    # won't run it again, the row is dead, as the deliver stage does.
                    if not self.policy.will_retry(error, job.attempt):
                        await self._end(doc, export_id, delivery_id, error)
                    raise
                if isinstance(sent, str):
                    return sent
                if self.policy.will_retry(sent, job.attempt):
                    raise sent
                if not await self._end(doc, export_id, delivery_id, sent):
                    raise sent  # not recorded as dead: the job at least ends `failed`
                return "dead"

    async def _hand_off(self, tenant_id: UUID, export_id: UUID) -> _HandedOff | str:
        async with tenant_session(self.sessions, tenant_id) as session, session.begin():
            export = (
                await session.execute(
                    # Named columns: a column a later migration adds must not stop a push.
                    select(
                        exports.c.id,
                        exports.c.status,
                        exports.c.document_id,
                        exports.c.generation,
                        exports.c.destination_kind,
                        exports.c.destination_id,
                        exports.c.delivery_id,
                    )
                    .where(exports.c.id == export_id)
                    .with_for_update()
                )
            ).one_or_none()
            if export is None:
                raise PermanentError("export not visible under the job's tenant")
            # Closed for good: a stalled job ended by maintenance (`failed`) that resumes too.
            if export.status in ("refused", "superseded", "failed"):
                return str(export.status)
            # Shared lock: a reprocess (a new generation) waits for the hand-off to commit.
            row = (
                await session.execute(
                    select(*_DOC_COLUMNS)
                    .where(documents.c.id == export.document_id)
                    .with_for_update(read=True)
                )
            ).one()
            doc = Document(**{**row._asdict(), "generation": export.generation})
            if export.status == "handed_off":
                return _HandedOff(export.destination_kind, doc, export.delivery_id)
            if row.generation != export.generation:
                await self._close(session, export_id, "superseded", None)
                return "superseded"
            if row.position != PUSHABLE:
                await self._close(session, export_id, "refused", "NotDelivered")
                return "refused"
            return await self._hand_to(session, export, doc)

    async def _lock(self, session: AsyncSession, export_id: UUID) -> tuple[Any, bool]:
        """Lock the export (before its delivery row, as `intake_end_stalled_export` does): its
        row, and whether its end is still unreported. Maintenance claims the one report of an
        export whose job it ends as stalled (`exports.reported_dead_at`, migration 0040), so a
        run it thought lost doesn't report the same end again (follow-up 961). An export this
        tenant can't see has no claim: None, unreported."""
        found = (
            await session.execute(
                select(
                    exports.c.status,
                    exports.c.destination_kind,
                    exports.c.delivery_id,
                    exports.c.reported_dead_at,
                )
                .where(exports.c.id == export_id)
                .with_for_update()
            )
        ).one_or_none()
        return found, found is None or found.reported_dead_at is None

    async def _claim_report(self, session: AsyncSession, export_id: UUID) -> None:
        await session.execute(
            update(exports)
            .where(exports.c.id == export_id, exports.c.reported_dead_at.is_(None))
            .values(reported_dead_at=func.now())
        )

    async def _fail(self, tenant_id: UUID, export_id: UUID, exc: Exception) -> bool:
        """The export closed as `failed` when its hand-off won't be retried, so it never stays
        `queued`; one an earlier attempt handed off has its webhook row buried instead. Best
        effort (the error that got here is the one the queue records). Returns whether this run
        reports it: also when it could not be written, not when the row was delivered or is
        another plug's, whose exporter still sends it."""
        try:
            async with asyncio.timeout(10.0):
                async with tenant_session(self.sessions, tenant_id) as session, session.begin():
                    export, unreported = await self._lock(session, export_id)
                    if export is not None and export.status == "handed_off":
                        if export.destination_kind != "webhook" or export.delivery_id is None:
                            return False
                        if await self._bury_row(session, export.delivery_id) == "delivered":
                            return False
                    await session.execute(
                        update(exports)
                        .where(exports.c.id == export_id, exports.c.status == "queued")
                        .values(
                            status="failed",
                            error_class=_error_class(exc),
                            updated_at=func.now(),
                        )
                    )
                    await self._claim_report(session, export_id)
        except Exception as error:  # logged; the original error is raised
            log.error(
                "export not marked failed: %s",
                type(error).__name__,
                extra={"export_id": str(export_id)},
            )
            return True
        log.warning("export failed (%s)", type(exc).__name__, extra={"export_id": str(export_id)})
        return unreported

    async def _close(
        self, session: AsyncSession, export_id: UUID, outcome: str, error_class: str | None
    ) -> None:
        await session.execute(
            update(exports)
            .where(exports.c.id == export_id)
            .values(status=outcome, error_class=error_class, updated_at=func.now())
        )
        log.info("export %s (%s)", outcome, error_class or "-", extra={"export_id": str(export_id)})

    async def _hand_to(self, session: AsyncSession, export: Any, doc: Document) -> _HandedOff | str:
        """The connector of the export's kind takes the event into its outbox
        (`connectors.Connector.send`); the export records which row."""
        connector = CONNECTORS[export.destination_kind]
        try:
            # A savepoint: a refusal must leave the export's own update to commit.
            async with session.begin_nested():
                handed = await connector.send(
                    session, export.destination_id, doc, await build_event(session, doc)
                )
        except Refused as refused:
            await self._close(session, export.id, "refused", refused.error_class)
            return "refused"
        await session.execute(
            update(exports)
            .where(exports.c.id == export.id)
            .values(status="handed_off", updated_at=func.now(), **{handed.column: handed.row_id})
        )
        log.info(
            "export handed off (%s row %s)",
            export.destination_kind,
            handed.row_id,
            extra={"document_id": str(doc.id)},
        )
        return _HandedOff(export.destination_kind, doc, handed.row_id if handed.send_now else None)

    async def _send(self, doc: Document, delivery_id: UUID) -> str | Exception:
        """One attempt at the delivery row, if it isn't delivered: recorded as the deliver stage
        records its attempts. The outcome, or the error a failed attempt counts as."""
        async with tenant_session(self.sessions, doc.tenant_id) as session:
            row = (
                await session.execute(
                    select(
                        deliveries.c.status,
                        deliveries.c.event_id,
                        deliveries.c.body,
                        documents.c.generation.label("current_generation"),
                        webhook_endpoints.c.enabled,
                        webhook_endpoints.c.url,
                        webhook_secrets.c.secret,
                    )
                    .join(documents, documents.c.id == deliveries.c.document_id)
                    .join(webhook_endpoints, webhook_endpoints.c.id == deliveries.c.endpoint_id)
                    .outerjoin(
                        webhook_secrets, webhook_secrets.c.endpoint_id == deliveries.c.endpoint_id
                    )
                    .where(deliveries.c.id == delivery_id)
                )
            ).one_or_none()
        ctx = {"document_id": str(doc.id), "delivery_id": str(delivery_id)}
        if row is None:
            raise PermanentError("the delivery row or its endpoint is gone")
        if row.status == "delivered":
            return "delivered"
        if row.current_generation != doc.generation:
            # A reprocess after the hand-off: the old generation's output is not sent.
            log.info("export not sent: the document was reprocessed", extra=ctx)
            return "superseded"
        stage = DeliverStage(self.sessions, self.sender, self.policy)
        if row.secret is None:
            raise PermanentError("the endpoint has no signing secret")
        if not row.enabled:
            await stage._record(doc, delivery_id, SendResult(False, error_class="EndpointDisabled"))
            log.info("export not sent: endpoint disabled", extra=ctx)
            return "dead"
        try:
            result = await self.sender.send(row.url, row.secret, row.event_id, row.body.encode())
        except BaseException:
            interrupted = SendResult(False, error_class="Interrupted")
            await stage._quietly(doc, "record", stage._record(doc, delivery_id, interrupted))
            raise
        await stage._record(doc, delivery_id, result)
        log.info(
            "export attempt: %s (status %s, %s)",
            "delivered" if result.delivered else "failed",
            result.status_code,
            result.error_class or "ok",
            extra=ctx,
        )
        if result.delivered:
            return "delivered"
        if result.permanent:
            return PermanentError("the endpoint refused the delivery")
        return DeliveryFailed("the endpoint failed")

    async def _end(
        self, doc: Document, export_id: UUID, delivery_id: UUID, exc: BaseException
    ) -> bool:
        """The push won't be retried: its row `dead`, and one report, also when the row can't be
        written (a later push still sends it) or no longer exists. No report when a concurrent
        run delivered the row meanwhile, or when maintenance ended this job and reported it.
        False when the row could not be written: then the claim isn't either, and if the queue
        can't record this job's end in the same outage, maintenance ends it later and reports it
        a second time. A double report rather than a lost one."""
        ctx = {"document_id": str(doc.id), "delivery_id": str(delivery_id)}
        try:
            outcome, unreported = await self._bury(doc, export_id, delivery_id)
        except Exception as error:  # logged; the push's own error is the one reported
            log.error("export delivery not marked dead: %s", type(error).__name__, extra=ctx)
            self._report_dead(exc)
            return False
        if outcome != "delivered":
            log.warning("export delivery %s", outcome, extra=ctx)
            if unreported:
                self._report_dead(exc)
        return True

    async def _bury(self, doc: Document, export_id: UUID, delivery_id: UUID) -> tuple[str, bool]:
        """How the delivery row ends: `dead`, `delivered` (by another run) or `gone` (deleted
        since the hand-off); and whether that end was unreported until now."""
        async with asyncio.timeout(10.0):
            async with tenant_session(self.sessions, doc.tenant_id) as session, session.begin():
                _, unreported = await self._lock(session, export_id)
                outcome = await self._bury_row(session, delivery_id)
                if outcome != "delivered":
                    await self._claim_report(session, export_id)
        return outcome, unreported

    async def _bury_row(self, session: AsyncSession, delivery_id: UUID) -> str:
        await session.execute(
            update(deliveries)
            .where(
                deliveries.c.id == delivery_id,
                deliveries.c.status.in_(["pending", "failed"]),
            )
            .values(status="dead", updated_at=func.now())
        )
        row_status: str | None = (
            await session.execute(select(deliveries.c.status).where(deliveries.c.id == delivery_id))
        ).scalar_one_or_none()
        return row_status or "gone"
