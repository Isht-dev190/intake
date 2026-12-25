"""Document intake and reads (1.2). Every query runs in a tenant session, so RLS (ADR 0017)
decides what exists: another tenant's document is a 404, never a 403.

An upload may carry an `Idempotency-Key` header (follow-up 83; the IETF httpapi
idempotency-key draft): the key is stored on the document, unique per tenant. A retry with the
same key and the same bytes gets the original document back (200, `Idempotent-Replayed: true`)
and creates no second document or parse job; the same key with other bytes is refused (422, as
the draft recommends for a reused key with a different payload). Concurrent requests with one
key are settled by the unique index (`INSERT ... ON CONFLICT DO NOTHING`), not by a
check-then-insert. Without the header nothing changes.

Keys are scoped to the tenant, not to the API key or client (unlike the draft's per-client
scope): two integrations of one tenant that both send `upload-1` share it, and the second gets
the first's document (same bytes) or a 422 (other bytes). Clients should send a UUID per upload.
Chosen for now so that a client that rotates its API key mid-retry still replays; recorded with
key expiry in follow-up 90."""

import base64
import binascii
import logging
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, computed_field
from sqlalchemy import Select, func, select, true, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.datastructures import UploadFile

from intake_api.apikeys import authenticate
from intake_api.blobstore import (
    UPLOADS,
    BlobStore,
    BlobStoreError,
    BlobUnavailableError,
    blob_key,
    sha256_hex,
)
from intake_api.queue import enqueue, next_utc_midnight
from intake_api.ratelimit import enforce_write_limit, write_slot
from intake_api.schema import documents, review_tasks, stage_runs
from intake_api.settings import Settings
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


async def current_tenant(request: Request) -> UUID:
    """The caller's tenant: from its API key, or with no key the loopback dev tenant when it is
    configured (ADR 0019). Every router takes it through `Tenant`."""
    return await authenticate(request)


Tenant = Annotated[UUID, Depends(current_tenant)]


async def write_tenant(request: Request, tenant_id: Tenant) -> AsyncIterator[UUID]:
    """The caller's tenant, for a request that creates documents: also counted against the
    caller's and the tenant's write limits (a 429 once over), and holding one of the process's
    write slots for the whole request (a 503 if none is free; `intake_api.ratelimit`). Runs
    before the body is read, so a refused request never buffers its file."""
    await enforce_write_limit(request, tenant_id)
    async with write_slot(request):
        yield tenant_id


WriteTenant = Annotated[UUID, Depends(write_tenant)]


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


IDEMPOTENCY_KEY = "Idempotency-Key"
REPLAYED = "Idempotent-Replayed"
# Keys the API derives itself (email intake, `intake_api.email_intake`). A client key with this
# prefix is refused, so a client can't occupy the slot of an email attachment.
RESERVED_KEY_PREFIX = "email:"

IdempotencyKey = Annotated[
    str | None,
    Header(
        alias=IDEMPOTENCY_KEY,
        min_length=1,
        max_length=255,
        pattern=r"^[\x20-\x7e]+$",
        description="Optional; 1-255 printable ASCII. A retry with the same key and the same"
        " file returns the original document (200) instead of creating another. Keys are unique"
        " per tenant, shared by all its API keys and clients: send a UUID per upload.",
    ),
]


def _replay(document: DocumentOut, sha256: str, response: Response) -> DocumentOut:
    """The document an earlier upload with this key created, if it holds these bytes."""
    if document.sha256 != sha256:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"{IDEMPOTENCY_KEY} was already used for a different file",
        )
    response.status_code = status.HTTP_200_OK
    response.headers[REPLAYED] = "true"
    response.headers["Location"] = f"/documents/{document.id}"
    log.info("document upload replayed", extra={"document_id": str(document.id)})
    return document


async def _keyed(session: AsyncSession, key: str) -> DocumentOut | None:
    row = (
        await session.execute(_read_documents().where(documents.c.idempotency_key == key))
    ).one_or_none()
    return None if row is None else DocumentOut.model_validate(row._asdict())


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=_UPLOAD_BODY,
    responses={
        200: {
            "description": f"Replay: an earlier upload with this {IDEMPOTENCY_KEY} and the same"
            f" file created this document; `{REPLAYED}: true`",
            "model": DocumentOut,
        },
        411: {"description": "Content-Length header required"},
        413: {"description": "File larger than the upload cap"},
        415: {"description": "Not a PDF, PNG, JPEG, TIFF or WebP file"},
        422: {"description": f"Invalid {IDEMPOTENCY_KEY}, or the key was used for another file"},
        429: {"description": "Over the caller's or the tenant's write limit; see Retry-After"},
        503: {
            "description": "Object store or database unavailable, or every write slot busy"
            " (Retry-After); nothing was created"
        },
    },
)
async def upload(
    request: Request,
    response: Response,
    tenant_id: WriteTenant,
    idempotency_key: IdempotencyKey = None,
) -> DocumentOut:
    """Store one uploaded file and create its document at position `received`."""
    if len(request.headers.getlist(IDEMPOTENCY_KEY)) > 1:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"send one {IDEMPOTENCY_KEY} header"
        )
    if idempotency_key is not None and idempotency_key.startswith(RESERVED_KEY_PREFIX):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"{IDEMPOTENCY_KEY} may not start with {RESERVED_KEY_PREFIX!r}",
        )
    settings: Settings = request.app.state.settings
    data, filename = await _read_single_file(request, settings.upload_max_bytes)

    content_type = sniff_content_type(data)
    if content_type is None:
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            f"unsupported file type; accepted: {', '.join(sorted(ACCEPTED_TYPES))}",
        )
    document, created = await store_document(
        request.app.state.sessions,
        request.app.state.blobstore,
        tenant_id,
        data,
        content_type,
        filename=filename,
        source="upload",
        idempotency_key=idempotency_key,
    )
    if not created:
        return _replay(document, sha256_hex(data), response)
    response.headers["Location"] = f"/documents/{document.id}"
    log.info("document received", extra={"document_id": str(document.id)})
    return document


async def store_document(
    sessions: async_sessionmaker[AsyncSession],
    store: BlobStore,
    tenant_id: UUID,
    data: bytes,
    content_type: str,
    *,
    filename: str | None,
    source: str,
    idempotency_key: str | None,
) -> tuple[DocumentOut, bool]:
    """Store a file whose type was already sniffed and create its document at `received` with
    its parse job (shared by uploads and email intake). Returns the document and whether this
    call created it: with an idempotency key that a document already holds, that document is
    returned instead (created False, the file not stored again) and the caller checks its bytes.
    Raises HTTPException 503 (store or database unavailable) or 500 (refused)."""
    sha256 = sha256_hex(data)
    key = blob_key(tenant_id, sha256)

    if idempotency_key is not None:
        # A retry of a finished upload: answered without storing the file again. Two requests
        # racing past this read are settled by the unique index below.
        try:
            async with tenant_session(sessions, tenant_id) as session:
                earlier = await _keyed(session, idempotency_key)
        except DBAPIError as exc:
            raise _db_error(exc, source) from exc
        if earlier is not None:
            return earlier, False

    # The file is stored before the row exists, so a document never points at a missing file.
    # If the insert then fails, or loses an Idempotency-Key race with other bytes, the object is
    # an orphan: never visible without a row, reused by a later upload of the same file (same
    # key), and otherwise for the maintenance orphan sweep after its grace period
    # (`maintenance.sweep_orphans`; not scheduled until follow-up 18 closes).
    try:
        await store.put(UPLOADS, key, data, content_type)
    except BlobUnavailableError as exc:
        log.warning("%s: object store unavailable: %s", source, exc)
        raise _unavailable("object store") from exc
    except BlobStoreError as exc:
        log.error("%s: object store refused the put: %s", source, exc)
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "server configuration error"
        ) from exc

    statement = insert(documents).values(
        tenant_id=tenant_id,
        source=source,
        filename=clean_filename(filename),
        content_type=content_type,
        size_bytes=len(data),
        sha256=sha256,
        object_key=key,
        idempotency_key=idempotency_key,
    )
    if idempotency_key is not None:
        # A concurrent insert with the same key waits on the unique index; once that one
        # commits this inserts nothing, and the next statement (READ COMMITTED: a new
        # snapshot) reads the winner's document.
        statement = statement.on_conflict_do_nothing(
            index_elements=[documents.c.tenant_id, documents.c.idempotency_key],
            index_where=documents.c.idempotency_key.is_not(None),
        )
    earlier = None
    try:
        async with tenant_session(sessions, tenant_id) as session, session.begin():
            row = (await session.execute(statement.returning(*_COLUMNS))).one_or_none()
            if row is not None:
                # Same transaction: the document and its parse job exist together or not at all.
                await enqueue(session, "parse", row.id, row.generation)
            elif idempotency_key is not None:
                earlier = await _keyed(session, idempotency_key)
    except DBAPIError as exc:
        raise _db_error(exc, source) from exc
    if earlier is not None:
        return earlier, False
    if row is None:  # an insert without ON CONFLICT returns its row or raises
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "upload created nothing")
    return DocumentOut.model_validate(row._asdict()), True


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


SUPERSEDED_REASON = "superseded by reprocess"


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
    the old generation become superseded and store nothing, and an open review task of an older
    generation is closed as `superseded` in the same transaction (follow-up 67)."""
    guard = [documents.c.id == document_id, documents.c.generation == body.generation]
    if body.from_position == "parsed":
        # Only a document that was parsed has a parse output to extract from.
        guard.append(documents.c.position.in_([p for p, r in RANK.items() if r >= RANK["parsed"]]))
    try:
        async with (
            tenant_session(request.app.state.sessions, tenant_id) as session,
            session.begin(),
        ):
            # The document row first, then its task rows: validate, edit, approve and reject
            # lock in that order too, so a decision racing this reprocess waits on the document
            # instead of deadlocking (test_reprocess_review.py, the lock-order tests).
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
            # After the document lock, so it also sees a task a validate run committed while
            # this transaction waited on the document row.
            await session.execute(
                update(review_tasks)
                .where(
                    review_tasks.c.document_id == document_id,
                    review_tasks.c.generation < row.generation,
                    review_tasks.c.status == "open",
                )
                .values(
                    status="superseded",
                    decided_at=func.now(),
                    reason=SUPERSEDED_REASON,
                    updated_at=func.now(),
                )
            )
            await enqueue(session, STAGE_AT[body.from_position], document_id, row.generation)
    except DBAPIError as exc:
        raise _db_error(exc, "reprocess") from exc
    log.info("document reprocessed", extra={"document_id": str(document_id)})
    return DocumentOut.model_validate(row._asdict())
