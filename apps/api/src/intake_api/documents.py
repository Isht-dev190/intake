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
Chosen for now so that a client that rotates its API key mid-retry still replays (follow-up 90).

A client key expires `IDEMPOTENCY_TTL_S` after its document was created (24 hours, a first
value; follow-up 90): a later upload with it creates a new document, and the old one loses the
key (`intake_release_idempotency_key`, migration 0017). Keys the API derives (`email:`) never
expire, so a re-delivered message still creates nothing new."""

import base64
import binascii
import logging
import time
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, computed_field
from sqlalchemy import Select, func, select, text, true, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.datastructures import UploadFile

from intake_api import logs
from intake_api.apikeys import authenticate
from intake_api.blobstore import (
    UPLOADS,
    BlobStore,
    BlobStoreError,
    BlobUnavailableError,
    blob_key,
    sha256_hex,
)
from intake_api.maintenance import SWEPT_WINDOW_S, is_swept_refusal, swept_wait_s
from intake_api.queue import enqueue, next_utc_midnight
from intake_api.ratelimit import caller_scope, enforce_write_limit, write_slot
from intake_api.schema import documents, review_tasks, stage_runs
from intake_api.settings import Settings
from intake_api.stages import ACTIVE_STAGES, RANK, STAGE_AT
from intake_api.tenancy import tenant_session
from intake_api.uploads import ACCEPTED_TYPES, clean_filename, sniff_content_type

log = logging.getLogger(__name__)
router = APIRouter(prefix="/documents", tags=["documents"])
# `GET /whoami` (follow-up 128): which tenant the caller's credential acts for.
identity_router = APIRouter(tags=["identity"])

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
    # The latest deferred run's `started_at`, which a spend cap's midnight counts from (not
    # sent; follow-up 770).
    waiting_from: datetime | None = Field(default=None, exclude=True)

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
        return resumes_after(self.waiting_reason, self.waiting_from)


Position = Literal[
    "received",
    "parsed",
    "extracted",
    "validated",
    "needs_review",
    "accepted",
    "rejected",
    "delivered",
]
StageStatus = Literal["ok", "retrying", "waiting", "dead"]
# Migration 0001's CHECK on `documents.source`.
Source = Literal["upload", "api", "email", "drive", "dataset"]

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


def resumes_after(waiting_reason: str | None, waiting_from: datetime | None) -> datetime | None:
    """The midnight the job was scheduled after: the stage runner schedules a spend cap's
    deferral from the deferred run's `started_at` (`waiting_from`) by the database clock, so the
    two agree across a midnight (`queue.Deferred.until_on`, follow-ups 59, 770)."""
    if waiting_reason == "SpendCapReached" and waiting_from is not None:
        return next_utc_midnight(waiting_from)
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


_WAITING_FIELDS = ("waiting_reason", "waiting_since", "waiting_from")
_COLUMNS = [documents.c[name] for name in DocumentOut.model_fields if name not in _WAITING_FIELDS]

# The latest deferred stage run of a waiting document's current stage and generation; no row
# for a document that isn't waiting. A lateral join, so a list page costs one query.
_LATEST_DEFERRAL = (
    select(stage_runs.c.error_class, stage_runs.c.finished_at, stage_runs.c.started_at)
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
        _LATEST_DEFERRAL.c.started_at.label("waiting_from"),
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


async def run_tenant(request: Request, tenant_id: Tenant) -> UUID:
    """The caller's tenant, for a request that queues pipeline work on an existing document
    (retry, reprocess): counted against the same caller and tenant write limits as an upload (a
    429 once over), since each one queues a parse or an extract as an upload does. It holds no
    write slot: its body is a few bytes, and the slots bound memory, not work."""
    await enforce_write_limit(request, tenant_id)
    return tenant_id


RunTenant = Annotated[UUID, Depends(run_tenant)]


def _unavailable(what: str) -> HTTPException:
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"{what} unavailable, retry later")


def _db_transient(exc: DBAPIError, action: str) -> bool:
    """Connection and timeout problems are transient. Anything else, such as a refused insert
    (RLS policy, missing tenant row), is a server-side bug or misconfiguration, logged as an
    error, and never "retry later", so a data-handling guard firing doesn't look like an outage."""
    if isinstance(exc, (OperationalError, InterfaceError)):
        log.warning("%s: database unavailable: %s", action, type(exc.orig).__name__)
        return True
    log.error("%s: database refused the request: %s", action, type(exc.orig).__name__)
    return False


def _db_error(exc: DBAPIError, action: str) -> HTTPException:
    """A database error as HTTP: 503 when transient, else 500 (`_db_transient`)."""
    if _db_transient(exc, action):
        return _unavailable("database")
    return HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "server configuration error")


async def request_validation_error(_: Request, exc: Exception) -> JSONResponse:
    """FastAPI's 422 for a request that fails validation, without each error's `input`: the
    input is the caller's untrusted text (a document value, an email body), and a lone surrogate
    in it can't be encoded, which made the default handler's 422 a 500 (follow-up 138)."""
    if not isinstance(exc, RequestValidationError):  # registered for it only (app.py)
        raise exc
    errors = [{k: v for k, v in e.items() if k != "input"} for e in exc.errors()]
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={"detail": jsonable_encoder(errors)},
    )


class IntakeError(Exception):
    """`store_document` created nothing (follow-up 100): a domain error, so a caller that is not
    an HTTP route (a drop-folder or IMAP poller) handles it its own way. `transient` (the object
    store or the database is unavailable) is worth retrying; otherwise the store or the database
    refused the request, a misconfiguration. `what` names the dependency."""

    def __init__(self, what: str, *, transient: bool) -> None:
        super().__init__(f"{what} {'unavailable' if transient else 'refused the request'}")
        self.what = what
        self.transient = transient


class SweptObjectError(IntakeError):
    """The orphan sweep removed this file's stored copy moments before the upload, so the row
    was refused (migration 0026's guard, SQLSTATE 40001): sending it again works once the
    guard's window is over, in `retry_after_s`."""

    def __init__(self, retry_after_s: int) -> None:
        super().__init__("object store", transient=True)
        self.retry_after_s = retry_after_s


def intake_http_error(exc: IntakeError) -> HTTPException:
    """How the HTTP routes answer an IntakeError: 503 (retry later) or 500. A swept object's
    refusal says so and when to send again (Retry-After), instead of "database unavailable"."""
    if isinstance(exc, SweptObjectError):
        return HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "the orphan sweep removed this file's stored copy just before this upload;"
            f" send it again in {exc.retry_after_s} s",
            headers={"Retry-After": str(exc.retry_after_s)},
        )
    if exc.transient:
        return _unavailable(exc.what)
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
# How long a client's key replays its document; the same interval is in migration 0017's
# `intake_release_idempotency_key`, which is what enforces it.
IDEMPOTENCY_TTL_S = 24 * 3600
# A write whose put and insert lie this far apart puts its object again before its commit
# (`_restore_after_stall`, follow-up 306): half the sweep guard's window, a margin for the
# database clock the guard reads against this process's own. A first value, not measured.
RESTORE_AFTER_S: float = SWEPT_WINDOW_S / 2
# Keys the API derives itself: email intake (`intake_api.email_intake`) and Drive intake
# (`intake_api.drive.file_key`). A client key with either prefix is refused, so a client can't
# occupy the slot of an email attachment or a Drive file version; neither kind expires.
RESERVED_KEY_PREFIX = "email:"
RESERVED_KEY_PREFIXES: tuple[str, ...] = (RESERVED_KEY_PREFIX, "drive:")

IdempotencyKey = Annotated[
    str | None,
    Header(
        alias=IDEMPOTENCY_KEY,
        min_length=1,
        max_length=255,
        pattern=r"^[\x20-\x7e]+$",
        description="Optional; 1-255 printable ASCII. A retry with the same key and the same"
        " file returns the original document (200) instead of creating another, for 24 hours"
        " after that document was created; after that the key creates a new document. Keys are"
        " unique per tenant, shared by all its API keys and clients: send a UUID per upload.",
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


def _expires(key: str) -> bool:
    return not key.startswith(RESERVED_KEY_PREFIXES)


async def _keyed(session: AsyncSession, key: str, *, live: bool = False) -> DocumentOut | None:
    """The document holding the key; with `live`, only if the key hasn't expired on it."""
    query = _read_documents().where(documents.c.idempotency_key == key)
    if live and _expires(key):
        ttl = timedelta(seconds=IDEMPOTENCY_TTL_S)
        query = query.where(documents.c.created_at >= func.now() - ttl)
    row = (await session.execute(query)).one_or_none()
    return None if row is None else DocumentOut.model_validate(row._asdict())


async def held_keys(
    sessions: async_sessionmaker[AsyncSession], tenant_id: UUID, keys: list[str], *, source: str
) -> set[str]:
    """Which of these API-derived (reserved, never expiring) keys a document already holds: the
    writes `store_document` would replay rather than create. Raises IntakeError, as it does."""
    if any(_expires(k) for k in keys):
        raise ValueError("held_keys reads reserved keys only")
    if not keys:
        return set()
    try:
        async with tenant_session(sessions, tenant_id) as session:
            rows = await session.execute(
                select(documents.c.idempotency_key).where(documents.c.idempotency_key.in_(keys))
            )
    except DBAPIError as exc:
        raise IntakeError("database", transient=_db_transient(exc, source)) from exc
    return {key for (key,) in rows}


# Clears an expired client key from the document holding it (migration 0017).
_RELEASE_KEY = text("SELECT intake_release_idempotency_key(:key)")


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
    if idempotency_key is not None and idempotency_key.startswith(RESERVED_KEY_PREFIXES):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"{IDEMPOTENCY_KEY} may not start with "
            + " or ".join(repr(p) for p in RESERVED_KEY_PREFIXES),
        )
    settings: Settings = request.app.state.settings
    data, filename = await _read_single_file(request, settings.upload_max_bytes)

    content_type = sniff_content_type(data)
    if content_type is None:
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            f"unsupported file type; accepted: {', '.join(sorted(ACCEPTED_TYPES))}",
        )
    try:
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
    except IntakeError as exc:
        raise intake_http_error(exc) from exc
    # The rest of the request's lines carry the document (follow-up 116): its id is not in the
    # path, so `logs.RequestContext` can't find it.
    logs.bind(document_id=document.id)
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
    Raises IntakeError (store or database unavailable, or refused); nothing HTTP-specific, so a
    non-HTTP caller can use it too (`intake_http_error` maps it for the routes)."""
    sha256 = sha256_hex(data)
    key = blob_key(tenant_id, sha256)

    if idempotency_key is not None:
        # A retry of a finished upload: answered without storing the file again. Two requests
        # racing past this read are settled by the unique index below. An expired key reads as
        # unused, and is released from its old document in the insert transaction.
        try:
            async with tenant_session(sessions, tenant_id) as session:
                earlier = await _keyed(session, idempotency_key, live=True)
        except DBAPIError as exc:
            raise IntakeError("database", transient=_db_transient(exc, source)) from exc
        if earlier is not None:
            return earlier, False

    # The file is stored before the row exists, so a document never points at a missing file.
    # If the insert then fails, or loses an Idempotency-Key race with other bytes, the object is
    # an orphan: never visible without a row, reused by a later upload of the same file (same
    # key), and otherwise for the maintenance orphan sweep after its grace period
    # (`maintenance.sweep_orphans`, scheduled every 10 minutes; migration 0026's guard refuses
    # the row for a few minutes after the sweep removed the object, `SweptObjectError`).
    put_at = time.monotonic()
    try:
        await store.put(UPLOADS, key, data, content_type)
    except BlobUnavailableError as exc:
        log.warning("%s: object store unavailable: %s", source, exc)
        raise IntakeError("object store", transient=True) from exc
    except BlobStoreError as exc:
        log.error("%s: object store refused the put: %s", source, exc)
        raise IntakeError("object store", transient=False) from exc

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
            if idempotency_key is not None and _expires(idempotency_key):
                # Before the insert, so it can take the key. Two uploads racing with one expired
                # key: the second's release waits on the first's row lock, then finds the key
                # gone, and its insert meets the first's new document on the unique index.
                await session.execute(_RELEASE_KEY, {"key": idempotency_key})
            row = (await session.execute(statement.returning(*_COLUMNS))).one_or_none()
            if row is not None:
                # Same transaction: the document and its parse job exist together or not at all.
                await enqueue(session, "parse", row.id, row.generation)
                # Still before the commit (follow-up 306): a stalled write stores its object
                # again while the row and its parse job are invisible to every other session.
                await _restore_after_stall(store, key, data, content_type, source, put_at)
            elif idempotency_key is not None:
                earlier = await _keyed(session, idempotency_key)
    except DBAPIError as exc:
        if is_swept_refusal(exc):
            log.warning("%s: refused: the orphan sweep removed this object moments ago", source)
            wait = await swept_wait_s(sessions, tenant_id, UPLOADS, key)
            raise SweptObjectError(wait) from exc
        raise IntakeError("database", transient=_db_transient(exc, source)) from exc
    if earlier is not None:
        return earlier, False
    if row is None:  # an insert without ON CONFLICT returns its row or raises
        log.error("%s: the insert returned no row", source)
        raise IntakeError("database", transient=False)
    return DocumentOut.model_validate(row._asdict()), True


async def _restore_after_stall(
    store: BlobStore, key: str, data: bytes, content_type: str, source: str, put_at: float
) -> None:
    """Store the object again after a stalled write (follow-up 306), inside the insert's
    transaction, after the INSERT and its parse job and before the commit.

    Migration 0026's guard refuses a row for `SWEPT_WINDOW_S` after the orphan sweep removed
    its object, so a writer whose put and insert lie further apart than that could commit a row
    whose object the sweep deleted meanwhile (its parse would then go dead). The API's keys
    can't read or HEAD uploads (ADR 0013), so instead of checking, a write that took
    `RESTORE_AFTER_S` or longer from the put's start to its insert puts the same bytes again.
    It runs before the commit: the guard's trigger holds the object's advisory lock
    (`pg_advisory_xact_lock`) until then, the sweep's claim takes the same lock, and the parse
    job is not visible yet, so no parse can read the object before it is back and no sweep can
    remove it again. A put that fails raises a transient `IntakeError`: the transaction rolls
    back (no row, no job) and the caller retries. The ordinary write, far quicker, puts once."""
    if time.monotonic() - put_at < RESTORE_AFTER_S:
        return
    log.warning("%s: the write stalled past half the sweep guard's window; storing again", source)
    try:
        await store.put(UPLOADS, key, data, content_type)
    except BlobUnavailableError as exc:
        log.warning("%s: could not store the object again: %s", source, exc)
        raise IntakeError("object store", transient=True) from exc
    except BlobStoreError as exc:
        log.error("%s: the object store refused the second put: %s", source, exc)
        raise IntakeError("object store", transient=False) from exc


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


def list_query(
    limit: int,
    before: tuple[datetime, UUID] | None = None,
    position: str | None = None,
    stage_status: str | None = None,
    source: str | None = None,
) -> Select[Any]:
    """One inbox page: newest first, older than the cursor, filtered."""
    query = (
        _read_documents()
        .order_by(documents.c.created_at.desc(), documents.c.id.desc())
        .limit(limit)
    )
    if position is not None:
        query = query.where(documents.c.position == position)
    if stage_status is not None:
        query = query.where(documents.c.stage_status == stage_status)
    if source is not None:
        query = query.where(documents.c.source == source)
    if before is not None:
        query = query.where(tuple_(documents.c.created_at, documents.c.id) < before)
    return query


class WhoAmI(BaseModel):
    tenant_id: UUID
    # Absent on the loopback dev tenant, which has no credential (follow-up 128's reply there
    # stays `{"tenant_id": ...}`).
    credential: Literal["session", "api_key"] | None = None
    # Whom actions are attributed to, as the review queue and rate limits name them:
    # `user:<user id>` for a session, `key:<prefix>` for an API key.
    actor: str | None = None
    # What a header shows for a signed-in person: the account's email (accounts have no name
    # column, migration 0013). Not set for an API key.
    display_name: str | None = None
    # The tenant's display name (follow-up 273), from `intake_current_tenant_name()` (migration
    # 0026): the `api` role still can't read `tenants`, only the name of the tenant it set.
    # Absent when it could not be read (the database is down): a header degrades, never fails.
    tenant_name: str | None = None
    # The largest file `POST /documents` takes (`Settings.upload_max_bytes`; follow-up 333), so
    # the web inbox checks a file against this API's own cap instead of a copy of the default.
    upload_max_bytes: int


@identity_router.get(
    "/whoami", responses={401: {}, 403: {}, 503: {}}, response_model_exclude_none=True
)
async def whoami(request: Request, tenant_id: Tenant) -> WhoAmI:
    """The tenant this request's credential acts for (an API key's, a session's, or the loopback
    dev tenant), so a client can check it is reading the tenant it means to before any other
    read (the showcase exporter does), who the caller is, for a header, and the upload cap, for
    the inbox. Beyond the credential check it reads one thing: the tenant's name, under the
    tenant's own session."""
    name = await _tenant_name(request, tenant_id)
    settings: Settings = request.app.state.settings
    cap = settings.upload_max_bytes
    web = getattr(request.state, "web_session", None)
    if web is not None:
        return WhoAmI(
            tenant_id=tenant_id,
            credential="session",
            actor=caller_scope(request),
            display_name=web.email,
            tenant_name=name,
            upload_max_bytes=cap,
        )
    if getattr(request.state, "api_key_prefix", None) is not None:
        return WhoAmI(
            tenant_id=tenant_id,
            credential="api_key",
            actor=caller_scope(request),
            tenant_name=name,
            upload_max_bytes=cap,
        )
    return WhoAmI(tenant_id=tenant_id, tenant_name=name, upload_max_bytes=cap)


_TENANT_NAME = text("SELECT intake_current_tenant_name()")


async def _tenant_name(request: Request, tenant_id: UUID) -> str | None:
    """The name of the tenant the session sets, or None if the database can't say. Any role
    without the function (the showcase exporter runs these routes as `exporter`) gets None too."""
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            name = (await session.execute(_TENANT_NAME)).scalar_one_or_none()
    except DBAPIError as exc:
        log.warning("whoami: tenant name not read: %s", type(exc.orig).__name__)
        return None
    return name if isinstance(name, str) else None


@router.get("", responses={503: {"description": "Database unavailable"}})
async def list_documents(
    request: Request,
    tenant_id: Tenant,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: Annotated[str | None, Query(description="next_before from the last page")] = None,
    position: Annotated[Position | None, Query(description="only documents here")] = None,
    stage_status: Annotated[
        StageStatus | None, Query(description="only documents whose stage is in this state")
    ] = None,
    source: Annotated[
        Source | None, Query(description="only documents that came in this way")
    ] = None,
) -> DocumentPage:
    """Newest first (the inbox index, ADR 0017). Keyset pagination on (created_at, id), so
    documents created in one transaction (same timestamp) are neither skipped nor repeated.
    `position` and `stage_status` filter before the page is cut (follow-up 91), so a page holds
    `limit` matches while there are more and `next_before` pages through the filtered set; a
    cursor is only meaningful with the filters it was issued under. Each order is served by an
    index (migration 0017; EXPLAIN checks in tests/test_document_list.py); `source` by
    `documents_inbox_source` (migration 0035)."""
    cursor = None if before is None else _parse_cursor(before)
    query = list_query(limit + 1, cursor, position, stage_status, source)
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
# Cancels the document's waiting jobs of generations before the given one (migration 0017).
_CANCEL_SUPERSEDED = text("SELECT intake_cancel_superseded_jobs(:d, :g)")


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


@router.post("/{document_id}/retry", responses={404: {}, 409: {}, 429: {}, 503: {}})
async def retry_stage(
    request: Request, tenant_id: RunTenant, document_id: UUID, body: RetryRequest
) -> DocumentOut:
    """Run a dead stage again (ADR 0012: only a manual retry moves a dead stage). A `waiting`
    stage is refused (409): it already has a job scheduled and resumes on its own, and running
    it now would hit the same cap or quota. Reprocess still works on it: the new generation
    supersedes the scheduled job. A job of that stage and generation still waiting in the queue
    (a queue retry left over from before the stage went dead) is a 409 too, and nothing
    changes: the enqueue would return no job, and the document would claim a run that isn't
    queued (follow-up 22)."""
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
            job = await enqueue(session, STAGE_AT[row.position], document_id, row.generation)
            if job is None:
                # Raised inside the transaction: the status change rolls back with it.
                raise HTTPException(
                    status.HTTP_409_CONFLICT, "a job for that stage is already queued"
                )
    except DBAPIError as exc:
        raise _db_error(exc, "retry") from exc
    log.info("stage retried by operator", extra={"document_id": str(document_id)})
    return DocumentOut.model_validate(row._asdict())


@router.post("/{document_id}/reprocess", responses={404: {}, 409: {}, 429: {}, 503: {}})
async def reprocess(
    request: Request, tenant_id: RunTenant, document_id: UUID, body: ReprocessRequest
) -> DocumentOut:
    """Send a document back to `received` or `parsed` as a new generation (ADR 0012): jobs of
    the old generation become superseded and store nothing, and an open review task of an older
    generation is closed as `superseded` in the same transaction (follow-up 67). Older
    generations' jobs still waiting in the queue are cancelled in that transaction too
    (`intake_cancel_superseded_jobs`, migration 0017; follow-up 22): a queue retry scheduled
    minutes ahead would otherwise hold the document's `ordered` lock, and the new generation's
    job would wait behind it only to see it end superseded. A job already running is left to
    the stage-run fence."""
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
            cancelled = (
                await session.execute(_CANCEL_SUPERSEDED, {"d": document_id, "g": row.generation})
            ).scalar_one()
            await enqueue(session, STAGE_AT[body.from_position], document_id, row.generation)
    except DBAPIError as exc:
        raise _db_error(exc, "reprocess") from exc
    if cancelled:
        log.info(
            "superseded jobs cancelled: %d", cancelled, extra={"document_id": str(document_id)}
        )
    log.info("document reprocessed", extra={"document_id": str(document_id)})
    return DocumentOut.model_validate(row._asdict())
