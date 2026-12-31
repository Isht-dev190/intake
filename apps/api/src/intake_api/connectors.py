"""Output connectors (6.6; ADR 0026): every place a delivered document's output can go.

One event leaves Intake, the output contract (`intake_schemas.events.DocumentAcceptedEvent`):
the socket. Each connector is a plug that carries it somewhere, and implements `Connector`:

- `kind`, its name, as `exports.destination_kind` and `GET /destinations` show it;
- `config`, the shape of what a tenant sets to add one (its route takes it);
- `credential`, where its credential lives: always the deliver service (CLAUDE.md §8), never the
  API, the parser or the MCP server;
- `destinations(session)`, the tenant's destinations of this kind (API side, RLS);
- `send(session, destination_id, doc, event)`, deliver side: hand the event to the plug's own
  outbox for that destination. Idempotent on the event's delivery id (`event.id`, one per
  document generation): a second send finds the row written first and re-arms it if it went
  dead. A destination gone or disabled raises `Refused` (permanent); a database error is
  temporary (the queue retries the job).

The network call itself stays where it already was, behind the outbox: the webhook sender
(`deliver.WebhookSender`, sent by the export job or the deliver stage), the Sheets exporter and
the Drive output exporter (`intake-worker sheets`), each with its own retries, backoff and dead
letter. Webhooks are the generic plug: anything that takes a signed HTTPS POST can plug in
(`docs/outputs.md`). Other plugs (a CRM, a receiver's own system) are added as connectors here,
with their delivery-time writer added to `DeliverStageWithConnectors`.
"""

import json
from dataclasses import dataclass
from typing import ClassVar, Final, Literal, Protocol
from uuid import UUID

import httpx
from pydantic import BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from intake_api import drive_output
from intake_api.deliver import EVENT_TYPE
from intake_api.queue import PermanentError
from intake_api.schema import (
    deliveries,
    drive_outputs,
    sheet_exports,
    sheets_targets,
    webhook_endpoints,
)
from intake_api.sheets import DeliverStageWithSheets, SheetIn, row_cells, row_key
from intake_api.stages import Document, StageJob, StageResult
from intake_api.webhooks import EndpointIn
from intake_schemas.events import DocumentAcceptedEvent, event_json

Kind = Literal["webhook", "sheets", "drive"]
OutboxColumn = Literal["delivery_id", "sheet_export_id", "drive_file_id"]


class Refused(PermanentError):
    """The destination can't take the event now: gone, or disabled. `error_class` is stored."""

    def __init__(self, error_class: str) -> None:
        super().__init__(error_class)
        self.error_class = error_class


@dataclass(frozen=True)
class Destination:
    id: UUID
    kind: Kind
    # The tenant's own text or an endpoint's host: never a URL path, query or credential.
    label: str
    status: str | None = None


@dataclass(frozen=True)
class HandOff:
    """Where the event now waits: the outbox row, and whether the caller sends it now (a
    webhook, through the deliver sender) or the plug's exporter does."""

    column: OutboxColumn
    row_id: UUID
    send_now: bool


class Connector(Protocol):
    kind: ClassVar[Kind]
    config: ClassVar[type[BaseModel]]
    credential: ClassVar[str]

    async def destinations(self, session: AsyncSession) -> list[Destination]: ...

    async def send(
        self,
        session: AsyncSession,
        destination_id: UUID,
        doc: Document,
        event: DocumentAcceptedEvent,
    ) -> HandOff: ...


def _host(url: str) -> str:
    try:
        return httpx.URL(url).host or "webhook"
    except httpx.InvalidURL:
        return "webhook"


class WebhookConnector:
    """A signed HTTPS POST of the event (Standard Webhooks, ADR 0018): the generic plug."""

    kind: ClassVar[Kind] = "webhook"
    config: ClassVar[type[BaseModel]] = EndpointIn
    credential: ClassVar[str] = "webhook_secrets, read by the deliver service only"

    async def destinations(self, session: AsyncSession) -> list[Destination]:
        rows = await session.execute(
            select(webhook_endpoints.c.id, webhook_endpoints.c.url)
            .where(webhook_endpoints.c.enabled)
            .order_by(webhook_endpoints.c.created_at, webhook_endpoints.c.id)
        )
        return [Destination(r.id, "webhook", _host(r.url)) for r in rows]

    async def send(
        self,
        session: AsyncSession,
        destination_id: UUID,
        doc: Document,
        event: DocumentAcceptedEvent,
    ) -> HandOff:
        enabled = (
            await session.execute(
                select(webhook_endpoints.c.enabled).where(webhook_endpoints.c.id == destination_id)
            )
        ).scalar_one_or_none()
        if enabled is None:
            raise Refused("DestinationGone")
        if not enabled:
            raise Refused("DestinationDisabled")
        mine = [
            deliveries.c.document_id == doc.id,
            deliveries.c.generation == doc.generation,
            deliveries.c.endpoint_id == destination_id,
        ]
        row_id = (await session.execute(select(deliveries.c.id).where(*mine))).scalar_one_or_none()
        if row_id is None:
            await session.execute(
                insert(deliveries)
                .values(
                    tenant_id=doc.tenant_id,
                    document_id=doc.id,
                    generation=doc.generation,
                    endpoint_id=destination_id,
                    event_id=event.id,
                    event_type=EVENT_TYPE,
                    body=event_json(event),
                )
                .on_conflict_do_nothing(index_elements=["document_id", "generation", "endpoint_id"])
            )
            row_id = (await session.execute(select(deliveries.c.id).where(*mine))).scalar_one()
        return HandOff("delivery_id", row_id, send_now=True)


class SheetsConnector:
    """One row per event in the app's own Google Sheet (ADR 0025)."""

    kind: ClassVar[Kind] = "sheets"
    config: ClassVar[type[BaseModel]] = SheetIn
    credential: ClassVar[str] = "sheets_tokens, read by the deliver service only"

    async def destinations(self, session: AsyncSession) -> list[Destination]:
        rows = await session.execute(
            select(sheets_targets.c.id, sheets_targets.c.sheet_title, sheets_targets.c.status)
        )
        return [Destination(r.id, "sheets", r.sheet_title, r.status) for r in rows]

    async def send(
        self,
        session: AsyncSession,
        destination_id: UUID,
        doc: Document,
        event: DocumentAcceptedEvent,
    ) -> HandOff:
        target = (
            await session.execute(
                select(sheets_targets.c.id).where(sheets_targets.c.id == destination_id)
            )
        ).scalar_one_or_none()
        if target is None:
            raise Refused("DestinationGone")
        mine = [
            sheet_exports.c.target_id == target,
            sheet_exports.c.document_id == doc.id,
            sheet_exports.c.generation == doc.generation,
        ]
        existing = (
            await session.execute(select(sheet_exports.c.id, sheet_exports.c.status).where(*mine))
        ).one_or_none()
        if existing is None:
            await session.execute(
                insert(sheet_exports)
                .values(
                    tenant_id=doc.tenant_id,
                    target_id=target,
                    document_id=doc.id,
                    generation=doc.generation,
                    row_key=row_key(doc.id, doc.generation),
                    cells=row_cells(json.loads(event_json(event))),
                )
                .on_conflict_do_nothing(index_elements=["target_id", "document_id", "generation"])
            )
            existing = (
                await session.execute(
                    select(sheet_exports.c.id, sheet_exports.c.status).where(*mine)
                )
            ).one()
        if existing.status == "dead":
            # The row's dead letter, sent again on this request; the exporter's key check keeps
            # a row Google already has from being appended twice.
            await session.execute(
                update(sheet_exports)
                .where(sheet_exports.c.id == existing.id, sheet_exports.c.status == "dead")
                .values(status="pending", updated_at=func.now())
            )
        return HandOff("sheet_export_id", existing.id, send_now=False)


class DriveConnector:
    """One JSON file per event in a Drive folder the app creates (`intake_api.drive_output`)."""

    kind: ClassVar[Kind] = "drive"
    config: ClassVar[type[BaseModel]] = drive_output.OutputIn
    credential: ClassVar[str] = "the Sheets connection's sheets_tokens (drive.file), deliver only"

    async def destinations(self, session: AsyncSession) -> list[Destination]:
        rows = await session.execute(
            select(drive_outputs.c.id, drive_outputs.c.folder_name, drive_outputs.c.status)
        )
        return [Destination(r.id, "drive", r.folder_name, r.status) for r in rows]

    async def send(
        self,
        session: AsyncSession,
        destination_id: UUID,
        doc: Document,
        event: DocumentAcceptedEvent,
    ) -> HandOff:
        output = (
            await session.execute(
                select(drive_outputs.c.id).where(drive_outputs.c.id == destination_id)
            )
        ).scalar_one_or_none()
        if output is None:
            raise Refused("DestinationGone")
        row_id = await drive_output.hand_off(session, output, doc, event_json(event))
        return HandOff("drive_file_id", row_id, send_now=False)


CONNECTORS: Final[dict[Kind, Connector]] = {
    c.kind: c for c in (WebhookConnector(), SheetsConnector(), DriveConnector())
}


async def all_destinations(session: AsyncSession) -> list[Destination]:
    """Every registered plug's destinations for the session's tenant, in registry order."""
    found: list[Destination] = []
    for connector in CONNECTORS.values():
        found.extend(await connector.destinations(session))
    return found


@dataclass(frozen=True)
class DeliverStageWithConnectors(DeliverStageWithSheets):
    """The deliver stage (ADR 0018) with every outbox written before the webhooks are sent: the
    Drive output's file, then the Sheets row (ADR 0025), then the webhook rows. These writers are
    each plug's own (not `Connector.send`); they find the row a push writes, and a push finds
    theirs. A failed write (a database error) fails the run before any webhook is sent."""

    async def __call__(self, job: StageJob) -> StageResult:
        await drive_output.write_outbox(self.sessions, job.document)
        return await super().__call__(job)
