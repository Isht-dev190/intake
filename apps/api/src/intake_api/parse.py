"""The parse stage's driver side (ADR 0010): trusted, holds the `parse_driver` keys.

It reads the upload from the object store, sends the bytes to the untrusted parser over the
internal network, validates the response as untrusted data, and stores the results as
immutable artefacts: the parsed text, the layout (lines with boxes, per page) and page images.
The parser itself holds no credentials and reaches nothing but this driver's requests.

Waiting for the parser is not an attempt (ADR 0010; follow-up 26): a parser that doesn't get
ready within `ready_timeout_s`, or stays busy, defers the document (`ParserNotReady`) for
`NOT_READY_RETRY_S` plus jitter instead of failing it. A redirect from `/parse` is never
followed and is permanent: the parser has no reason to send one, so it is logged as an error.
"""

import asyncio
import base64
import json
import logging
import random
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Annotated, Final

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from intake_api.blobstore import (
    ARTEFACTS,
    UPLOADS,
    BlobAccessDeniedError,
    BlobCorruptError,
    BlobNotFoundError,
    BlobStore,
    blob_key,
    sha256_hex,
)
from intake_api.queue import Deferred, PermanentError
from intake_api.stages import NewArtefact, StageJob, StageResult

log = logging.getLogger(__name__)

# Bounds on what the parser may send back: its output is untrusted (ADR 0010).
MAX_RESPONSE_BYTES: Final = 64 * 1024 * 1024
MAX_PAGES: Final = 50
MAX_LINES_PER_PAGE: Final = 5000
MAX_TEXT_CHARS: Final = 2_000_000
MAX_IMAGE_B64_CHARS: Final = 16 * 1024 * 1024

# How long a document waits after the parser didn't get ready (or stayed busy), plus a random
# 0 to `NOT_READY_JITTER_S` so waiting documents don't all come back at once. First values,
# not measured.
NOT_READY_RETRY_S: Final = 60.0
NOT_READY_JITTER_S: Final = 30.0


class ParserNotReadyError(TimeoutError):
    """The parser didn't become free in time: it is down, recycling, or busy with other
    drivers' documents. Not this document's fault, so the stage defers instead of failing."""


Coordinate = Annotated[float, Field(ge=-1e6, le=1e6, allow_inf_nan=False)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Line(_Strict):
    text: str = Field(max_length=4000)
    # x0, y0, x1, y1 in page points, origin top-left.
    bbox: tuple[Coordinate, Coordinate, Coordinate, Coordinate]
    confidence: float | None = Field(default=None, ge=0, le=1)


class Page(_Strict):
    page: int = Field(ge=1, le=MAX_PAGES)
    width: float = Field(gt=0, le=1e6, allow_inf_nan=False)
    height: float = Field(gt=0, le=1e6, allow_inf_nan=False)
    lines: list[Line] = Field(max_length=MAX_LINES_PER_PAGE)
    image_png_b64: str | None = Field(default=None, max_length=MAX_IMAGE_B64_CHARS)


class ParserInfo(_Strict):
    name: str = Field(max_length=100)
    version: str = Field(max_length=100)
    ocr: str = Field(max_length=200)

    @field_validator("name", "version", "ocr")
    @classmethod
    def _storable(cls, value: str) -> str:
        # These go to the artefacts' `producer` (text) and `metadata` (jsonb), which refuse
        # U+0000: refused here, before anything is stored, not as a database error at finish.
        if "\x00" in value:
            raise ValueError("contains a NUL character")
        return value


class ParseResponse(_Strict):
    parser: ParserInfo
    text: str = Field(max_length=MAX_TEXT_CHARS)
    pages: list[Page] = Field(min_length=1, max_length=MAX_PAGES)

    @field_validator("pages")
    @classmethod
    def _pages_numbered_in_order(cls, pages: list[Page]) -> list[Page]:
        # Pages 1..n in order. Checked here, before anything is stored: the artefacts table
        # would refuse duplicate page_image rows only after their objects were written.
        if [p.page for p in pages] != list(range(1, len(pages) + 1)):
            raise ValueError("pages must be numbered 1..n in order")
        return pages


@dataclass(frozen=True)
class ParserClient:
    """Talks to the parser supervisor. `ready_timeout_s` bounds the wait for an idle parser,
    which does not count as an attempt; `timeout_s` bounds one parse, start to last byte.
    `poll_s` is the first wait between readiness checks (doubling up to 5 s); `transport`
    replaces the network in tests. The defaults keep `ready_timeout_s + timeout_s` under the
    stage's own timeout (`StageRunner.timeout_s`), so the ready-wait is not cut off by it."""

    base_url: str
    timeout_s: float = 150.0
    ready_timeout_s: float = 120.0
    poll_s: float = 0.5
    transport: httpx.AsyncBaseTransport | None = None

    async def wait_ready(self, http: httpx.AsyncClient, deadline: float | None = None) -> None:
        if deadline is None:
            deadline = time.monotonic() + self.ready_timeout_s
        delay = self.poll_s
        while True:
            try:
                response = await http.get(f"{self.base_url}/ready", timeout=5.0)
                if response.status_code == 200:
                    return
            except httpx.TransportError:
                pass  # starting up, or recycling between documents
            if time.monotonic() > deadline:
                raise ParserNotReadyError("parser not ready")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 5.0)

    async def parse(self, data: bytes, content_type: str) -> ParseResponse:
        async with httpx.AsyncClient(follow_redirects=False, transport=self.transport) as http:
            # One readiness deadline across every busy retry, so the wait is bounded overall.
            deadline = time.monotonic() + self.ready_timeout_s
            for _ in range(5):
                await self.wait_ready(http, deadline)
                status, body = await self._post(http, data, content_type)
                # Busy means another driver won the race for the idle parser: wait again.
                if status != 503:
                    return _check(status, body)
            raise ParserNotReadyError("parser stayed busy")

    async def _post(
        self, http: httpx.AsyncClient, data: bytes, content_type: str
    ) -> tuple[int, bytes]:
        """One parse request. The reply is read raw, in chunks, so an oversized one is cut off at
        the bound and never held whole. It must come uncompressed: httpx would decode any
        `content-encoding` (stacked ones too) without limiting the expansion, so a small gzip
        body could inflate to gigabytes before a decoded-size check ran (review 1.4, H3). The
        overall timeout also stops a slow drip (httpx's own timeouts are per read)."""
        async with (
            asyncio.timeout(self.timeout_s),
            http.stream(
                "POST",
                f"{self.base_url}/parse",
                content=data,
                headers={"content-type": content_type, "accept-encoding": "identity"},
                timeout=self.timeout_s,
            ) as response,
        ):
            if response.status_code != 200:
                return response.status_code, b""
            _check_framing(response.headers)
            body = bytearray()
            async for chunk in response.aiter_raw():
                body += chunk
                if len(body) > MAX_RESPONSE_BYTES:
                    raise PermanentError("parser response too large")
            return 200, bytes(body)


def _check_framing(headers: httpx.Headers) -> None:
    """Refuse, before reading any of the body, a reply that is encoded or declares too much."""
    encodings = [
        e.strip().lower() for v in headers.get_list("content-encoding") for e in v.split(",")
    ]
    if any(e not in ("", "identity") for e in encodings):
        raise PermanentError("parser response is content-encoded")
    declared = headers.get_list("content-length")
    if declared:
        try:
            sizes = {int(v) for v in declared}
        except ValueError:
            sizes = set()
        if len(sizes) != 1 or min(sizes) < 0:
            raise PermanentError("parser response has a malformed content-length")
        if sizes.pop() > MAX_RESPONSE_BYTES:
            raise PermanentError("parser response too large")


def _check(status: int, body: bytes) -> ParseResponse:
    if status in (413, 415, 422):
        raise PermanentError(f"parser refused the document ({status})")
    if 300 <= status < 400:
        # The parser never redirects: one means it isn't the code we built (compromised or
        # misconfigured). Never followed (`follow_redirects=False`); the document goes dead,
        # where an operator sees it, and the line below is the security signal.
        log.error("parser answered a redirect (%d); not followed", status)
        raise PermanentError(f"parser answered a redirect ({status})")
    if status != 200:
        # 5xx, 504 (parse timed out): transient; the queue retries with backoff, then dead.
        raise RuntimeError(f"parser answered {status}")
    try:
        return ParseResponse.model_validate_json(body)
    except ValidationError as exc:
        # The same document gives the same output: retrying won't fix it.
        count = exc.error_count()
        types = ", ".join(sorted({e["type"] for e in exc.errors(include_input=False)}))
    # Error types only, raised after the `except`, so nothing is chained, not even as context:
    # Pydantic's errors quote the input (document text), which the logged traceback would print.
    raise PermanentError(f"parser response failed validation: {count} errors ({types})")


@dataclass(frozen=True)
class ParseStage:
    """The parse stage's work function for `StageRunner("parse", ...)`."""

    store: BlobStore
    parser: ParserClient
    rng: random.Random = field(default_factory=random.Random, compare=False, repr=False)

    async def __call__(self, job: StageJob) -> StageResult:
        doc = job.document
        try:
            data = await self.store.get(UPLOADS, doc.object_key)
        except (BlobNotFoundError, BlobCorruptError, BlobAccessDeniedError) as exc:
            raise PermanentError(f"upload unreadable: {type(exc).__name__}") from exc
        if sha256_hex(data) != doc.sha256:
            raise PermanentError("upload does not match the document's hash")

        try:
            parsed = await self.parser.parse(data, doc.content_type)
        except ParserNotReadyError as exc:
            wait = NOT_READY_RETRY_S + self.rng.uniform(0, NOT_READY_JITTER_S)
            raise Deferred(datetime.now(UTC) + timedelta(seconds=wait), type(exc).__name__) from exc
        producer = f"{parsed.parser.name}-{parsed.parser.version}"[:100]
        metadata = {"parser": parsed.parser.model_dump(), "pages": len(parsed.pages)}

        artefacts = [
            await self._store(
                job,
                "parsed_text",
                producer,
                None,
                parsed.text.encode(),
                "text/plain; charset=utf-8",
                metadata,
            ),
            await self._store(
                job,
                "layout",
                producer,
                None,
                json.dumps(
                    {"pages": [p.model_dump(exclude={"image_png_b64"}) for p in parsed.pages]},
                    separators=(",", ":"),
                ).encode(),
                "application/json",
                metadata,
            ),
        ]
        for page in parsed.pages:
            if page.image_png_b64 is None:
                continue
            try:
                png = base64.b64decode(page.image_png_b64, validate=True)
            except ValueError as exc:  # binascii.Error, or a non-ASCII character
                raise PermanentError("page image is not base64") from exc
            if not png.startswith(b"\x89PNG\r\n\x1a\n"):
                raise PermanentError("page image is not a PNG")
            page_meta = {"width": page.width, "height": page.height, "parser": metadata["parser"]}
            artefacts.append(
                await self._store(
                    job, "page_image", producer, page.page, png, "image/png", page_meta
                )
            )
        log.info(
            "parsed: %d pages, %d chars",
            len(parsed.pages),
            len(parsed.text),
            extra={"document_id": str(doc.id)},
        )
        return StageResult("parsed", artefacts)

    async def _store(
        self,
        job: StageJob,
        kind: str,
        producer: str,
        page: int | None,
        data: bytes,
        content_type: str,
        metadata: dict[str, object],
    ) -> NewArtefact:
        digest = sha256_hex(data)
        key = blob_key(job.document.tenant_id, digest)
        # Stored before the stage's finishing transaction; an object whose row never lands is
        # an orphan (follow-up 18), never a row without its object.
        await self.store.put(ARTEFACTS, key, data, content_type)
        return NewArtefact(kind, producer, key, digest, len(data), page, dict(metadata))
