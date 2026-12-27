"""A document's page images, served through the API (U4; D16's split view): the review screen
shows the receipt beside the form.

- `GET /documents/{id}/pages`: the page images parse stored for a generation (the document's
  current one unless `generation` names another), with each page's size, in page order.
- `GET /documents/{id}/pages/{n}/image`: the bytes of page `n`'s image.

One access check, the tenant's: both read the `artefacts` row in a tenant session as the `api`
role, so RLS (ADR 0017) shows only the caller's rows, and a document of another tenant, or one
that doesn't exist, is the same 404. The object is read only after that row was found, under
the key the row names, and only when that key is the one its tenant and hash give
(`blobstore.key_matches`, follow-up 141); the store checks the bytes against the hash. No
presigned URL is handed out (ADR 0013): the browser never talks to the store.

The image is streamed from the store (`BlobStore.stream`, follow-up 301), never held whole: the
answer starts once the first chunks show the PNG signature, and the store holds the last chunk
back until the whole object matched its hash. Bytes that turn out not to match end the response
before its last chunk (the connection is cut, so the browser shows no image), and are logged.
Errors before the first byte (store down, object missing, corrupt in its first chunk) are still
a 503 or a 502 with a JSON body.

The response's type comes from the artefact's kind (parse writes `page_image` objects as PNG
only, `parse.py`), never from the request, and the bytes must start with the PNG signature. The
image is document data (untrusted), so it is sent with `nosniff`, a `default-src 'none'`
sandbox CSP and `inline` disposition without a filename, and cached privately only (it is a
tenant's document; the URL names a generation, but one without `generation` follows reprocess).
Logs carry IDs only.
"""

import logging
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Annotated, Any, Final
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Path, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from intake_api.blobstore import (
    ARTEFACTS,
    STREAM_CHUNK_BYTES,
    BlobCorruptError,
    BlobNotFoundError,
    BlobStore,
    BlobStoreError,
    BlobUnavailableError,
    key_matches,
)
from intake_api.documents import Tenant, _db_error
from intake_api.parse import MAX_IMAGE_B64_CHARS, MAX_PAGES
from intake_api.schema import artefacts, documents
from intake_api.tenancy import tenant_session

log = logging.getLogger(__name__)
router = APIRouter(prefix="/documents", tags=["page images"])

# The type each servable artefact kind is stored as (parse.py `_store`): from the kind only.
CONTENT_TYPES: Final = {"page_image": "image/png"}
PNG_SIGNATURE: Final = b"\x89PNG\r\n\x1a\n"
# The largest image parse accepts (its base64 bound, decoded): a row claiming more is refused.
MAX_IMAGE_BYTES: Final = MAX_IMAGE_B64_CHARS * 3 // 4
# How long a browser may keep a page image without asking again (a first value). Private: never
# a shared cache.
CACHE_CONTROL: Final = "private, max-age=300"
_IMAGE_HEADERS: Final = {
    "Cache-Control": CACHE_CONTROL,
    "X-Content-Type-Options": "nosniff",
    "Content-Disposition": "inline",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "Cross-Origin-Resource-Policy": "same-origin",
}

Generation = Annotated[
    int | None, Query(ge=1, description="the generation to read; the document's current one")
]
PageNumber = Annotated[int, Path(ge=1, le=MAX_PAGES)]


class PageOut(BaseModel):
    page: int
    # The page's size in the parser's units (points), from the artefact's metadata; null when
    # it isn't recorded. For an aspect ratio only.
    width: float | None
    height: float | None
    content_type: str


class PagesOut(BaseModel):
    document_id: UUID
    generation: int
    pages: list[PageOut]


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "document not found")


async def _generation(session: AsyncSession, document_id: UUID, asked: int | None) -> int | None:
    """The generation to read, or None when the tenant has no such document."""
    current = (
        await session.execute(select(documents.c.generation).where(documents.c.id == document_id))
    ).scalar_one_or_none()
    if current is None:
        return None
    return current if asked is None else asked


def _page_images(document_id: UUID, generation: int) -> Any:
    # Several parser versions may have stored a page in one generation (a parse retried after
    # an upgrade): the newest row wins.
    return (
        select(artefacts)
        .where(
            artefacts.c.document_id == document_id,
            artefacts.c.generation == generation,
            artefacts.c.kind.in_(CONTENT_TYPES),
        )
        .order_by(artefacts.c.page, artefacts.c.created_at.desc(), artefacts.c.id.desc())
    )


async def _relay(
    head: bytes, chunks: AsyncGenerator[bytes, None], context: dict[str, object]
) -> AsyncIterator[bytes]:
    """The image's bytes: the head already read, then the rest as the store hands it on. A
    store error after the answer started is logged and raised, which cuts the connection
    before the last chunk (the store holds it back until the hash matched)."""
    try:
        yield head
        async for chunk in chunks:
            yield chunk
    except BlobStoreError as exc:
        log.error("page image stream ended early: %s", type(exc).__name__, extra=context)
        raise
    finally:
        await chunks.aclose()


def _size(metadata: object, key: str) -> float | None:
    value = metadata.get(key) if isinstance(metadata, dict) else None
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if value > 0 else None


@router.get("/{document_id}/pages", responses={404: {}, 503: {}})
async def list_pages(
    request: Request, tenant_id: Tenant, document_id: UUID, generation: Generation = None
) -> PagesOut:
    """The generation's page images, one per page, in page order; `pages` is empty when parse
    stored none (it hasn't run yet, or the parser rendered no image)."""
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            chosen = await _generation(session, document_id, generation)
            rows = (
                []
                if chosen is None
                else (await session.execute(_page_images(document_id, chosen))).all()
            )
    except DBAPIError as exc:
        raise _db_error(exc, "pages") from exc
    if chosen is None:
        raise _not_found()
    pages: dict[int, PageOut] = {}
    for row in rows:
        if row.page is None or row.page in pages:
            continue
        pages[row.page] = PageOut(
            page=row.page,
            width=_size(row._mapping["metadata"], "width"),
            height=_size(row._mapping["metadata"], "height"),
            content_type=CONTENT_TYPES[row.kind],
        )
    return PagesOut(document_id=document_id, generation=chosen, pages=list(pages.values()))


@router.get(
    "/{document_id}/pages/{page}/image",
    response_class=Response,
    responses={
        200: {"content": {"image/png": {}}, "description": "The page image"},
        304: {"description": "Not modified (If-None-Match)"},
        404: {},
        502: {"description": "The stored image is unreadable"},
        503: {},
    },
)
async def page_image(
    request: Request,
    tenant_id: Tenant,
    document_id: UUID,
    page: PageNumber,
    generation: Generation = None,
    if_none_match: Annotated[str | None, Header(max_length=200)] = None,
) -> Response:
    """Page `page`'s image for the generation, after the tenant check. A 404 for a document the
    tenant doesn't have, a page with no image, or a generation without one."""
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            chosen = await _generation(session, document_id, generation)
            row = (
                None
                if chosen is None
                else (
                    await session.execute(
                        _page_images(document_id, chosen).where(artefacts.c.page == page).limit(1)
                    )
                ).one_or_none()
            )
    except DBAPIError as exc:
        raise _db_error(exc, "page image") from exc
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "page image not found")
    context = {"document_id": str(document_id), "page": page}
    etag = f'"{row.sha256}"'
    if if_none_match is not None and etag in {t.strip() for t in if_none_match.split(",")}:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers={"ETag": etag})
    if not key_matches(row.object_key, row.tenant_id, row.sha256) or row.tenant_id != tenant_id:
        log.error("page image key does not match its row", extra=context)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "stored page image is unreadable")
    if row.size_bytes > MAX_IMAGE_BYTES:
        log.error("page image larger than parse allows", extra=context)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "stored page image is unreadable")
    store: BlobStore = request.app.state.blobstore
    chunks = store.stream(
        ARTEFACTS, row.object_key, max_bytes=MAX_IMAGE_BYTES, chunk_bytes=STREAM_CHUNK_BYTES
    )
    head = b""
    try:
        # Enough bytes to check the signature before the answer starts (or the whole object).
        while len(head) < len(PNG_SIGNATURE):
            try:
                head += await anext(chunks)
            except StopAsyncIteration:
                break
    except BlobUnavailableError as exc:
        await chunks.aclose()
        log.warning("page image: object store unavailable", extra=context)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "object store unavailable, retry later"
        ) from exc
    except (BlobNotFoundError, BlobCorruptError, BlobStoreError) as exc:
        await chunks.aclose()
        log.error("page image unreadable: %s", type(exc).__name__, extra=context)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "stored page image is unreadable") from exc
    if not head.startswith(PNG_SIGNATURE):
        await chunks.aclose()
        log.error("page image is not the PNG parse stores", extra=context)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "stored page image is unreadable")
    return StreamingResponse(
        _relay(head, chunks, context),
        media_type=CONTENT_TYPES[row.kind],
        headers={**_IMAGE_HEADERS, "ETag": etag},
    )
