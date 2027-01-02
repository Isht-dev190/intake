"""The parse stage's driver side (ADR 0010): trusted, holds the `parse_driver` keys.

It reads the upload from the object store, sends the bytes to the untrusted parser over the
internal network, validates the response as untrusted data, and stores the results as
immutable artefacts: the parsed text, the layout (lines with boxes, per page) and page images.
The parser itself holds no credentials and reaches nothing but this driver's requests.

Waiting for the parser is not an attempt (ADR 0010; follow-up 26): a parser that doesn't get
ready within `ready_timeout_s`, or stays busy, defers the document (`ParserNotReady`) for
`NOT_READY_RETRY_S` plus jitter instead of failing it. A redirect from `/parse` is never
followed and is permanent: the parser has no reason to send one, so it is logged as an error.

Every failure the driver can tell apart has its own exception class (follow-up 144): the stage
runner stores the class name as the stage run's `error_class`, and `ParseStage` logs one line
with the class, a bounded content-free detail, the parser's HTTP status and the elapsed time.
Neither ever carries the parser's reply text, which is untrusted and may quote the document.
"""

import asyncio
import base64
import json
import logging
import random
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, ClassVar, Final, Literal

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)

from intake_api.blobstore import (
    ARTEFACTS,
    UPLOADS,
    BlobAccessDeniedError,
    BlobCorruptError,
    BlobNotFoundError,
    BlobStore,
    blob_key,
    key_matches,
    sha256_hex,
)
from intake_api.queue import Deferred, PermanentError
from intake_api.stages import NewArtefact, StageJob, StageResult

log = logging.getLogger(__name__)

# Bounds on what the parser may send back: its output is untrusted (ADR 0010).
MAX_RESPONSE_BYTES: Final = 64 * 1024 * 1024
# Pages in a live reply from the parser: the child's own bound (`MAX_PAGES` in
# apps/parser/src/intake_parser/child.py), which refuses a longer document as `too many pages`
# (`ParseTooManyPages`). A first value from the follow-up 362 probes (parser image built at
# 77a5d67, parse-driver image at f44a03a; one dev machine, text-only synthetic pages, one run
# per size): 50 pages timed out at the parse's 120 s limit (`parse-pages-20261229-235251-540-32bd`),
# 25 parsed in 66.8 s (`parse-pages-20261229-235457-377-0de4`), 10 in 39.8 s
# (`parse-pages-20261229-235607-634-a07b`).
MAX_PAGES: Final = 25
# Pages in what is already stored (layouts, page images, the eval's cached replies): the bound
# before follow-up 362, so a document parsed then with up to 50 pages stays readable. Only a
# live reply is held to MAX_PAGES (`ParseResponse`); `Page` and `StoredParseResponse` take this.
STORED_MAX_PAGES: Final = 50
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


# -- failure diagnosis (follow-up 144) ----------------------------------------------------------
# The parser's error replies are small JSON (`{"error": "..."}`); more than this is not one.
MAX_ERROR_BODY_BYTES: Final = 4096
MAX_DETAIL_CHARS: Final = 300
_PRINTABLE: Final = frozenset(chr(c) for c in range(0x20, 0x7F))


class ParseFailure(Exception):
    """A diagnosed parse failure. The class name is the reason (stored as the stage run's
    `error_class`); `detail` and the message are built only from fixed text, numbers and schema
    field names, never from the parser's reply. `status` is the parser's HTTP status, if any."""

    summary: ClassVar[str] = "parse failed"

    def __init__(self, detail: str = "", *, status: int | None = None) -> None:
        self.detail = "".join(c for c in detail if c in _PRINTABLE)[:MAX_DETAIL_CHARS]
        self.status = status
        message = self.summary + (f" ({status})" if status is not None else "")
        super().__init__(f"{message}: {self.detail}" if self.detail else message)


class PermanentParseFailure(ParseFailure, PermanentError):
    """The same document fails the same way again: the stage goes dead after one attempt."""


class TransientParseFailure(ParseFailure, RuntimeError):
    """Retried with backoff, then dead (the queue's policy)."""


class UploadUnreadable(PermanentParseFailure):
    summary = "upload unreadable"


class UploadHashMismatch(PermanentParseFailure):
    summary = "upload does not match the document's hash"


class UploadKeyMismatch(PermanentParseFailure):
    """The document row names an object key that is not its own tenant's and hash's
    (`blobstore.key_matches`, follow-up 141): it is never read, even if the bytes would match."""

    summary = "upload's object key is not its tenant's and hash's"


class ParseInputTooLarge(PermanentParseFailure):
    """413: the supervisor's length check (empty, or over `INTAKE_PARSER_MAX_BYTES`)."""

    summary = "parser refused the document as too large"


class ParseUnsupportedType(PermanentParseFailure):
    """415 from the supervisor, or 422 from a child with no reader for the type."""

    summary = "parser refused the document's type"


class ParseUnreadableDocument(PermanentParseFailure):
    """422: Docling could not convert it, or it has no pages."""

    summary = "parser refused the document as unreadable"


class ParseTooManyPages(PermanentParseFailure):
    """422: the document has more than the parser's `MAX_PAGES` pages (a PDF's pages, or an
    image's frames), refused before any page is read (follow-up 362)."""

    summary = "parser refused the document as too long"


class ParseRefused(PermanentParseFailure):
    """422 with a reason this driver doesn't know (the child's text is never stored)."""

    summary = "parser refused the document"


class ParserRedirected(PermanentParseFailure):
    summary = "parser answered a redirect"


class ParseOutputTooLarge(PermanentParseFailure):
    summary = "parser response too large"


class ParseOutputMalformed(PermanentParseFailure):
    """The reply's framing: a content-encoding, or a malformed content-length."""

    summary = "parser response refused"


class ParseOutputInvalid(PermanentParseFailure):
    summary = "parser response failed validation"


class ParsePageImageTooLarge(PermanentParseFailure):
    """The reply failed validation only because page images exceed `MAX_IMAGE_B64_CHARS`."""

    summary = "parser response failed validation: page image too large"


class ParsePageImageInvalid(PermanentParseFailure):
    summary = "page image invalid"


class ParseTimedOut(TransientParseFailure):
    """504: the supervisor killed the child at its time limit (`INTAKE_PARSER_TIMEOUT_S`)."""

    summary = "parser timed out the parse"


class ParseChildKilled(TransientParseFailure):
    """500, the child died of SIGKILL while the supervisor waited for it. The supervisor only
    kills after the wait (and answers 504 at its time limit), so the sender was outside it:
    usually the kernel's OOM killer at the container's memory limit (runbook parse-sandbox)."""

    summary = "parser child was killed"


class ParseChildFailed(TransientParseFailure):
    """500, the child exited non-zero or died of another signal (`detail` says which)."""

    summary = "parser child failed"


class ParseChildOutputTooLarge(TransientParseFailure):
    """502: the child wrote more than the supervisor's output cap."""

    summary = "parser child output too large"


class ParserRecycling(TransientParseFailure):
    """502: the supervisor's cleanup failed and the container is restarting."""

    summary = "parser recycling"


class ParserHttpError(TransientParseFailure):
    summary = "parser answered"


class ParserConnectionLost(TransientParseFailure):
    """The connection broke mid-parse: the container restarted or its supervisor died."""

    summary = "parser connection lost"


class ParseDriverTimedOut(ParseFailure, TimeoutError):
    """The driver's own bound on one parse (`ParserClient.timeout_s`) ran out."""

    summary = "parse exceeded the driver's timeout"


# The child's refusal reasons (apps/parser/src/intake_parser/child.py), matched as suffixes of
# the supervisor's 422 message: fixed text in, a fixed class and detail out.
_CHILD_REFUSALS: Final[tuple[tuple[str, type[PermanentParseFailure], str], ...]] = (
    ("unsupported content type", ParseUnsupportedType, "the child has no reader for this type"),
    ("the parser could not read this document", ParseUnreadableDocument, "conversion error"),
    ("no pages", ParseUnreadableDocument, "no pages"),
    ("too many pages", ParseTooManyPages, f"over {MAX_PAGES} pages"),
    ("unsupported document", ParseUnreadableDocument, "no reason given"),
)
_CHILD_EXIT: Final = re.compile(r"parser child exited (-?\d{1,4})")
# Linux signal numbers (the child runs in a Linux container), for the detail only.
_SIGNALS: Final = {
    6: "SIGABRT",
    7: "SIGBUS",
    9: "SIGKILL",
    11: "SIGSEGV",
    15: "SIGTERM",
    24: "SIGXCPU",
    25: "SIGXFSZ",
}
_SIGKILL: Final = 9


def _error_text(body: bytes) -> str | None:
    """The supervisor's `{"error": "..."}` message, or None. Untrusted: only compared against
    fixed strings, never logged or stored."""
    try:
        value = json.loads(body)
    except (ValueError, RecursionError):
        return None
    error = value.get("error") if isinstance(value, dict) else None
    return error if isinstance(error, str) else None


def _child_exit(code: int) -> TransientParseFailure:
    if code < 0:
        detail = f"signal {-code} ({_SIGNALS.get(-code, 'unknown')})"
        if -code == _SIGKILL:
            return ParseChildKilled(detail, status=500)
        return ParseChildFailed(detail, status=500)
    return ParseChildFailed(f"exit code {code}", status=500)


def _refusal(status: int, body: bytes) -> ParseFailure:
    """The failure a non-200, non-redirect answer stands for."""
    text = _error_text(body)
    if status == 413:
        return ParseInputTooLarge("the supervisor's length check", status=status)
    if status == 415:
        return ParseUnsupportedType("not a type the supervisor accepts", status=status)
    if status == 422:
        for suffix, cls, detail in _CHILD_REFUSALS:
            if text is not None and text.endswith(suffix):
                return cls(detail, status=status)
        return ParseRefused("reason not recognised", status=status)
    if status == 504:
        return ParseTimedOut("the supervisor's per-document time limit", status=status)
    if status == 500 and text is not None and (match := _CHILD_EXIT.fullmatch(text)):
        return _child_exit(int(match[1]))
    if status == 502 and text == "parser output too large":
        return ParseChildOutputTooLarge("over the supervisor's output cap", status=status)
    if status == 502 and text == "parser recycling":
        return ParserRecycling("the container restarts after a failed cleanup", status=status)
    return ParserHttpError(status=status)


Coordinate = Annotated[float, Field(ge=-1e6, le=1e6, allow_inf_nan=False)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# Why a PDF line holds text a person can't see (follow-up 86; the parser's `child.RENDER_MODE`
# and the rest): an invisible render mode, off the page, overprinting other text, too little ink
# in the rendered page, a page the parser could not check, glyphs too small to read, or drawn
# glyphs other than the text read (/ActualText).
HiddenReason = Literal[
    "render_mode", "off_page", "overlap", "no_ink", "unverified", "tiny", "actual_text"
]


class Line(_Strict):
    text: str = Field(max_length=4000)
    # x0, y0, x1, y1 in page points, origin top-left.
    bbox: tuple[Coordinate, Coordinate, Coordinate, Coordinate]
    confidence: float | None = Field(default=None, ge=0, le=1)
    # Set together by parsers from `+child.4` on (follow-up 86) when part of the line is text a
    # person can't see: why, and the text of the parts they can (empty: none). Absent from
    # older parsers' replies and stored layouts, which read as all visible.
    hidden: tuple[HiddenReason, ...] = Field(default=(), max_length=7)
    visible_text: str | None = Field(default=None, max_length=4000)

    @model_validator(mode="after")
    def _hidden_with_visible_text(self) -> "Line":
        if bool(self.hidden) != (self.visible_text is not None):
            raise ValueError("hidden and visible_text come together")
        return self

    @model_serializer(mode="wrap")
    def _marks_only_when_hidden(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # The stored layout of an unmarked line stays as before follow-up 86.
        data: dict[str, Any] = handler(self)
        if not self.hidden:
            data.pop("hidden", None)
            data.pop("visible_text", None)
        return data


class ImageNote(_Strict):
    """Why a page's image in the reply is not the image as rendered (parser `+child.6` on,
    follow-up 322). `dropped`: no image was sent, because an image input's frame failed to open
    (`unreadable`), Docling gave the PDF page none (`not_rendered`), or no size tried fit the
    reply's budget (`over_budget`). `scaled`: the image was shrunk to fit the budget, both sides
    by `scale` (between 0 and 1). Kept in the artefacts' metadata, never in the stored layout."""

    action: Literal["dropped", "scaled"]
    reason: Literal["unreadable", "not_rendered", "over_budget"]
    scale: float | None = Field(default=None, gt=0, lt=1, allow_inf_nan=False)

    @model_validator(mode="after")
    def _scale_when_scaled(self) -> "ImageNote":
        if (self.action == "scaled") != (self.scale is not None):
            raise ValueError("a scale comes with a scaled image only")
        if self.action == "scaled" and self.reason != "over_budget":
            raise ValueError("an image is scaled only to fit the budget")
        return self

    @model_serializer(mode="wrap")
    def _scale_only_when_scaled(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if self.scale is None:
            data.pop("scale", None)
        return data


class Page(_Strict):
    # STORED_MAX_PAGES: stored layouts read pages as this model. A live reply's pages are
    # numbered 1..n with n at most MAX_PAGES (`ParseResponse`).
    page: int = Field(ge=1, le=STORED_MAX_PAGES)
    width: float = Field(gt=0, le=1e6, allow_inf_nan=False)
    height: float = Field(gt=0, le=1e6, allow_inf_nan=False)
    lines: list[Line] = Field(max_length=MAX_LINES_PER_PAGE)
    image_png_b64: str | None = Field(default=None, max_length=MAX_IMAGE_B64_CHARS)
    # True from parser `+child.5` on, on every PDF page (review of follow-up 86): its lines were
    # checked for text a person can't see, so validate trusts a value only if it is found in
    # visible text (`rules.Layout.checked`). Absent (False) from older parsers and images.
    visibility_checked: bool = False
    # From parser `+child.6` on (follow-up 322): set in the reply when the page's image was
    # dropped or scaled down; absent when it is sent as rendered, and from older parsers (which
    # say neither). Never stored in the layout (`LAYOUT_EXCLUDED`): the artefacts' metadata holds
    # it, so a stored layout is what it was before and readers without the field still read it.
    image_note: ImageNote | None = None

    @model_serializer(mode="wrap")
    def _checked_only_when_set(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # The stored layout of an unchecked page stays as before.
        data: dict[str, Any] = handler(self)
        if not self.visibility_checked:
            data.pop("visibility_checked", None)
        return data


# What a reply's page holds that the stored layout leaves out: the image (its own artefact) and
# the image's note (in the artefacts' metadata).
LAYOUT_EXCLUDED: Final = frozenset({"image_png_b64", "image_note"})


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
    # At most MAX_PAGES, numbered 1..n: no page of a live reply is past MAX_PAGES.
    pages: list[Page] = Field(min_length=1, max_length=MAX_PAGES)

    @field_validator("pages")
    @classmethod
    def _pages_numbered_in_order(cls, pages: list[Page]) -> list[Page]:
        # Pages 1..n in order. Checked here, before anything is stored: the artefacts table
        # would refuse duplicate page_image rows only after their objects were written.
        if [p.page for p in pages] != list(range(1, len(pages) + 1)):
            raise ValueError("pages must be numbered 1..n in order")
        # A note matches the image the reply holds: a dropped image has none, a scaled one has
        # one; a page with no note may lack one (parsers before `+child.6`).
        for p in pages:
            note = p.image_note
            if note is not None and (note.action == "dropped") != (p.image_png_b64 is None):
                raise ValueError("a dropped image has no image_png_b64, a scaled one has one")
        return pages


class StoredParseResponse(ParseResponse):
    """A reply as it was stored, for readers of stored replies (the eval's parse cache): the
    same checks, up to STORED_MAX_PAGES pages, so one cached before follow-up 362 still reads.
    Never for a reply from the parser."""

    pages: list[Page] = Field(min_length=1, max_length=STORED_MAX_PAGES)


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
        overall timeout also stops a slow drip (httpx's own timeouts are per read). A non-200
        reply's body is read only up to `MAX_ERROR_BODY_BYTES`, for its error code."""
        try:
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
                    return response.status_code, await _error_body(response)
                _check_framing(response.headers)
                body = bytearray()
                async for chunk in response.aiter_raw():
                    body += chunk
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise ParseOutputTooLarge(f"over {MAX_RESPONSE_BYTES} bytes")
                return 200, bytes(body)
        except httpx.TimeoutException as exc:
            raise ParseDriverTimedOut(type(exc).__name__) from exc
        except httpx.TransportError as exc:
            raise ParserConnectionLost(type(exc).__name__) from exc
        except TimeoutError:
            raise ParseDriverTimedOut(f"over {self.timeout_s:g} s") from None


async def _error_body(response: httpx.Response) -> bytes:
    """Up to `MAX_ERROR_BODY_BYTES` of an error reply, raw; nothing if it is encoded or longer."""
    if _encodings(response.headers):
        return b""
    body = bytearray()
    async for chunk in response.aiter_raw():
        body += chunk
        if len(body) > MAX_ERROR_BODY_BYTES:
            return b""
    return bytes(body)


def _encodings(headers: httpx.Headers) -> list[str]:
    """Every content-encoding other than identity."""
    encodings = (
        e.strip().lower() for v in headers.get_list("content-encoding") for e in v.split(",")
    )
    return [e for e in encodings if e not in ("", "identity")]


def _check_framing(headers: httpx.Headers) -> None:
    """Refuse, before reading any of the body, a reply that is encoded or declares too much."""
    if _encodings(headers):
        raise ParseOutputMalformed("content-encoded")
    declared = headers.get_list("content-length")
    if declared:
        try:
            sizes = {int(v) for v in declared}
        except ValueError:
            sizes = set()
        if len(sizes) != 1 or min(sizes) < 0:
            raise ParseOutputMalformed("malformed content-length")
        if sizes.pop() > MAX_RESPONSE_BYTES:
            raise ParseOutputTooLarge(f"declares over {MAX_RESPONSE_BYTES} bytes")


# Field names the reply's schema defines: a validation error's location is reported with these,
# indexes as `*`, and anything else (an unknown key: its name is the parser's) as `?`.
_FIELD_NAMES: Final = frozenset(
    name
    for model in (Line, Page, ImageNote, ParserInfo, ParseResponse)
    for name in model.model_fields
)
_ERROR_TYPE: Final = re.compile(r"[a-z_]{1,40}")
_PAGE_IMAGE: Final = "pages.*.image_png_b64"


def _where(loc: Sequence[int | str]) -> str:
    parts = ["*" if isinstance(p, int) else p if p in _FIELD_NAMES else "?" for p in loc]
    return ".".join(parts) or "(root)"


def _invalid(exc: ValidationError) -> PermanentParseFailure:
    count = exc.error_count()
    found = sorted(
        {
            (e["type"] if _ERROR_TYPE.fullmatch(e["type"]) else "?", _where(e["loc"]))
            for e in exc.errors(include_input=False, include_url=False, include_context=False)
        }
    )
    if found == [("string_too_long", _PAGE_IMAGE)]:
        return ParsePageImageTooLarge(
            f"{count} page image(s) over {MAX_IMAGE_B64_CHARS} base64 characters"
        )
    shown = ", ".join(f"{kind} at {where}" for kind, where in found[:5])
    more = f", {len(found) - 5} more" if len(found) > 5 else ""
    return ParseOutputInvalid(f"{count} errors: {shown}{more}")


def _check(status: int, body: bytes) -> ParseResponse:
    if 300 <= status < 400:
        # The parser never redirects: one means it isn't the code we built (compromised or
        # misconfigured). Never followed (`follow_redirects=False`); the document goes dead,
        # where an operator sees it, and the line below is the security signal.
        log.error("parser answered a redirect (%d); not followed", status)
        raise ParserRedirected(status=status)
    if status != 200:
        # 413, 415, 422: permanent. 5xx, 504 (parse timed out): transient; the queue retries
        # with backoff, then dead. The error body only picks the class.
        raise _refusal(status, body)
    try:
        return ParseResponse.model_validate_json(body)
    except ValidationError as exc:
        # The same document gives the same output: retrying won't fix it.
        failure = _invalid(exc)
    # Error types and field names only, raised after the `except`, so nothing is chained, not
    # even as context: Pydantic's errors quote the input (document text), which the logged
    # traceback would print.
    raise failure


@dataclass(frozen=True)
class ParseStage:
    """The parse stage's work function for `StageRunner("parse", ...)`."""

    store: BlobStore
    parser: ParserClient
    rng: random.Random = field(default_factory=random.Random, compare=False, repr=False)

    async def __call__(self, job: StageJob) -> StageResult:
        started = time.monotonic()
        try:
            return await self._parse(job)
        except ParseFailure as exc:
            # One content-free line per failed attempt (follow-up 144); the stage runner then
            # records the class as the run's `error_class` and logs the outcome.
            log.warning(
                "parse failed: %s",
                type(exc).__name__,
                extra={
                    "document_id": str(job.document.id),
                    "error_class": type(exc).__name__,
                    "parse_detail": exc.detail,
                    "parser_status": exc.status,
                    "parse_elapsed_ms": round((time.monotonic() - started) * 1000),
                },
            )
            raise

    async def _parse(self, job: StageJob) -> StageResult:
        doc = job.document
        if not key_matches(doc.object_key, doc.tenant_id, doc.sha256):
            raise UploadKeyMismatch()
        try:
            data = await self.store.get(UPLOADS, doc.object_key)
        except (BlobNotFoundError, BlobCorruptError, BlobAccessDeniedError) as exc:
            raise UploadUnreadable(type(exc).__name__) from exc
        if sha256_hex(data) != doc.sha256:
            raise UploadHashMismatch()

        try:
            parsed = await self.parser.parse(data, doc.content_type)
        except ParserNotReadyError as exc:
            wait = NOT_READY_RETRY_S + self.rng.uniform(0, NOT_READY_JITTER_S)
            raise Deferred(datetime.now(UTC) + timedelta(seconds=wait), type(exc).__name__) from exc
        producer = f"{parsed.parser.name}-{parsed.parser.version}"[:100]
        metadata: dict[str, object] = {
            "parser": parsed.parser.model_dump(),
            "pages": len(parsed.pages),
        }
        # A page whose image was dropped has no page_image artefact to say so (follow-up 322):
        # the text and layout artefacts hold every page's note, keyed by page number (jsonb keys
        # are strings). Absent when every image is as rendered.
        notes = {
            str(p.page): p.image_note.model_dump() for p in parsed.pages if p.image_note is not None
        }
        if notes:
            metadata["page_image_notes"] = notes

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
                    {"pages": [p.model_dump(exclude=set(LAYOUT_EXCLUDED)) for p in parsed.pages]},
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
            except ValueError:  # binascii.Error, or a non-ASCII character
                raise ParsePageImageInvalid(f"page {page.page} is not base64") from None
            if not png.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ParsePageImageInvalid(f"page {page.page} is not a PNG")
            page_meta = {"width": page.width, "height": page.height, "parser": metadata["parser"]}
            if page.image_note is not None:  # scaled down to fit (follow-up 322)
                page_meta["image_note"] = page.image_note.model_dump()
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
