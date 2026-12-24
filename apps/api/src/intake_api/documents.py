"""Document intake and reads (1.2). Every query runs in a tenant session, so RLS (ADR 0017)
decides what exists: another tenant's document is a 404, never a 403."""

import base64
import binascii
import logging
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, computed_field
from sqlalchemy import Select, func, insert, select, true, tuple_, update
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from intake_api.blobstore import (
    UPLOADS,
    BlobStore,
    BlobStoreError,
    BlobUnavailableError,
    blob_key,
    sha256_hex,
)
from intake_api.queue import enqueue, next_utc_midnight
from intake_api.schema import documents, stage_runs
from intake_api.settings import Settings, is_loopback
from intake_api.stages import ACTIVE_STAGES, RANK, STAGE_AT
from intake_api.tenancy import tenant_session
from intake_api.uploads import ACCEPTED_TYPES, clean_filename, sniff_content_type

log = logging.getLogger(__name__)
router = APIRouter(prefix="/documents", tags=["documents"])

# Room for multipart boundaries and headers on top of the file itself.
_MULTIPART_OVERHEAD = 64 * 1024


class DocumentOut(BaseModel):
    id: UUID
    source: str
    filename: str
    content_type: str
    size_bytes: int
    sha256: str
    position: str
    stage_status: str
    failed_stage: str | None
    generation: int
    rejected_reason: str | None
    is_public_sample: bool
    created_at: datetime
    updated_at: datetime
    # Only while `stage_status` is `waiting`: the error class of the stage's latest deferred run
    # (`SpendCapReached`, `ProviderUnavailableError` for HTTP 429) and when it was deferred.
    waiting_reason: str | None = None
    waiting_since: datetime | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def status_label(self) -> str:
        """The one word the UI shows (ADR 0012): a failing stage outranks the position."""
        return status_label(self.position, self.stage_status)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def resumes_after(self) -> datetime | None:
        """The earliest time a waiting document runs again, when it is known: a spend cap
        resumes after the next UTC midnight (plus up to 15 minutes of jitter). A quota's
        Retry-After is not stored, so null for it."""
        return resumes_after(self.waiting_reason, self.waiting_since)


_LABELS = {
    "received": "Received",
    "parsed": "Processing",
    "extracted": "Processing",
    "validated": "Processing",
    "needs_review": "Needs review",
    "accepted": "Accepted",
    "rejected": "Rejected",
    "delivered": "Delivered",
}


def resumes_after(waiting_reason: str | None, waiting_since: datetime | None) -> datetime | None:
    if waiting_reason == "SpendCapReached" and waiting_since is not None:
        return next_utc_midnight(waiting_since)
    return None


def status_label(position: str, stage_status: str) -> str:
    if stage_status == "retrying":
        return "Retrying"
    if stage_status == "waiting":
        # Deferred by a spend cap or a provider quota; resumes on its own (ADR 0015).
        return "Waiting"
    if stage_status == "dead":
        return "Failed"
    return _LABELS[position]


class DocumentPage(BaseModel):
    items: list[DocumentOut]
    # Opaque cursor: pass as `before` for the next page; null on the last page.
    next_before: str | None


def _cursor(doc: DocumentOut) -> str:
    raw = f"{doc.created_at.isoformat()}_{doc.id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _parse_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        created_at, doc_id = raw.rsplit("_", 1)
        parsed = datetime.fromisoformat(created_at)
        if parsed.tzinfo is None:
            raise ValueError("naive timestamp")
        return parsed, UUID(doc_id)
    except (ValueError, binascii.Error) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid cursor") from exc


_WAITING_FIELDS = ("waiting_reason", "waiting_since")
_COLUMNS = [documents.c[name] for name in DocumentOut.model_fields if name not in _WAITING_FIELDS]

# The latest deferred stage run of a waiting document's current stage and generation; no row
# for a document that isn't waiting. A lateral join, so a list page costs one query.
_LATEST_DEFERRAL = (
    select(stage_runs.c.error_class, stage_runs.c.finished_at)
    .where(
        documents.c.stage_status == "waiting",
        stage_runs.c.tenant_id == documents.c.tenant_id,
        stage_runs.c.document_id == documents.c.id,
        stage_runs.c.generation == documents.c.generation,
        stage_runs.c.stage == documents.c.failed_stage,
        stage_runs.c.outcome == "deferred",
    )
    .order_by(stage_runs.c.attempt.desc())
    .limit(1)
    .lateral("latest_deferral")
)


def _read_documents() -> Select[Any]:
    """Every DocumentOut field, the waiting reason included."""
    return select(
        *_COLUMNS,
        _LATEST_DEFERRAL.c.error_class.label("waiting_reason"),
        _LATEST_DEFERRAL.c.finished_at.label("waiting_since"),
    ).select_from(documents.outerjoin(_LATEST_DEFERRAL, true()))


def current_tenant(request: Request) -> UUID:
    """The caller's tenant. Until API keys (S5.4) it is the configured local dev tenant, served
    only to loopback clients and never to another web page's cross-origin request: a form on
    any site can POST to 127.0.0.1 without a CORS preflight, but the browser names its Origin."""
    settings: Settings = request.app.state.settings
    if settings.dev_tenant_id is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "authentication required")
    client = request.client.host if request.client else ""
    if not is_loopback(client):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "authentication required")
    origin = request.headers.get("origin")
    if origin is not None and origin not in settings.allowed_origins:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "origin not allowed")
    return settings.dev_tenant_id


Tenant = Annotated[UUID, Depends(current_tenant)]


def _unavailable(what: str) -> HTTPException:
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"{what} unavailable, retry later")


def _db_error(exc: DBAPIError, action: str) -> HTTPException:
    """Connection and timeout problems are transient (503). Anything else, such as a refused
    insert (RLS policy, missing tenant row), is a server-side bug or misconfiguration: 500, and
    never "retry later", so a data-handling guard firing doesn't look like an outage."""
    if isinstance(exc, (OperationalError, InterfaceError)):
        log.warning("%s: database unavailable: %s", action, type(exc.orig).__name__)
        return _unavailable("database")
    log.error("%s: database refused the request: %s", action, type(exc.orig).__name__)
    return HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "server configuration error")


_UPLOAD_BODY: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {"file": {"type": "string", "format": "binary"}},
                }
            }
        },
    }
}


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=_UPLOAD_BODY,
    responses={
        411: {"description": "Content-Length header required"},
        413: {"description": "File larger than the upload cap"},
        415: {"description": "Not a PDF, PNG, JPEG, TIFF or WebP file"},
        503: {"description": "Object store or database unavailable; nothing was created"},
    },
)
async def upload(request: Request, response: Response, tenant_id: Tenant) -> DocumentOut:
    """Store one uploaded file and create its document at position `received`."""
    settings: Settings = request.app.state.settings
    data, filename = await _read_single_file(request, settings.upload_max_bytes)

    content_type = sniff_content_type(data)
    if content_type is None:
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            f"unsupported file type; accepted: {', '.join(sorted(ACCEPTED_TYPES))}",
        )
    sha256 = sha256_hex(data)
    key = blob_key(tenant_id, sha256)

    # The file is stored before the row exists, so a document never points at a missing file.
    # If the insert then fails, the object is an orphan that a later upload of the same file
    # reuses (same key); it is never visible without a row.
    store: BlobStore = request.app.state.blobstore
    try:
        await store.put(UPLOADS, key, data, content_type)
    except BlobUnavailableError as exc:
        log.warning("upload: object store unavailable: %s", exc)
        raise _unavailable("object store") from exc
    except BlobStoreError as exc:
        log.error("upload: object store refused the put: %s", exc)
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "server configuration error"
        ) from exc

    try:
        async with (
            tenant_session(request.app.state.sessions, tenant_id) as session,
            session.begin(),
        ):
            row = (
                await session.execute(
                    insert(documents)
                    .values(
                        tenant_id=tenant_id,
                        source="upload",
                        filename=clean_filename(filename),
                        content_type=content_type,
                        size_bytes=len(data),
                        sha256=sha256,
                        object_key=key,
                    )
                    .returning(*_COLUMNS)
                )
            ).one()
            # Same transaction: the document and its parse job exist together or not at all.
            await enqueue(session, "parse", row.id, row.generation)
    except DBAPIError as exc:
        raise _db_error(exc, "upload") from exc

    document = DocumentOut.model_validate(row._asdict())
    response.headers["Location"] = f"/documents/{document.id}"
    log.info("document received", extra={"document_id": str(document.id)})
    return document


async def _read_single_file(request: Request, max_bytes: int) -> tuple[bytes, str | None]:
    # The body is size-checked before it is parsed: FastAPI would otherwise spool all of it.
    declared = request.headers.get("content-length")
    if declared is None:
        raise HTTPException(status.HTTP_411_LENGTH_REQUIRED, "Content-Length header required")
    try:
        declared_bytes = int(declared)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid Content-Length") from exc
    if declared_bytes > max_bytes + _MULTIPART_OVERHEAD:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, f"upload cap is {max_bytes} bytes")
    if not request.headers.get("content-type", "").startswith("multipart/form-data"):
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "send multipart/form-data")

    form = await request.form(max_files=1, max_fields=1)
    try:
        upload = form.get("file")
        if not isinstance(upload, UploadFile):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "form field `file` missing")
        data = await upload.read(max_bytes + 1)
        filename = upload.filename
    finally:
        await form.close()
    if len(data) > max_bytes:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, f"upload cap is {max_bytes} bytes")
    if not data:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "file is empty")
    return data, filename


@router.get("", responses={503: {"description": "Database unavailable"}})
async def list_documents(
    request: Request,
    tenant_id: Tenant,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: Annotated[str | None, Query(description="next_before from the last page")] = None,
) -> DocumentPage:
    """Newest first (the inbox index, ADR 0017). Keyset pagination on (created_at, id), so
    documents created in one transaction (same timestamp) are neither skipped nor repeated."""
    query = (
        _read_documents()
        .order_by(documents.c.created_at.desc(), documents.c.id.desc())
        .limit(limit + 1)
    )
    if before is not None:
        created_at, doc_id = _parse_cursor(before)
        query = query.where(tuple_(documents.c.created_at, documents.c.id) < (created_at, doc_id))
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            rows = (await session.execute(query)).all()
    except DBAPIError as exc:
        raise _db_error(exc, "list") from exc
    items = [DocumentOut.model_validate(r._asdict()) for r in rows[:limit]]
    next_before = _cursor(items[-1]) if len(rows) > limit else None
    return DocumentPage(items=items, next_before=next_before)


@router.get("/{document_id}", responses={404: {}, 503: {"description": "Database unavailable"}})
async def get_document(request: Request, tenant_id: Tenant, document_id: UUID) -> DocumentOut:
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            row = (
                await session.execute(_read_documents().where(documents.c.id == document_id))
            ).one_or_none()
    except DBAPIError as exc:
        raise _db_error(exc, "get") from exc
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "document not found")
    return DocumentOut.model_validate(row._asdict())


class RetryRequest(BaseModel):
    generation: int


class ReprocessRequest(BaseModel):
    # received: parse again; parsed: extract again from the current parse output.
    from_position: Literal["received", "parsed"]
    # The generation the operator was looking at; a stale request is refused (409).
    generation: int


async def _conflict_or_missing(session: AsyncSession, document_id: UUID, why: str) -> HTTPException:
    exists = (
        await session.execute(select(documents.c.id).where(documents.c.id == document_id))
    ).one_or_none()
    if exists is None:
        return HTTPException(status.HTTP_404_NOT_FOUND, "document not found")
    return HTTPException(status.HTTP_409_CONFLICT, why)


@router.post("/{document_id}/retry", responses={404: {}, 409: {}, 503: {}})
async def retry_stage(
    request: Request, tenant_id: Tenant, document_id: UUID, body: RetryRequest
) -> DocumentOut:
    """Run a dead stage again (ADR 0012: only a manual retry moves a dead stage). A `waiting`
    stage is refused (409): it already has a job scheduled and resumes on its own, and running
    it now would hit the same cap or quota. Reprocess still works on it: the new generation
    supersedes the scheduled job."""
    try:
        async with (
            tenant_session(request.app.state.sessions, tenant_id) as session,
            session.begin(),
        ):
            row = (
                await session.execute(
                    update(documents)
                    .where(
                        documents.c.id == document_id,
                        documents.c.generation == body.generation,
                        documents.c.stage_status == "dead",
                        documents.c.position.in_(
                            [p for p, st in STAGE_AT.items() if st in ACTIVE_STAGES]
                        ),
                    )
                    .values(stage_status="ok", failed_stage=None, updated_at=func.now())
                    .returning(*_COLUMNS)
                )
            ).one_or_none()
            if row is None:
                raise await _conflict_or_missing(
                    session, document_id, "no failed stage at that generation"
                )
            await enqueue(session, STAGE_AT[row.position], document_id, row.generation)
    except DBAPIError as exc:
        raise _db_error(exc, "retry") from exc
    log.info("stage retried by operator", extra={"document_id": str(document_id)})
    return DocumentOut.model_validate(row._asdict())


@router.post("/{document_id}/reprocess", responses={404: {}, 409: {}, 503: {}})
async def reprocess(
    request: Request, tenant_id: Tenant, document_id: UUID, body: ReprocessRequest
) -> DocumentOut:
    """Send a document back to `received` or `parsed` as a new generation (ADR 0012): jobs of
    the old generation become superseded and store nothing."""
    guard = [documents.c.id == document_id, documents.c.generation == body.generation]
    if body.from_position == "parsed":
        # Only a document that was parsed has a parse output to extract from.
        guard.append(documents.c.position.in_([p for p, r in RANK.items() if r >= RANK["parsed"]]))
    try:
        async with (
            tenant_session(request.app.state.sessions, tenant_id) as session,
            session.begin(),
        ):
            row = (
                await session.execute(
                    update(documents)
                    .where(*guard)
                    .values(
                        generation=documents.c.generation + 1,
                        position=body.from_position,
                        stage_status="ok",
                        failed_stage=None,
                        rejected_reason=None,
                        updated_at=func.now(),
                    )
                    .returning(*_COLUMNS)
                )
            ).one_or_none()
            if row is None:
                raise await _conflict_or_missing(
                    session, document_id, "stale generation, or nothing to reprocess from"
                )
            await enqueue(session, STAGE_AT[body.from_position], document_id, row.generation)
    except DBAPIError as exc:
        raise _db_error(exc, "reprocess") from exc
    log.info("document reprocessed", extra={"document_id": str(document_id)})
    return DocumentOut.model_validate(row._asdict())
