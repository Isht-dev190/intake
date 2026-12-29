"""Email intake, .eml first (S6.3, D22; ADR 0022). `POST /emails` takes one raw RFC 5322 message
(`Content-Type: message/rfc822`). Each attachment whose bytes are an accepted receipt format
(the upload allow-list, `intake_api.uploads`) becomes a document in the caller's tenant with
`source = 'email'`, stored and queued exactly as an upload is (`documents.store_document`).
The IMAP poller (`intake_api.imap`) feeds the same planning and storing functions
(`plan_message`, `store_attachments`).

What is kept (PII minimisation, ADR 0022): the attachment's bytes, its cleaned filename and its
sniffed type, plus an idempotency key `email:m-<sha256 of the Message-ID>:<sha256 of the
attachment>` (`email:r-<sha256 of the whole message>:...` when the message has no single usable
Message-ID). From, To, Subject, the date and the body are not stored or logged: receipts' data
come from the attachments, and the key is enough to dedupe and to trace a document back to its
message (hash the Message-ID you have). The same message, or a re-delivered copy with the same
Message-ID, creates no second document for the same attachment bytes; each attachment is its
own transaction, so a retry after a failure part way through finishes the rest.

Threat model (also docs/security/threat-model.md, addendum "email intake"):
- **The message is untrusted data.** The body (text/plain, text/html) is never stored, rendered,
  executed or sent to a model; it is not extracted from in this version. Instructions in it
  have no reader. An attachment is untrusted like an upload: its type comes from its bytes, never
  from the declared MIME type or the filename, and it is parsed only in the sandbox (ADR 0010).
- **Header injection and path tricks in filenames.** The filename (RFC 2231 or encoded-word
  decoded by the stdlib) goes through `clean_filename`: control characters (CR, LF, bidi) are
  dropped and any path is cut to its last component. It is a display string only; the storage
  key is `{tenant}/{sha256}` (ADR 0013). Filenames are not logged.
- **Resource exhaustion.** Before the body is read: `Content-Length` against
  `email_max_bytes` (413). Before parsing: the top-level header block, and a count of boundary
  lines and of `multipart/` or `message/` Content-Type lines, so a message of thousands of tiny
  parts or deeply nested messages is refused without building its tree. Every precheck splits
  lines as the parser does, on LF, CR and CRLF, so a body of bare-CR lines can't hide its parts
  from them; and the line count
  against the size (`MIN_BYTES_PER_LINE`), since the parser's memory grows with the lines: a
  message of short or empty lines is refused before it is parsed (follow-up 101). After
  parsing, before any decoding: the exact part count, nesting depth, attachment count and each
  part's header size. A part whose encoded size already implies more than `upload_max_bytes` is
  skipped without decoding. Base64 only shrinks when decoded; archives are not an accepted type
  and are never opened, so there is no decompression to bomb. Parsing runs in a worker thread so
  one large message doesn't stall the event loop.
- **Encrypted and signed content.** S/MIME and PGP parts are skipped and reported, never
  decrypted (the API holds no keys and should not).
- **Spoofed Message-ID.** A sender can reuse another message's Message-ID; keys are scoped to
  the tenant and include the attachment's hash, so a reused ID can neither hide a different
  attachment nor reach another tenant. A client upload may not use the `email:` key prefix
  (`documents.RESERVED_KEY_PREFIX`), so it can't take an attachment's slot either.
- **Limits:** an email holds one write slot and counts as one write against its caller's and
  tenant's rate limits before its body is read, then, once it is parsed, as one more write for
  each accepted attachment after the first, before any document is created: ten attachments
  cost ten writes, as ten uploads would (`intake_api.ratelimit`).
- **Residual:** inline images of an HTML body
  (inside multipart/related without an attachment disposition) are skipped, so a photo some
  clients send that way is reported, not processed (ADR 0022, revisit).
"""

import hashlib
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from email import policy
from email.errors import MessageError
from email.message import EmailMessage, Message
from email.parser import BytesParser
from typing import Any, Final, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.concurrency import run_in_threadpool

from intake_api import logs
from intake_api.blobstore import BlobStore, sha256_hex
from intake_api.documents import (
    RESERVED_KEY_PREFIX,
    DocumentOut,
    IntakeError,
    WriteTenant,
    held_keys,
    intake_http_error,
    store_document,
)
from intake_api.ratelimit import enforce_write_limit
from intake_api.settings import MAX_EMAIL_ATTACHMENTS, Settings
from intake_api.uploads import clean_filename, sniff_content_type

log = logging.getLogger(__name__)
router = APIRouter(prefix="/emails", tags=["emails"])

CONTENT_TYPE: Final = "message/rfc822"
SOURCE: Final = "email"

# Structural limits: first values, chosen for receipt emails (a few attachments, little
# nesting), not measured. A message over any of them is refused whole (422).
MAX_HEADER_BYTES: Final = 64 * 1024  # one part's header block, the top level's included
MAX_PARTS: Final = 64  # every MIME node, containers included
MAX_DEPTH: Final = 8  # containers between the message and its deepest part
MAX_ATTACHMENTS: Final = MAX_EMAIL_ATTACHMENTS  # the write limits are checked against it
_MAX_BOUNDARY_LINES: Final = 2 * MAX_PARTS  # an opening line per part, a closing per multipart
# Lines (follow-up 101): the stdlib parser keeps every line as its own string, so its memory and
# time grow with the line count, not the byte count, and a message of empty lines needs many
# times its own size while it is parsed. Base64 attachments have 77 or 78 bytes per line; a
# message may average no fewer than `MIN_BYTES_PER_LINE`, beyond `LINE_ALLOWANCE` lines that
# any message may have. First values, not measured on real mail.
MIN_BYTES_PER_LINE: Final = 32
LINE_ALLOWANCE: Final = 10_000
_MAX_MESSAGE_ID_CHARS: Final = 998  # RFC 5322 line limit

# A line ending as the stdlib parser splits lines (its NLCRE is `\r\n|\r|\n`): a bare CR ends a
# line too, so a precheck that only looked for LF would miss boundaries and Content-Type lines
# the parser still finds. A CR before an LF is part of that CRLF, never a line of its own.
_EOL: Final = rb"(?:\r\n|\r(?!\n)|\n)"
# Matched anywhere; `_precheck` keeps the matches at the start of a line. (`(?m)^` only knows LF.)
_CONTAINER_LINE = re.compile(
    rb"(?i)content-type:[ \t]*(?:" + _EOL + rb"[ \t]+)*(?:multipart|message)/"
)
_HEADER_END = re.compile(_EOL + _EOL)

_ENCRYPTED: Final = frozenset(
    {
        "multipart/encrypted",
        "application/pgp-encrypted",
        "application/pkcs7-mime",
        "application/x-pkcs7-mime",
    }
)
_SIGNATURES: Final = frozenset(
    {"application/pgp-signature", "application/pkcs7-signature", "application/x-pkcs7-signature"}
)

SkipReason = Literal[
    "encrypted", "signature", "inline_body_image", "too_large", "empty", "unsupported_type"
]


class SkippedPart(BaseModel):
    part: int  # position among the message's leaf parts, depth first, from 1
    filename: str | None
    declared_type: str  # as the message declares it; never trusted
    reason: SkipReason


class EmailDocument(BaseModel):
    part: int
    created: bool  # false: an earlier submission (or an identical attachment) made it
    document: DocumentOut


class EmailIntakeOut(BaseModel):
    keyed_by: Literal["message_id", "raw_message"]
    message_key: str  # SHA-256 hex of the Message-ID, or of the whole message without one
    documents: list[EmailDocument]
    skipped: list[SkippedPart]


class EmailRefused(Exception):
    """The message is refused whole (`status_code`, `detail` as the route answers it)."""

    def __init__(self, status_code: int, detail: Any) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


_Refused = EmailRefused  # the name the parse-bound tests import


class KeyClash(Exception):
    """An attachment's key is held by a document with other bytes: never attached to it."""


@dataclass
class _Attachment:
    part: int
    filename: str | None
    content_type: str
    data: bytes


@dataclass
class EmailPlan:
    keyed_by: Literal["message_id", "raw_message"]
    message_key: str
    attachments: list[_Attachment] = field(default_factory=list)
    skipped: list[SkippedPart] = field(default_factory=list)


def _clean_text(value: str, limit: int = 100) -> str:
    return "".join(ch for ch in value if unicodedata.category(ch)[0] != "C")[:limit]


def line_count(raw: bytes) -> int:
    """Lines as the parser splits them: on LF, CR and CRLF."""
    return raw.count(b"\n") + raw.count(b"\r") - raw.count(b"\r\n")


def max_lines(size: int) -> int:
    return LINE_ALLOWANCE + size // MIN_BYTES_PER_LINE


def boundary_lines(raw: bytes) -> int:
    """Lines starting `--`, the parser's line endings counted: an upper bound on its boundaries.
    A CRLF holds `\n--` and no `\r--`, so it is counted once."""
    return raw.count(b"\n--") + raw.count(b"\r--") + raw.startswith(b"--")


def container_lines(raw: bytes) -> int:
    """`Content-Type: multipart/...` or `message/...` lines, counted only up to past the limit."""
    count = 0
    for match in _CONTAINER_LINE.finditer(raw):
        start = match.start()
        if start == 0 or raw[start - 1] in b"\r\n":
            count += 1
            if count > MAX_PARTS:
                break
    return count


def _precheck(raw: bytes) -> None:
    """Refuse shapes that would make the parser build a huge tree, before it runs."""
    end = _HEADER_END.search(raw, 0, MAX_HEADER_BYTES + 4)
    if end is None and len(raw) > MAX_HEADER_BYTES:
        raise _Refused(422, f"header block larger than {MAX_HEADER_BYTES} bytes")
    if line_count(raw) > max_lines(len(raw)):
        raise _Refused(422, f"lines shorter than {MIN_BYTES_PER_LINE} bytes on average")
    if boundary_lines(raw) > _MAX_BOUNDARY_LINES or container_lines(raw) > MAX_PARTS:
        raise _Refused(422, f"more than {MAX_PARTS} MIME parts")


def _check_headers(part: Message) -> None:
    size = sum(len(name) + len(value) + 4 for name, value in part.raw_items())
    if size > MAX_HEADER_BYTES:
        raise _Refused(422, f"a part's header block is larger than {MAX_HEADER_BYTES} bytes")


def message_id_digest(message: Message) -> str | None:
    """SHA-256 hex of the message's one usable Message-ID, or None (none, several, or too long).
    The raw value, so the structured header parser never runs on it; folding is normalised.
    The IMAP poller calls it on a header-only fetch, so both see the same key."""
    ids = [value for name, value in message.raw_items() if name.lower() == "message-id"]
    if len(ids) == 1:
        value = " ".join(ids[0].split())
        if 0 < len(value) <= _MAX_MESSAGE_ID_CHARS:
            return hashlib.sha256(value.encode("utf-8", "surrogateescape")).hexdigest()
    return None


def _message_key(message: Message, raw: bytes) -> tuple[Literal["message_id", "raw_message"], str]:
    digest = message_id_digest(message)
    if digest is not None:
        return "message_id", digest
    return "raw_message", sha256_hex(raw)


def _leaves(message: EmailMessage) -> list[tuple[int, EmailMessage, bool]]:
    """(part number, part, inside multipart/related) for each leaf, depth first, after the
    structural limits; encrypted containers are leaves (never opened)."""
    leaves: list[tuple[int, EmailMessage, bool]] = []
    nodes = 0

    def visit(part: EmailMessage, depth: int, in_related: bool) -> None:
        nonlocal nodes
        nodes += 1
        if nodes > MAX_PARTS:
            raise _Refused(422, f"more than {MAX_PARTS} MIME parts")
        if depth > MAX_DEPTH:
            raise _Refused(422, f"parts nested more than {MAX_DEPTH} levels deep")
        _check_headers(part)
        ctype = part.get_content_type()
        if part.is_multipart() and ctype not in _ENCRYPTED:
            children = part.get_payload()
            if not isinstance(children, list):
                raise _Refused(422, "the message could not be parsed")
            for child in children:
                if not isinstance(child, EmailMessage):  # policy.default builds EmailMessage
                    raise _Refused(422, "the message could not be parsed")
                visit(child, depth + 1, in_related or ctype == "multipart/related")
            return
        leaves.append((len(leaves) + 1, part, in_related))

    visit(message, 0, False)
    return leaves


def _decoded_size_bound(part: EmailMessage) -> int:
    payload = part.get_payload()
    if not isinstance(payload, str):
        return 0
    encoding = str(part.get("content-transfer-encoding", "")).strip().lower()
    return len(payload) * 3 // 4 if encoding == "base64" else len(payload)


def _decode(
    part: EmailMessage, max_bytes: int
) -> tuple[tuple[str, bytes], None] | tuple[None, SkipReason]:
    """(sniffed type, bytes) of an attachment, or why it is skipped. The encoded size is checked
    before anything is decoded; the type comes from the decoded bytes only."""
    if _decoded_size_bound(part) > max_bytes:
        return None, "too_large"
    decoded = part.get_payload(decode=True)
    data = decoded if isinstance(decoded, bytes) else b""
    if len(data) > max_bytes:
        return None, "too_large"
    if not data:
        return None, "empty"
    content_type = sniff_content_type(data)
    if content_type is None:
        return None, "unsupported_type"
    return (content_type, data), None


def plan_message(raw: bytes, max_attachment_bytes: int) -> EmailPlan:
    """Parse one message under the limits and decide what each leaf part becomes. Pure CPU work
    on untrusted bytes; touches neither the database nor the object store."""
    _precheck(raw)
    try:
        message = BytesParser(policy=policy.default).parsebytes(raw)
        if not isinstance(message, EmailMessage):
            raise _Refused(422, "the message could not be parsed")
        _check_headers(message)
        plan = EmailPlan(*_message_key(message, raw))
        candidates: list[tuple[int, EmailMessage, str | None, str]] = []
        for number, part, in_related in _leaves(message):
            ctype = part.get_content_type()
            disposition = part.get_content_disposition()
            raw_name = part.get_filename()
            filename = None if raw_name is None else clean_filename(raw_name)
            declared = _clean_text(ctype)
            reason: SkipReason | None = None
            if ctype in _ENCRYPTED:
                reason = "encrypted"
            elif ctype in _SIGNATURES:
                reason = "signature"
            elif (
                disposition != "attachment"
                and raw_name is None
                and part.get_content_maintype() == "text"
            ):
                continue  # the body: never stored, rendered or sent to a model
            elif in_related and disposition != "attachment":
                reason = "inline_body_image"  # a logo or picture the HTML body shows
            if reason is None:
                candidates.append((number, part, filename, declared))
            else:
                plan.skipped.append(
                    SkippedPart(
                        part=number, filename=filename, declared_type=declared, reason=reason
                    )
                )
        if len(candidates) > MAX_ATTACHMENTS:
            raise _Refused(422, f"more than {MAX_ATTACHMENTS} attachments")
        for number, part, filename, declared in candidates:
            attachment, reason = _decode(part, max_attachment_bytes)
            if attachment is None:
                plan.skipped.append(
                    SkippedPart(
                        part=number, filename=filename, declared_type=declared, reason=reason
                    )
                )
            else:
                plan.attachments.append(_Attachment(number, filename, *attachment))
    except RecursionError as exc:
        raise _Refused(422, f"parts nested more than {MAX_DEPTH} levels deep") from exc
    except (MessageError, ValueError, TypeError, LookupError, AttributeError) as exc:
        # The stdlib parser records most damage as defects; anything it raises on hostile input
        # is a refusal of this message, not a server error. Only the class is logged.
        log.info("email refused: unparseable (%s)", type(exc).__name__)
        raise _Refused(422, "the message could not be parsed") from exc
    plan.skipped.sort(key=lambda s: s.part)
    if not plan.attachments:
        if not plan.skipped:
            raise _Refused(422, "the email has no attachments")
        raise _Refused(
            422,
            {
                "message": "no attachment is an accepted receipt file (PDF, PNG, JPEG, TIFF, WebP)",
                "skipped": [s.model_dump() for s in plan.skipped],
            },
        )
    return plan


def idempotency_key(plan: EmailPlan, attachment: _Attachment) -> str:
    kind = "m" if plan.keyed_by == "message_id" else "r"
    return f"{RESERVED_KEY_PREFIX}{kind}-{plan.message_key}:{sha256_hex(attachment.data)}"


async def _read_body(request: Request, max_bytes: int) -> bytes:
    declared = request.headers.get("content-length")
    if declared is None:
        raise HTTPException(status.HTTP_411_LENGTH_REQUIRED, "Content-Length header required")
    try:
        declared_bytes = int(declared)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid Content-Length") from exc
    if declared_bytes > max_bytes:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, f"email cap is {max_bytes} bytes")
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != CONTENT_TYPE:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, f"send {CONTENT_TYPE}")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > max_bytes:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE, f"email cap is {max_bytes} bytes"
            )
        chunks.append(chunk)
    if size == 0:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "the email is empty")
    return b"".join(chunks)


async def store_attachments(
    sessions: async_sessionmaker[AsyncSession], store: BlobStore, tenant_id: UUID, plan: EmailPlan
) -> list[EmailDocument]:
    """Store each planned attachment as a document (`documents.store_document`), each in its
    own transaction, keyed by `idempotency_key`. Shared by `POST /emails` and the IMAP poller.
    Raises IntakeError (the documents stored before it stay; a retry replays them) and KeyClash
    (the key is held by other bytes: a bug, as the key holds the hash)."""
    results: list[EmailDocument] = []
    for attachment in plan.attachments:
        # One document per attachment: each one's lines carry its id, and the next
        # attachment's don't (follow-up 116).
        with logs.bound():
            document, created = await store_document(
                sessions,
                store,
                tenant_id,
                attachment.data,
                attachment.content_type,
                filename=attachment.filename or f"email-part-{attachment.part}",
                source=SOURCE,
                idempotency_key=idempotency_key(plan, attachment),
            )
            logs.bind(document_id=document.id)
            if document.sha256 != sha256_hex(attachment.data):
                raise KeyClash
            results.append(EmailDocument(part=attachment.part, created=created, document=document))
            if created:
                log.info("document received")
    return results


_EMAIL_BODY: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "content": {CONTENT_TYPE: {"schema": {"type": "string", "format": "binary"}}},
    }
}


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=_EMAIL_BODY,
    responses={
        200: {"description": "Every attachment was already a document (a resubmission)"},
        411: {"description": "Content-Length header required"},
        413: {"description": "Email larger than the email cap"},
        415: {"description": f"Not {CONTENT_TYPE}"},
        422: {
            "description": "No attachments, none of an accepted type, unparseable, or over a"
            " structural limit (parts, depth, attachments, header size); nothing was created"
        },
        429: {
            "description": "Over the caller's or the tenant's write limit (each attachment"
            " that creates a document is one write); see Retry-After"
        },
        503: {
            "description": "Object store or database unavailable, or every write slot busy"
            " (Retry-After); resubmit to finish"
        },
    },
)
async def submit_email(
    request: Request, response: Response, tenant_id: WriteTenant
) -> EmailIntakeOut:
    """Turn each accepted attachment of one .eml into a document at position `received`."""
    settings: Settings = request.app.state.settings
    raw = await _read_body(request, settings.email_max_bytes)
    try:
        plan = await run_in_threadpool(plan_message, raw, settings.upload_max_bytes)
    except _Refused as exc:
        raise HTTPException(exc.status_code, exc.detail) from exc
    del raw
    # `WriteTenant` counted one write before the body was read; each further attachment that
    # will create a new document is one more, so an email can't create more documents per window
    # than uploads could. One that replays an existing document (a resubmission) costs nothing
    # more. The charge is one transaction, all or nothing, and a 429 comes before any document
    # is created, so a client that retries after Retry-After is not charged twice.
    keys = {idempotency_key(plan, a) for a in plan.attachments}
    try:
        held = await held_keys(request.app.state.sessions, tenant_id, sorted(keys), source=SOURCE)
    except IntakeError as exc:
        raise intake_http_error(exc) from exc
    await enforce_write_limit(request, tenant_id, writes=len(keys - held) - 1)

    try:
        results = await store_attachments(
            request.app.state.sessions, request.app.state.blobstore, tenant_id, plan
        )
    except IntakeError as exc:
        raise intake_http_error(exc) from exc
    except KeyClash as exc:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "idempotency key clash") from exc
    created_count = sum(r.created for r in results)
    if created_count == 0:
        response.status_code = status.HTTP_200_OK
    log.info(
        "email received: %d created, %d replayed, %d skipped",
        created_count,
        len(results) - created_count,
        len(plan.skipped),
    )
    return EmailIntakeOut(
        keyed_by=plan.keyed_by,
        message_key=plan.message_key,
        documents=results,
        skipped=plan.skipped,
    )
