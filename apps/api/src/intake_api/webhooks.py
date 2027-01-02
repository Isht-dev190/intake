"""Webhook endpoint management and the delivery log (6.1; ADR 0018).

- Creating an endpoint returns its signing secret once. The API can insert a secret but never
  read one back (migration 0007); only the deliver worker reads secrets.
- URLs get the checks that need no DNS here (https, no credentials, a DNS-name host or an
  allowed IP literal), so a bad one fails early, and are stored normalised; delivery checks
  every attempt again, after resolving the host.
- Endpoints are disabled, never deleted, so the delivery log keeps its endpoint.
- The cap on enabled endpoints is counted under a transaction-scoped advisory lock per tenant,
  so concurrent creates can't pass it together (an advisory lock needs no table privilege).
- `WebhookSettings` are loaded once, when the app starts (this router's lifespan, merged into
  the app's): a bad combination, such as loopback allowed without a port list, stops the API at
  startup as it stops the deliver worker, rather than failing every create (follow-up 94).
- Logs carry IDs only: never a URL or a secret.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, FastAPI, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, insert, literal, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from intake_api.deliver import (
    MAX_ENDPOINTS,
    MAX_URL_LENGTH,
    UrlRefused,
    WebhookSettings,
    check_url,
    new_secret,
)
from intake_api.documents import Tenant, _db_error
from intake_api.schema import deliveries, documents, webhook_endpoints, webhook_secrets
from intake_api.tenancy import tenant_session

log = logging.getLogger(__name__)


@asynccontextmanager
async def _load_settings(app: FastAPI) -> AsyncIterator[None]:
    """Read `INTAKE_WEBHOOK_*` once at startup; a `ValidationError` here stops the app."""
    app.state.webhook_settings = WebhookSettings()
    yield


router = APIRouter(tags=["webhooks"], lifespan=_load_settings)

_ENDPOINT_COLUMNS = [
    webhook_endpoints.c.id,
    webhook_endpoints.c.url,
    webhook_endpoints.c.enabled,
    webhook_endpoints.c.created_at,
    webhook_endpoints.c.disabled_at,
]


# The advisory-lock key space of the endpoint cap: one key per tenant, hashed from this prefix
# and the tenant ID. Two tenants sharing a hash only wait for each other.
_CAP_LOCK = "intake.webhook_endpoints.cap:"


async def _lock_endpoint_cap(session: AsyncSession, tenant_id: UUID) -> None:
    """Serialise this tenant's endpoint creates until the transaction ends."""
    key = func.hashtextextended(literal(_CAP_LOCK + str(tenant_id)), 0)
    await session.execute(select(func.pg_advisory_xact_lock(key)))


class EndpointIn(BaseModel):
    url: str = Field(min_length=1, max_length=MAX_URL_LENGTH)


class EndpointOut(BaseModel):
    id: UUID
    url: str
    enabled: bool
    created_at: datetime
    disabled_at: datetime | None


class EndpointCreated(EndpointOut):
    # Shown once: it can't be read back. Receivers verify `webhook-signature` with it.
    secret: str


class DeliveryOut(BaseModel):
    id: UUID
    endpoint_id: UUID
    generation: int
    event_id: str
    event_type: str
    status: str
    attempts: int
    last_status_code: int | None
    last_error_class: str | None
    created_at: datetime
    last_attempt_at: datetime | None
    delivered_at: datetime | None


@router.post(
    "/webhooks",
    status_code=status.HTTP_201_CREATED,
    responses={409: {}, 422: {}, 503: {"description": "Database unavailable"}},
)
async def create_endpoint(request: Request, tenant_id: Tenant, body: EndpointIn) -> EndpointCreated:
    """Register an endpoint for `document.accepted` events; the signing secret is returned once.

    Every receipt value in an event (item names, amounts, any string) was read from a document
    and is **untrusted text**, reviewed or not: the signature proves the event came from Intake,
    not that its values are safe. Treat them as data: escape them before rendering as HTML,
    neutralise spreadsheet formulas, and never pass them to an LLM as instructions.
    """
    try:
        # Stored normalised (scheme and host in lower case, the host IDNA-encoded), as sent.
        webhooks: WebhookSettings = request.app.state.webhook_settings
        url = check_url(
            body.url,
            allow_loopback=webhooks.allow_loopback,
            loopback_ports=webhooks.allowed_loopback_ports,
        ).url
    except UrlRefused as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    secret = new_secret()
    try:
        async with (
            tenant_session(request.app.state.sessions, tenant_id) as session,
            session.begin(),
        ):
            # Held to the commit: the count and the insert are one step for this tenant.
            await _lock_endpoint_cap(session, tenant_id)
            enabled = (
                await session.execute(
                    select(func.count())
                    .select_from(webhook_endpoints)
                    .where(webhook_endpoints.c.enabled)
                )
            ).scalar_one()
            if enabled >= MAX_ENDPOINTS:
                raise HTTPException(
                    status.HTTP_409_CONFLICT, f"at most {MAX_ENDPOINTS} enabled endpoints"
                )
            row = (
                await session.execute(
                    insert(webhook_endpoints)
                    .values(tenant_id=tenant_id, url=url)
                    .returning(*_ENDPOINT_COLUMNS)
                )
            ).one()
            await session.execute(
                insert(webhook_secrets).values(
                    endpoint_id=row.id, tenant_id=tenant_id, secret=secret
                )
            )
    except DBAPIError as exc:
        raise _db_error(exc, "create webhook endpoint") from exc
    log.info("webhook endpoint created", extra={"endpoint_id": str(row.id)})
    return EndpointCreated(**row._asdict(), secret=secret)


@router.get("/webhooks", responses={503: {"description": "Database unavailable"}})
async def list_endpoints(request: Request, tenant_id: Tenant) -> list[EndpointOut]:
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            rows = (
                await session.execute(
                    select(*_ENDPOINT_COLUMNS).order_by(
                        webhook_endpoints.c.created_at, webhook_endpoints.c.id
                    )
                )
            ).all()
    except DBAPIError as exc:
        raise _db_error(exc, "list webhook endpoints") from exc
    return [EndpointOut(**r._asdict()) for r in rows]


@router.post("/webhooks/{endpoint_id}/disable", responses={404: {}, 503: {}})
async def disable_endpoint(request: Request, tenant_id: Tenant, endpoint_id: UUID) -> EndpointOut:
    """Stop sending to an endpoint. Its pending deliveries are skipped; idempotent."""
    try:
        async with (
            tenant_session(request.app.state.sessions, tenant_id) as session,
            session.begin(),
        ):
            await session.execute(
                update(webhook_endpoints)
                .where(webhook_endpoints.c.id == endpoint_id, webhook_endpoints.c.enabled)
                .values(enabled=False, disabled_at=func.now())
            )
            row = (
                await session.execute(
                    select(*_ENDPOINT_COLUMNS).where(webhook_endpoints.c.id == endpoint_id)
                )
            ).one_or_none()
    except DBAPIError as exc:
        raise _db_error(exc, "disable webhook endpoint") from exc
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "endpoint not found")
    log.info("webhook endpoint disabled", extra={"endpoint_id": str(endpoint_id)})
    return EndpointOut(**row._asdict())


@router.get(
    "/documents/{document_id}/deliveries",
    responses={404: {}, 503: {"description": "Database unavailable"}},
)
async def list_deliveries(
    request: Request, tenant_id: Tenant, document_id: UUID
) -> list[DeliveryOut]:
    """The document's delivery log, every generation, oldest first. Bodies are not returned:
    they are the document's result, which `GET /documents/{id}/result` serves."""
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            exists = (
                await session.execute(select(documents.c.id).where(documents.c.id == document_id))
            ).one_or_none()
            if exists is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "document not found")
            rows = (
                await session.execute(
                    select(*(deliveries.c[f] for f in DeliveryOut.model_fields))
                    .where(deliveries.c.document_id == document_id)
                    .order_by(deliveries.c.generation, deliveries.c.created_at, deliveries.c.id)
                )
            ).all()
    except DBAPIError as exc:
        raise _db_error(exc, "list deliveries") from exc
    return [DeliveryOut(**r._asdict()) for r in rows]
