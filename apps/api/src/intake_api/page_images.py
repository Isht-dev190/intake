"""A document's page images, served through the API (U4; D16's split view): the review screen
shows the receipt beside the form.

- `GET /documents/{id}/pages`: the page images of a generation's parse (the document's current
  generation unless `generation` names another), with each page's size, in page order.
- `GET /documents/{id}/pages/{n}/image`: the bytes of page `n`'s image.
- `GET /documents/{id}/layout`: the generation's layout (follow-up 410), for the field outlines
  on the image (follow-up 299): each page's size and its lines' boxes, in page points, origin
  top-left (`parse.Line`), with what of each line a person can see. Visibility is validate's own
  (`validate.layout_of`): a line the parser marked (`Line.hidden`) and a line wholly off its page
  or under `validate.MIN_VISIBLE_HEIGHT_PT` high come with `hidden` reasons, and their `text` is
  only the part a person can see (`visible_text`, empty when none, or when it is not drawn from
  the line's text), so hidden text never leaves the API through this route. A generation with no
  stored layout (parse hasn't run, or failed) is a 409; the stored layout is read with the same
  key check, bounded (`MAX_LAYOUT_BYTES`) and validated with the parse driver's own model of it.

A generation's parse is the one it was extracted from (follow-up 920), by extract's own rule
(`stages.current_artefact`, `extract.py` `_inputs`): the newest parsed text at or below the
generation, whatever generation stored it, and the images and layout the same parse stored with
it (`stages.same_parse`, validate's rule for the layout). So after "extract again" (a reprocess
from `parsed`, which parses nothing) generation g+1 shows generation g's pages, as its model
and validate saw them; after a full reparse it shows its own. For a generation not extracted
(its own reparse still running, or dead at parse) it is the newest earlier parse, which no model
saw for that generation; each answer says which generation's parse it is (`parse_generation`).
A generation above the document's current one has no parse yet.

One access check, the tenant's: both read the `artefacts` row in a tenant session as the `api`
role, so RLS (ADR 0017) shows only the caller's rows, and a document of another tenant, or one
that doesn't exist, is the same 404. The object is read only after that row was found, under
the key the row names, and only when that key is the one its tenant and hash give
(`blobstore.key_matches`, follow-up 141); the store checks the bytes against the hash. No
presigned URL is handed out (ADR 0013): the browser never talks to the store.

Each answer of the image or the layout route that would read the store (not a 304, 404 or 409)
is counted against the caller's and the tenant's read limits first (follow-up 461,
`ratelimit.enforce_read_limit`): over one is a 429 with Retry-After, before any store read.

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
An image from an earlier generation's parse is revalidated every time (`no-cache`): a full
reparse still running at the generation stores its own parse later, and the URL must then show
it. Its ETag is the image's hash, so a 304 is only ever sent for the same bytes. Logs carry IDs
only.
"""

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Annotated, Any, Final
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Path, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, TypeAdapter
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
from intake_api.parse import MAX_IMAGE_B64_CHARS, STORED_MAX_PAGES, Line, Page
from intake_api.ratelimit import enforce_read_limit
from intake_api.schema import artefacts, documents
from intake_api.stages import current_artefact, same_parse
from intake_api.tenancy import tenant_session
from intake_api.validate import _hidden, drawn_from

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
# An image from an earlier generation's parse than the one asked for: the generation's own
# parse may still land (a full reparse running), so the browser asks again each time.
FALLBACK_CACHE_CONTROL: Final = "private, no-cache"
_IMAGE_HEADERS: Final = {
    "X-Content-Type-Options": "nosniff",
    "Content-Disposition": "inline",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "Cross-Origin-Resource-Policy": "same-origin",
}

Generation = Annotated[
    int | None, Query(ge=1, description="the generation to read; the document's current one")
]
# Stored pages, so a page parsed before follow-up 362 (up to 50) is still served.
PageNumber = Annotated[int, Path(ge=1, le=STORED_MAX_PAGES)]

# The largest stored layout the API reads (a first value, not measured): parse bounds a layout
# only by its reply (`parse.MAX_RESPONSE_BYTES`, images included); a receipt's layout is
# expected to be far smaller (follow-up 461 records what was observed). A row claiming more, or
# an object that turns out larger, is refused, not cut.
MAX_LAYOUT_BYTES: Final = 16 * 1024 * 1024
_LAYOUT_PAGES: Final = TypeAdapter(list[Page])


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
    # The generation whose parse the pages come from (`generation` itself, or an earlier one
    # after an extract-again reprocess); null when the generation has no parse.
    parse_generation: int | None
    pages: list[PageOut]


class LayoutLineOut(BaseModel):
    # What of the line a person can see: the whole text for a visible line, else `visible_text`.
    text: str
    # x0, y0, x1, y1 in page points, origin top-left, as parse stored them.
    bbox: tuple[float, float, float, float]
    # Why part or all of the line can't be seen (`parse.HiddenReason`); empty when it all can.
    hidden: list[str]
    # Set with `hidden` (null otherwise): the visible part, "" when there is none.
    visible_text: str | None


class LayoutPageOut(BaseModel):
    page: int
    width: float
    height: float
    lines: list[LayoutLineOut]


class LayoutOut(BaseModel):
    document_id: UUID
    generation: int
    # The generation whose parse stored the layout, as for `PagesOut`.
    parse_generation: int
    pages: list[LayoutPageOut]


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "document not found")


async def _parse(
    session: AsyncSession, document_id: UUID, asked: int | None
) -> tuple[int, dict[str, Any] | None] | None:
    """The generation to read and the parsed text of its parse (None when it has none), or
    None when the tenant has no such document. The parse is the one extract reads for the
    generation (`stages.current_artefact`): the newest parsed text at or below it. A generation
    above the document's current one doesn't exist yet, so it has none."""
    current = (
        await session.execute(select(documents.c.generation).where(documents.c.id == document_id))
    ).scalar_one_or_none()
    if current is None:
        return None
    chosen = current if asked is None else asked
    if chosen > current:
        return chosen, None
    parsed = await current_artefact(session, document_id, "parsed_text", at_most_generation=chosen)
    return chosen, parsed


def _page_images(parsed: dict[str, Any]) -> Any:
    # The images the parse stored with its text. A page stored twice by that parse: the newest
    # row wins.
    return same_parse(parsed, tuple(CONTENT_TYPES)).order_by(
        artefacts.c.page, artefacts.c.created_at.desc(), artefacts.c.id.desc()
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
    """The page images of the generation's parse, one per page, in page order; `pages` is empty
    when it stored none (parse hasn't run yet, or the parser rendered no image)."""
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            found = await _parse(session, document_id, generation)
            parsed = None if found is None else found[1]
            rows = [] if parsed is None else (await session.execute(_page_images(parsed))).all()
    except DBAPIError as exc:
        raise _db_error(exc, "pages") from exc
    if found is None:
        raise _not_found()
    chosen = found[0]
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
    return PagesOut(
        document_id=document_id,
        generation=chosen,
        parse_generation=None if parsed is None else parsed["generation"],
        pages=list(pages.values()),
    )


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
    """Page `page`'s image from the generation's parse, after the tenant check. A 404 for a
    document the tenant doesn't have, a page with no image, or a generation without a parse."""
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            found = await _parse(session, document_id, generation)
            parsed = None if found is None else found[1]
            row = (
                None
                if parsed is None
                else (
                    await session.execute(
                        _page_images(parsed).where(artefacts.c.page == page).limit(1)
                    )
                ).one_or_none()
            )
    except DBAPIError as exc:
        raise _db_error(exc, "page image") from exc
    if found is None or row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "page image not found")
    context = {"document_id": str(document_id), "page": page}
    etag = f'"{row.sha256}"'
    cache = CACHE_CONTROL if row.generation == found[0] else FALLBACK_CACHE_CONTROL
    if if_none_match is not None and etag in {t.strip() for t in if_none_match.split(",")}:
        return Response(
            status_code=status.HTTP_304_NOT_MODIFIED,
            headers={"ETag": etag, "Cache-Control": cache},
        )
    await enforce_read_limit(request, tenant_id)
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
        headers={**_IMAGE_HEADERS, "Cache-Control": cache, "ETag": etag},
    )


def _layout(parsed: dict[str, Any]) -> Any:
    # The layout the parse stored with its text, as validate reads it (`ValidateStage._layout`);
    # more than one: the newest row wins, as for the page images.
    return (
        same_parse(parsed, "layout")
        .order_by(artefacts.c.created_at.desc(), artefacts.c.id.desc())
        .limit(1)
    )


def _line_out(line: Line, width: float, height: float) -> LayoutLineOut:
    """The line as the review page may see it: validate's visibility (`validate.layout_of`)."""
    reasons: list[str] = list(line.hidden)
    shown = line.visible_text
    if shown is not None and not drawn_from(shown, line.text):
        shown = ""  # validate reads nothing visible from it either
    if _hidden(line.bbox, width, height):
        x0, x1 = sorted((line.bbox[0], line.bbox[2]))
        y0, y1 = sorted((line.bbox[1], line.bbox[3]))
        off_page = x1 <= 0 or y1 <= 0 or x0 >= width or y0 >= height
        reason = "off_page" if off_page else "tiny"
        if reason not in reasons:
            reasons.append(reason)
        shown = ""
    if not reasons:
        return LayoutLineOut(text=line.text, bbox=line.bbox, hidden=[], visible_text=None)
    text = shown or ""
    return LayoutLineOut(text=text, bbox=line.bbox, hidden=reasons, visible_text=text)


def _layout_pages(data: bytes) -> list[LayoutPageOut] | None:
    """The stored layout's pages, or None when it isn't the parse driver's layout. Nothing of a
    validation error is kept: Pydantic's errors quote the input (document text)."""
    try:
        pages = _LAYOUT_PAGES.validate_python(json.loads(data)["pages"])
    # ValidationError and JSONDecodeError are ValueErrors; RecursionError: nesting json refuses.
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    return [
        LayoutPageOut(
            page=p.page,
            width=p.width,
            height=p.height,
            lines=[_line_out(line, p.width, p.height) for line in p.lines],
        )
        for p in pages
    ]


# The layout answer's version: a change to what the route sends for the same stored bytes (its
# visibility marks, say) changes it, so an ETag a client holds never matches a new reading.
# v2: the answer names its parse's generation (follow-up 920), and so does the ETag.
LAYOUT_ETAG_VERSION: Final = "layout-v2"
# Unlike a page image, a layout is always revalidated: without `generation` the URL names the
# newest one, which a reprocess changes; a generation still waiting for its own parse is served
# an earlier one's until it lands; and a 304 costs no store read.
LAYOUT_CACHE_CONTROL: Final = "private, no-cache"


@router.get(
    "/{document_id}/layout",
    response_model=None,
    responses={
        200: {"model": LayoutOut, "description": "The generation's layout"},
        304: {"description": "Not modified (If-None-Match)"},
        404: {},
        409: {"description": "No layout stored by the generation's parse"},
        502: {"description": "The stored layout is unreadable"},
        503: {},
    },
)
async def page_layout(
    request: Request,
    tenant_id: Tenant,
    document_id: UUID,
    generation: Generation = None,
    if_none_match: Annotated[str | None, Header(max_length=200)] = None,
) -> Response:
    """The layout of the generation's parse, after the tenant check: a 404 for a document the
    tenant doesn't have, a 409 when the generation has no parse or its parse stored no layout.
    Its ETag names the generation, its parse's generation, the stored layout's hash and
    `LAYOUT_ETAG_VERSION`, so the generation's own parse landing later (with the same bytes or
    not) is a new answer; a matching If-None-Match is a 304 before the layout is read, so a
    client asking again costs no store read or validation (wave 14 review)."""
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            found = await _parse(session, document_id, generation)
            parsed = None if found is None else found[1]
            row = None if parsed is None else (await session.execute(_layout(parsed))).one_or_none()
    except DBAPIError as exc:
        raise _db_error(exc, "layout") from exc
    if found is None:
        raise _not_found()
    chosen = found[0]
    if row is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "no layout stored for this generation")
    context = {"document_id": str(document_id), "generation": chosen}
    etag = f'"{LAYOUT_ETAG_VERSION}-{chosen}-{row.generation}-{row.sha256}"'
    headers = {"Cache-Control": LAYOUT_CACHE_CONTROL, "ETag": etag}
    if if_none_match is not None and etag in {t.strip() for t in if_none_match.split(",")}:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    await enforce_read_limit(request, tenant_id)
    unreadable = HTTPException(status.HTTP_502_BAD_GATEWAY, "stored layout is unreadable")
    if not key_matches(row.object_key, row.tenant_id, row.sha256) or row.tenant_id != tenant_id:
        log.error("layout key does not match its row", extra=context)
        raise unreadable
    if row.size_bytes > MAX_LAYOUT_BYTES:
        log.error("layout larger than the API reads", extra=context)
        raise unreadable
    store: BlobStore = request.app.state.blobstore
    chunks: list[bytes] = []
    try:
        async for chunk in store.stream(ARTEFACTS, row.object_key, max_bytes=MAX_LAYOUT_BYTES):
            chunks.append(chunk)
    except BlobUnavailableError as exc:
        log.warning("layout: object store unavailable", extra=context)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "object store unavailable, retry later"
        ) from exc
    except BlobStoreError as exc:  # not found, corrupt, too large, refused
        log.error("layout unreadable: %s", type(exc).__name__, extra=context)
        raise unreadable from exc
    pages = await asyncio.to_thread(_layout_pages, b"".join(chunks))
    if pages is None:
        log.error("layout does not match the parser's layout", extra=context)
        raise unreadable
    body = LayoutOut(
        document_id=document_id, generation=chosen, parse_generation=row.generation, pages=pages
    )
    return Response(body.model_dump_json(), media_type="application/json", headers=headers)
