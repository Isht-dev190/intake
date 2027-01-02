"""IMAP mailbox intake (S6.3, D22; ADR 0022 amendment): a poller reads each configured mailbox
and hands every new message to the code path `POST /emails` uses (`email_intake.plan_message`
and `store_attachments`): the same attachment allow-list, the same idempotency keys
(`email:m-<sha256 of the Message-ID>:<sha256 of the attachment>`), and the same all-or-nothing
write charge, against the mailbox's own write limit and the tenant's (follow-up 200).

Pieces:
- **Config** (`ImapSettings`, `MailboxConfig`): one mailbox per tenant, listed in
  `mailboxes.json` in the poller's own credentials folder (`INTAKE_IMAP_CONFIG_DIR`, locally
  `infra/local/credentials/imap/`), each naming a password file in that folder. Server, account
  and password are never in the database, the logs or the API service's folder: only the
  poller reads them (CLAUDE.md §8). Runbook: docs/runbooks/imap.md.
- **Transport**: IMAPS only (implicit TLS, `ssl.create_default_context`: certificate and host
  name verified, TLS 1.2 or later). No STARTTLS: an upgrade on port 143 can be stripped or
  have plain-text responses injected before it, and implicit TLS has nothing to strip. Plain
  IMAP exists only as `tls: "plain_loopback_test"`, refused unless the host is a loopback IP
  literal (for local test servers). The client is the stdlib `imaplib`, capped: every command
  has a byte budget for its whole response (imaplib would otherwise read a literal of any
  announced size, `{4000000000}`, into memory), lines are capped, and a watchdog shuts the
  socket at the pass deadline so a server that drips bytes can't hold a pass open.
- **Cursor** (`schema.imap_mailboxes`, migration 0023): UIDVALIDITY and the last UID decided on. A
  changed UIDVALIDITY (or config pointing the name at another server, account or folder)
  resets the cursor to 0; messages already decided on are then recognised by their message
  key, size and header hash (`imap_messages`; the hash is of the Date and From headers,
  `header_hash`, follow-up 212) from a header-only fetch, and skipped without fetching them
  again, and their documents' keys would replay anyway.
- **A pass** (one mailbox): claim a lease, log in, SELECT, search new UIDs in bounded windows,
  then per message: fetch RFC822.SIZE and the Message-ID, Date and From headers (`BODY.PEEK`,
  so nothing is marked read by fetching), skip a known one, refuse one over `max_message_bytes`
  without fetching it, fetch the body, plan it, charge the writes (the mailbox's counter, then
  the tenant's: `rate_limit_writes`), store the attachments, flag it
  `\\Seen` or move it (configurable; default flag), and only then record the message and
  advance the cursor in one fenced transaction (follow-up 196): a pass cut off between the two
  leaves the message ahead of the cursor, so the next pass reads it again, its attachments
  replay (their idempotency keys) and it is flagged, moved and recorded then. The cost: a
  message moved before the cut is out of the folder, so it is never recorded (its documents
  exist), and one flagged before it is recorded as `replayed`, not `taken`. At most
  `max_messages_per_pass` messages per pass; a pass that stops early is `partial` and the next
  tick goes on.
- **Refused** messages (too large, unparseable, over a structural limit, no accepted
  attachment) are recorded once with a reason and the cursor passes them: never retried, and
  left unflagged in the mailbox so a person reading it still sees them.
- **Failures**: a transient failure (network, timeout, TLS handshake, a server abort, the store
  or database unavailable) backs off with full jitter (`queue.RetryPolicy`); after
  `max_failures` in a row, or at once for one that can't succeed (login refused, certificate
  refused, folder missing, store refused), the mailbox is `failed`, reported to Sentry once,
  and waits for `python -m intake_api.imap retry <name>`. A failed login is not retried, so a
  wrong password can't lock the account out. One mailbox's failure never stops another's pass.

Threat model (mail is untrusted data, CLAUDE.md §8): the message goes only to `plan_message`,
which bounds and parses it as for `POST /emails` (bodies never stored, rendered or sent to a
model; attachments typed from their bytes). Nothing from a message or a server answer is
logged: only counts, UIDs and error classes. Values sent to the server are the config's
(validated: printable ASCII, no CR, LF or NUL, quoted) and integers, so neither a message nor a
server answer can inject a command. Server answers are parsed strictly: UIDs and sizes are
bounded integers, a FETCH answer counts only if it names the UID asked for.
"""

import argparse
import asyncio
import hashlib
import imaplib
import ipaddress
import json
import logging
import random
import re
import socket
import ssl
import sys
import threading
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email import policy
from email.errors import MessageError
from email.parser import BytesParser
from email.utils import getaddresses
from pathlib import Path
from typing import Any, Final, Literal, Protocol, Self, cast
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api import logs, observability
from intake_api.authresults import dmarc_pass_domain
from intake_api.blobstore import BlobStore, sha256_hex
from intake_api.documents import IntakeError, SweptObjectError, Tenant, _db_error, held_keys
from intake_api.email_intake import (
    MAX_ATTACHMENTS,
    SOURCE,
    EmailPlan,
    EmailRefused,
    KeyClash,
    idempotency_key,
    message_id_digest,
    plan_message,
    store_attachments,
)
from intake_api.queue import RetryPolicy
from intake_api.ratelimit import check_write, mailbox_scope
from intake_api.schema import imap_mailboxes, imap_messages
from intake_api.settings import Settings, local_credentials_dir
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID, tenant_session

log = logging.getLogger(__name__)

MAILBOX_NAME: Final = r"^[a-z0-9][a-z0-9-]{0,62}$"  # migration 0023
MAILBOXES_FILE: Final = "mailboxes.json"
UINT32: Final = 4_294_967_295  # RFC 3501: UIDs and UIDVALIDITY are 32-bit unsigned
# Response budgets per command (first values, not measured). A greeting, LOGIN, SELECT, STORE
# or MOVE answer is a few lines; a SEARCH window of `search_window` UIDs is at most 11 bytes a
# UID; a header-only fetch carries the Message-ID, Date and From lines (998 bytes each by RFC
# 5322, folded longer by hostile senders); a message fetch is the message plus its response line.
SMALL_BUDGET: Final = 64 * 1024
META_BUDGET: Final = 64 * 1024
FETCH_OVERHEAD: Final = 64 * 1024
MAX_LINE: Final = 1024 * 1024  # one response line (imaplib's own `_MAXLINE` is 1,000,000)
_CHUNK: Final = 64 * 1024
_PASSWORD_MAX_BYTES: Final = 1024

RefusedReason = Literal[
    "too_large",  # RFC822.SIZE, or the bytes the server sent, over `max_message_bytes`
    "header_too_large",  # the header-only fetch answer over its budget
    "unparseable",
    "over_limit",  # a structural limit of `email_intake` (parts, depth, attachments, headers)
    "no_attachments",
    "no_accepted_attachment",
    "key_clash",
    "sender_not_allowed",  # `allowed_sender_domains` is set and the sender is not in it
]
After = Literal["flag", "move", "none"]
# Where a new mailbox (or one config points at another server, account or folder) starts:
# `new` at the folder's UIDNEXT, so mail already there is never read; `all` from UID 1.
Start = Literal["new", "all"]
# A lowercase ASCII domain name (IDNs in their xn-- form), at least two labels.
_LABEL: Final = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
SENDER_DOMAIN: Final = re.compile(rf"(?=.{{1,253}}$){_LABEL}(?:\.{_LABEL})+")


# -- configuration ----------------------------------------------------------------------------


class ImapConfigError(Exception):
    """The mailboxes file is missing or invalid. The message names the file and the field, never
    a value from it."""


def is_loopback_literal(host: str) -> bool:
    """A loopback IP address written as one: a name (even `localhost`) could resolve elsewhere."""
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _config_text(value: str, what: str, *, space: bool) -> str:
    """Printable ASCII only: no CR, LF or NUL can reach an IMAP command line."""
    low = 0x20 if space else 0x21
    if not value or any(not low <= ord(ch) <= 0x7E for ch in value):
        raise ValueError(f"{what} must be printable ASCII" + ("" if space else " without spaces"))
    return value


class MailboxConfig(BaseModel):
    """One mailbox the poller reads. Every value is the maintainer's config, validated here
    because the username and folder go into IMAP command lines."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=MAILBOX_NAME)
    tenant_id: UUID
    host: str = Field(min_length=1, max_length=253, pattern=r"^[A-Za-z0-9.:\[\]-]+$")
    port: int = Field(default=993, ge=1, le=65535)
    username: str = Field(min_length=1, max_length=320)
    # A file in the config folder (or an absolute path) holding the password and nothing else.
    password_file: str = Field(min_length=1, max_length=255)
    folder: str = Field(default="INBOX", min_length=1, max_length=200)
    # What happens to a message once it is recorded: `flag` sets \Seen, `move` moves it to
    # `move_to` (MOVE if the server has it, else COPY and \Deleted, never expunged), `none`
    # leaves it (the folder is then selected read-only).
    after: After = "flag"
    move_to: str | None = Field(default=None, min_length=1, max_length=200)
    tls: Literal["implicit", "plain_loopback_test"] = "implicit"
    # A CA bundle for a test server's own certificate; the host name is still verified.
    ca_file: str | None = Field(default=None, min_length=1, max_length=255)
    # Optional sender allow-list: when set, a message is taken only if its From header and its
    # Return-Path (the envelope sender the receiving server records) each name exactly one
    # address, and both domains are listed (exact match, no subdomains). Anything else is
    # refused as `sender_not_allowed` before any write is charged. Neither header is
    # authenticated here (no SPF, DKIM or DMARC check), so on its own this cuts drive-by mail,
    # not a sender who forges a listed domain.
    allowed_sender_domains: tuple[str, ...] | None = Field(
        default=None, min_length=1, max_length=100
    )
    # Optional, with the allow-list only (follow-up 209): the receiving provider's
    # authserv-id (as in its `Authentication-Results: mx.example.net; ...`). When set, a
    # message is also taken only if the topmost `Authentication-Results` header names this id
    # and says `dmarc=pass` for the From domain (`authresults.dmarc_pass_domain`): a forged
    # From of a listed domain then fails DMARC. Set it only for a provider that adds that
    # header to every message and drops copies claiming its id (RFC 8601 §5); unchecked
    # against a real provider (follow-up 193).
    trusted_authserv_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=253,
        pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$",
    )
    start: Start = "new"

    @field_validator("allowed_sender_domains")
    @classmethod
    def _domains(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if value is None:
            return None
        if any(SENDER_DOMAIN.fullmatch(d) is None for d in value):
            raise ValueError("sender domains must be lowercase ASCII domain names (xn-- for IDNs)")
        return value

    @field_validator("username")
    @classmethod
    def _username(cls, value: str) -> str:
        return _config_text(value, "username", space=False)

    @field_validator("folder", "move_to")
    @classmethod
    def _folder(cls, value: str | None) -> str | None:
        if value is None:
            return None
        # Modified UTF-7 (RFC 3501 §5.1.3) for non-ASCII names is not built; quotes and
        # backslashes are refused rather than escaped.
        if '"' in value or "\\" in value:
            raise ValueError("folder names may not contain quotes or backslashes")
        return _config_text(value, "folder", space=True)

    @field_validator("password_file", "ca_file")
    @classmethod
    def _path(cls, value: str | None) -> str | None:
        if value is not None and any(ord(ch) < 0x20 for ch in value):
            raise ValueError("paths may not contain control characters")
        return value

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.tenant_id == PUBLIC_SAMPLES_TENANT_ID:
            raise ValueError("a mailbox can't feed the public-samples tenant")
        if self.after == "move" and (self.move_to is None or self.move_to == self.folder):
            raise ValueError("after = move needs a move_to folder other than the folder read")
        if self.tls != "implicit" and not is_loopback_literal(self.host):
            raise ValueError("plain IMAP is allowed only to a loopback IP address (tests)")
        if self.trusted_authserv_id is not None and self.allowed_sender_domains is None:
            raise ValueError("trusted_authserv_id needs allowed_sender_domains")
        return self

    def source_hash(self) -> bytes:
        """What the cursor belongs to; config naming another server, account or folder under
        the same name resets it (the hash is stored, never the values)."""
        parts = [self.host.lower(), str(self.port), self.username, self.folder]
        return hashlib.sha256(json.dumps(parts).encode("utf-8")).digest()


class MailboxesFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mailboxes: list[MailboxConfig] = Field(max_length=1000)

    @model_validator(mode="after")
    def _one_per_tenant(self) -> Self:
        names = [m.name for m in self.mailboxes]
        tenants = [m.tenant_id for m in self.mailboxes]
        if len(set(names)) != len(names):
            raise ValueError("mailbox names must be unique")
        if len(set(tenants)) != len(tenants):
            raise ValueError("one mailbox per tenant")
        return self


class ImapSettings(BaseSettings):
    """IMAP poller settings (INTAKE_IMAP_*). Every number is a first value, not measured."""

    model_config = SettingsConfigDict(env_prefix="INTAKE_IMAP_", extra="ignore")

    # The poller's own folder: `mailboxes.json`, the password files, any CA file.
    config_dir: Path | None = None
    timeout_s: float = Field(default=20.0, gt=0, le=120)
    poll_interval_s: int = Field(default=300, ge=30, le=86_400)
    tick_s: float = Field(default=30.0, gt=0, le=600)
    # A claimed mailbox is due again after this long, so a crashed pass is retried; a pass's
    # own deadline (the watchdog's) stays a minute below it.
    lease_s: int = Field(default=900, ge=120, le=3600)
    max_messages_per_pass: int = Field(default=25, ge=1, le=1000)
    # The cap on one message; default `Settings.email_max_bytes`, as for `POST /emails`.
    max_message_bytes: int | None = Field(default=None, gt=0, le=150 * 1024 * 1024)
    search_window: int = Field(default=10_000, ge=100, le=100_000)
    max_search_windows: int = Field(default=50, ge=1, le=1000)
    max_failures: int = Field(default=8, ge=1, le=100)
    backoff_base_s: float = Field(default=30.0, gt=0, le=3600)
    backoff_cap_s: float = Field(default=3600.0, gt=0, le=86_400)
    # Writes one mailbox may charge per `Settings.rate_limit_window_s`, on its own counter
    # (`imap:<name>`) before the tenant's (follow-up 200), as an API key has its own; 0 is off.
    # The same first value as `rate_limit_caller_writes`, not measured.
    rate_limit_writes: int = Field(default=60, ge=0, le=100_000)

    @field_validator("rate_limit_writes")
    @classmethod
    def _fits_one_message(cls, value: int) -> int:
        # A message charges up to MAX_ATTACHMENTS writes at once, all or nothing; a limit below
        # that refuses such a message every window, and the cursor never passes it, so every
        # later message in the mailbox would starve.
        if 0 < value < MAX_ATTACHMENTS:
            raise ValueError(
                f"must be 0 (off) or at least {MAX_ATTACHMENTS}, the most writes one message"
                " charges at once"
            )
        return value

    @property
    def pass_deadline_s(self) -> float:
        return self.lease_s - 60.0

    def directory(self) -> Path:
        """`config_dir`, else `infra/local/credentials/imap` of the repo checkout this package
        runs from (follow-up 19: never a folder under an installed copy); with neither, an
        `ImapConfigError`."""
        if self.config_dir is not None:
            return self.config_dir
        found = local_credentials_dir("imap")
        if found is None:
            raise ImapConfigError("no IMAP config folder: set INTAKE_IMAP_CONFIG_DIR")
        return found

    def message_cap(self, settings: Settings) -> int:
        return self.max_message_bytes or settings.email_max_bytes


def load_mailboxes(settings: ImapSettings) -> list[MailboxConfig]:
    path = settings.directory() / MAILBOXES_FILE
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ImapConfigError(f"{path} can't be read ({type(exc).__name__})") from exc
    try:
        return MailboxesFile.model_validate_json(raw).mailboxes
    except ValidationError as exc:
        where = sorted({".".join(str(p) for p in e["loc"]) or "file" for e in exc.errors()})
        raise ImapConfigError(f"{path} is invalid at: {', '.join(where)}") from None


def _local_path(directory: Path, name: str) -> Path:
    path = Path(name)
    return path if path.is_absolute() else directory / path


def read_password(mailbox: MailboxConfig, directory: Path) -> str:
    """The password file's one line (a trailing newline dropped). Re-read every pass, so a
    rotated password needs no restart. Raises ImapError (not transient) when unusable."""
    try:
        with _local_path(directory, mailbox.password_file).open("rb") as f:
            data = f.read(_PASSWORD_MAX_BYTES + 1)
    except OSError:
        raise ImapError("PasswordUnreadable", transient=False) from None
    if data.endswith(b"\r\n"):
        data = data[:-2]
    elif data.endswith(b"\n"):
        data = data[:-1]
    if not data or len(data) > _PASSWORD_MAX_BYTES or any(not 0x20 <= b <= 0x7E for b in data):
        # imaplib's LOGIN quotes ASCII only; CR, LF or NUL would end the command line.
        raise ImapError("PasswordInvalid", transient=False)
    return data.decode("ascii")


def tls_context(mailbox: MailboxConfig, directory: Path) -> ssl.SSLContext:
    """Certificate and host name verified (imaplib's own default context verifies neither)."""
    cafile = None if mailbox.ca_file is None else str(_local_path(directory, mailbox.ca_file))
    try:
        context = ssl.create_default_context(cafile=cafile)
    except (OSError, ssl.SSLError):
        raise ImapError("CaFileUnreadable", transient=False) from None
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
        raise ImapError("TlsNotVerified", transient=False)  # never: the default context verifies
    return context


# -- the transport ----------------------------------------------------------------------------


class ImapError(Exception):
    """A pass can't go on. `error_class` is recorded and logged; never a server's text."""

    def __init__(self, error_class: str, *, transient: bool) -> None:
        super().__init__(error_class)
        self.error_class = error_class
        self.transient = transient


class ResponseTooLarge(ImapError):
    """A server answer over its command's budget; the connection is unusable afterwards."""

    def __init__(self) -> None:
        super().__init__("ResponseTooLarge", transient=False)


@dataclass(frozen=True)
class FolderState:
    uidvalidity: int
    uidnext: int | None  # RFC 3501 requires it in SELECT's answer; None if a server omits it
    exists: int | None = None  # SELECT's EXISTS count; None if the server omitted it


@dataclass(frozen=True)
class MessageMeta:
    size: int  # RFC822.SIZE, the server's word
    header: bytes  # the Message-ID, Date and From header lines, as the server stores them


class MailboxSession(Protocol):
    """One logged-in connection (blocking calls; the poller runs them in a thread). Every method
    raises ImapError."""

    def select(self, folder: str, readonly: bool) -> FolderState: ...
    def search(self, low: int, high: int | None) -> list[int]: ...
    def status_uidnext(self, folder: str) -> int | None: ...
    def highest_uid(self) -> int | None: ...
    def fetch_meta(self, uid: int) -> MessageMeta | None: ...
    def fetch_message(self, uid: int, max_bytes: int) -> bytes | None: ...
    def mark_seen(self, uid: int) -> None: ...
    def move(self, uid: int, folder: str) -> None: ...
    def close(self) -> None: ...


# (mailbox, password, settings, monotonic deadline) -> a logged-in session
Connector = Callable[[MailboxConfig, str, ImapSettings, float], MailboxSession]


class _Watchdog:
    """Shuts the connection's socket at the pass deadline: a blocked read then fails, so a
    server that drips bytes (each within the socket timeout) can't hold a pass open."""

    def __init__(self, deadline: float) -> None:
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self.expired = False
        self._timer = threading.Timer(max(0.0, deadline - time.monotonic()), self._expire)
        self._timer.daemon = True
        self._timer.start()

    def arm(self, sock: socket.socket) -> None:
        with self._lock:
            self._sock = sock
            if self.expired:
                self._shutdown()

    def _expire(self) -> None:
        with self._lock:
            self.expired = True
            self._shutdown()

    def _shutdown(self) -> None:
        if self._sock is not None:
            with suppress(OSError):
                self._sock.shutdown(socket.SHUT_RDWR)

    def cancel(self) -> None:
        self._timer.cancel()


class _Capped:
    """imaplib's read and readline with a byte budget per command. imaplib reads a literal of
    whatever size the server announces in one call; here an announcement over the budget is
    refused before a byte of it is read."""

    file: Any
    _budget: int = SMALL_BUDGET
    _used: int = 0

    def begin(self, budget: int) -> None:
        self._budget = budget
        self._used = 0
        # imaplib keeps untagged answers (EXISTS, RECENT, unsolicited FETCH) until a command
        # asks for them; a fresh dict per command keeps them inside that command's budget.
        self.untagged_responses: dict[str, list[Any]] = {}

    def read(self, size: int) -> bytes:
        if size < 0 or self._used + size > self._budget:
            raise ResponseTooLarge
        chunks: list[bytes] = []
        got = 0
        while got < size:
            chunk = self.file.read1(min(size - got, _CHUNK))
            if not chunk:
                break
            chunks.append(chunk)
            got += len(chunk)
        self._used += got
        return b"".join(chunks)

    def readline(self) -> bytes:
        limit = min(MAX_LINE, self._budget - self._used) + 1
        line: bytes = self.file.readline(limit)
        self._used += len(line)
        if (len(line) >= limit and not line.endswith(b"\n")) or self._used > self._budget:
            raise ResponseTooLarge
        return line


def _plain_socket(conn: imaplib.IMAP4, timeout: float | None) -> socket.socket:
    """imaplib's own TCP connect (`IMAP4._create_socket`, not in typeshed's stubs)."""
    sock = imaplib.IMAP4._create_socket(conn, timeout)  # type: ignore[attr-defined]
    return cast(socket.socket, sock)


class _CappedIMAP4(_Capped, imaplib.IMAP4):
    """Plain IMAP: only for `plain_loopback_test` (checked by `connect`)."""

    def __init__(self, host: str, port: int, *, timeout: float, watchdog: _Watchdog) -> None:
        self._watchdog = watchdog
        self.begin(SMALL_BUDGET)
        super().__init__(host, port, timeout)

    def _create_socket(self, timeout: float | None = None) -> socket.socket:
        sock = _plain_socket(self, timeout)
        self._watchdog.arm(sock)
        return sock


class _CappedIMAP4SSL(_Capped, imaplib.IMAP4_SSL):
    def __init__(
        self,
        host: str,
        port: int,
        *,
        ssl_context: ssl.SSLContext,
        timeout: float,
        watchdog: _Watchdog,
    ) -> None:
        self._watchdog = watchdog
        self.begin(SMALL_BUDGET)
        super().__init__(host, port, ssl_context=ssl_context, timeout=timeout)

    def _create_socket(self, timeout: float | None = None) -> socket.socket:
        raw = _plain_socket(self, timeout)
        self._watchdog.arm(raw)
        context: ssl.SSLContext = self.ssl_context
        tls: ssl.SSLSocket = context.wrap_socket(
            raw, server_hostname=self.host, do_handshake_on_connect=False
        )
        self._watchdog.arm(tls)  # the handshake too is under the watchdog
        try:
            tls.do_handshake()
        except BaseException:
            tls.close()
            raise
        return tls


def _translate(exc: BaseException, watchdog: _Watchdog) -> BaseException:
    """An exception from imaplib, ssl or the socket as an ImapError; anything else unchanged."""
    if isinstance(exc, ImapError):
        return exc
    if watchdog.expired and isinstance(exc, OSError | imaplib.IMAP4.error | ValueError):
        return ImapError("PassTimeout", transient=True)
    if isinstance(exc, ssl.SSLCertVerificationError):
        return ImapError("TlsCertificateRefused", transient=False)
    if isinstance(exc, ssl.SSLError):
        return ImapError("TlsFailed", transient=True)
    if isinstance(exc, imaplib.IMAP4.readonly):
        return ImapError("FolderReadOnly", transient=False)
    if isinstance(exc, imaplib.IMAP4.abort):
        return ImapError("ProtocolAbort", transient=True)
    if isinstance(exc, imaplib.IMAP4.error):
        return ImapError("ProtocolError", transient=True)
    if isinstance(exc, TimeoutError):
        return ImapError("ImapTimeout", transient=True)
    if isinstance(exc, OSError):
        return ImapError("ConnectFailed", transient=True)
    return exc


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


_UID: Final = re.compile(rb"(?:^|[ (])UID (\d{1,10})(?=[ )]|$)")
_SIZE: Final = re.compile(rb"(?:^|[ (])RFC822\.SIZE (\d{1,12})(?=[ )]|$)")
_NUMBER: Final = re.compile(rb"\d{1,10}")
_UIDNEXT: Final = re.compile(rb"(?:^|[ (])UIDNEXT (\d{1,10})(?=[ )]|$)")


def _fetch_records(data: Sequence[Any]) -> list[tuple[bytes, bytes | None]]:
    """imaplib's FETCH data as (response text, literal): a literal arrives as a (text before,
    literal) tuple and the text after it as the next item."""
    records: list[tuple[bytes, bytes | None]] = []
    i = 0
    while i < len(data):
        item = data[i]
        if (
            isinstance(item, tuple)
            and len(item) == 2
            and isinstance(item[0], bytes)
            and isinstance(item[1], bytes)
        ):
            text, literal = item[0], item[1]
            if i + 1 < len(data) and isinstance(data[i + 1], bytes):
                text = text + b" " + data[i + 1]
                i += 1
            records.append((text, literal))
        elif isinstance(item, bytes):
            records.append((item, None))
        i += 1
    return records


def _uid_of(text: bytes) -> int | None:
    match = _UID.search(text)
    return None if match is None else int(match.group(1))


def _uint32(data: Sequence[Any] | None) -> int | None:
    """The last value of a response code (UIDVALIDITY, UIDNEXT) as a 32-bit UID number."""
    values = [d for d in (data or []) if isinstance(d, bytes)]
    if not values or not _NUMBER.fullmatch(values[-1].strip()):
        return None
    value = int(values[-1])
    return value if 1 <= value <= UINT32 else None


class ImaplibSession:
    """A `MailboxSession` over the stdlib client, each command under its byte budget."""

    def __init__(self, conn: _CappedIMAP4 | _CappedIMAP4SSL, watchdog: _Watchdog) -> None:
        self._conn = conn
        self._watchdog = watchdog
        self._broken = False

    def _call(self, budget: int, fn: Callable[..., Any], *args: Any) -> tuple[str, list[Any]]:
        if self._broken:
            raise ImapError("ConnectionBroken", transient=True)
        self._conn.begin(budget)
        try:
            typ, data = fn(*args)
        except Exception as exc:
            self._broken = True
            raise _translate(exc, self._watchdog) from None
        return str(typ), list(data or [])

    def login(self, username: str, password: str) -> None:
        if "LOGINDISABLED" in self._conn.capabilities:
            raise ImapError("LoginDisabled", transient=False)
        try:
            self._call(SMALL_BUDGET, self._conn.login, _quote(username), password)
        except ImapError as exc:
            if exc.error_class == "ProtocolError":  # imaplib raises its `error` on a NO
                raise ImapError("LoginRefused", transient=False) from None
            raise

    def select(self, folder: str, readonly: bool) -> FolderState:
        typ, data = self._call(SMALL_BUDGET, self._conn.select, _quote(folder), readonly)
        if typ != "OK":
            raise ImapError("FolderMissing", transient=False)
        uidvalidity = _uint32(self._conn.response("UIDVALIDITY")[1])
        if uidvalidity is None:
            raise ImapError("NoUidValidity", transient=False)
        counts = [d.strip() for d in data if isinstance(d, bytes)]
        exists = int(counts[-1]) if counts and _NUMBER.fullmatch(counts[-1]) else None
        return FolderState(uidvalidity, _uint32(self._conn.response("UIDNEXT")[1]), exists)

    def status_uidnext(self, folder: str) -> int | None:
        """`STATUS <folder> (UIDNEXT)`, for a server whose SELECT answer had none; None if this
        answer has none either (or the server says NO)."""
        typ, data = self._call(SMALL_BUDGET, self._conn.status, _quote(folder), "(UIDNEXT)")
        if typ != "OK":
            return None
        found = [m.group(1) for d in data if isinstance(d, bytes) for m in _UIDNEXT.finditer(d)]
        value = int(found[-1]) if found else 0
        return value if 1 <= value <= UINT32 else None

    def highest_uid(self) -> int | None:
        """`UID FETCH * (UID)`: the UID of the folder's last message; None if the answer names
        none (or the server says NO). Unsolicited FETCH answers name lower UIDs, so the
        highest named is the last message's."""
        typ, data = self._call(SMALL_BUDGET, self._conn.uid, "FETCH", "*", "(UID)")
        if typ != "OK":
            return None
        uids = [u for text, _ in _fetch_records(data) if (u := _uid_of(text)) is not None]
        top = max(uids, default=0)
        return top if 1 <= top <= UINT32 else None

    def search(self, low: int, high: int | None) -> list[int]:
        criteria = f"{low}:{'*' if high is None else high}"
        count = UINT32 if high is None else max(0, high - low + 1)
        budget = min(SMALL_BUDGET + 11 * count, 16 * MAX_LINE)
        typ, data = self._call(budget, self._conn.uid, "SEARCH", "UID", criteria)
        if typ != "OK":
            raise ImapError("SearchRefused", transient=True)
        uids: set[int] = set()
        for line in data:
            if line is None:
                continue
            if not isinstance(line, bytes):
                raise ImapError("ProtocolError", transient=True)
            for token in line.split():
                if not _NUMBER.fullmatch(token) or not 1 <= int(token) <= UINT32:
                    raise ImapError("ProtocolError", transient=True)
                uids.add(int(token))
        return sorted(uids)

    def fetch_meta(self, uid: int) -> MessageMeta | None:
        typ, data = self._call(
            META_BUDGET,
            self._conn.uid,
            "FETCH",
            str(uid),
            "(UID RFC822.SIZE BODY.PEEK[HEADER.FIELDS (MESSAGE-ID DATE FROM)])",
        )
        if typ != "OK":
            raise ImapError("FetchRefused", transient=True)
        for text, literal in _fetch_records(data):
            if _uid_of(text) != uid:
                continue  # another message's unsolicited FETCH (a flag change)
            size = _SIZE.search(text)
            if size is None:
                continue
            return MessageMeta(int(size.group(1)), literal or b"")
        return None  # expunged since the search

    def fetch_message(self, uid: int, max_bytes: int) -> bytes | None:
        typ, data = self._call(
            max_bytes + FETCH_OVERHEAD, self._conn.uid, "FETCH", str(uid), "(UID BODY.PEEK[])"
        )
        if typ != "OK":
            raise ImapError("FetchRefused", transient=True)
        for text, literal in _fetch_records(data):
            if literal is not None and _uid_of(text) == uid and b"BODY[]" in text:
                if len(literal) > max_bytes:
                    raise ResponseTooLarge
                return literal
        return None

    def mark_seen(self, uid: int) -> None:
        typ, _ = self._call(
            SMALL_BUDGET, self._conn.uid, "STORE", str(uid), "+FLAGS.SILENT", "(\\Seen)"
        )
        if typ != "OK":
            raise ImapError("FlagRefused", transient=False)

    def move(self, uid: int, folder: str) -> None:
        if "MOVE" in self._conn.capabilities:  # RFC 6851
            typ, _ = self._call(SMALL_BUDGET, self._conn.uid, "MOVE", str(uid), _quote(folder))
        else:
            typ, _ = self._call(SMALL_BUDGET, self._conn.uid, "COPY", str(uid), _quote(folder))
            if typ == "OK":
                typ, _ = self._call(
                    SMALL_BUDGET,
                    self._conn.uid,
                    "STORE",
                    str(uid),
                    "+FLAGS.SILENT",
                    "(\\Seen \\Deleted)",
                )
        if typ != "OK":
            raise ImapError("MoveRefused", transient=False)

    def close(self) -> None:
        """Log out and shut the socket; errors are ignored (the pass's outcome is decided)."""
        try:
            with suppress(Exception):
                if not self._broken:
                    self._conn.begin(SMALL_BUDGET)
                    self._conn.logout()  # shuts the connection down too
            with suppress(Exception):
                self._conn.shutdown()
        finally:
            self._watchdog.cancel()


def connect(
    mailbox: MailboxConfig, password: str, settings: ImapSettings, deadline: float
) -> MailboxSession:
    """Open, verify and log in. Implicit TLS unless the config is the loopback test mode, which
    is refused here too for anything but a loopback IP literal."""
    if mailbox.tls != "implicit" and not is_loopback_literal(mailbox.host):
        raise ImapError("PlainRefused", transient=False)
    watchdog = _Watchdog(deadline)
    conn: _CappedIMAP4 | _CappedIMAP4SSL
    try:
        if mailbox.tls == "implicit":
            context = tls_context(mailbox, settings.directory())
            conn = _CappedIMAP4SSL(
                mailbox.host,
                mailbox.port,
                ssl_context=context,
                timeout=settings.timeout_s,
                watchdog=watchdog,
            )
        else:
            conn = _CappedIMAP4(
                mailbox.host, mailbox.port, timeout=settings.timeout_s, watchdog=watchdog
            )
    except Exception as exc:
        watchdog.cancel()
        raise _translate(exc, watchdog) from None
    session = ImaplibSession(conn, watchdog)
    try:
        session.login(mailbox.username, password)
    except BaseException:
        session.close()
        raise
    return session


# -- message identity -------------------------------------------------------------------------


def header_key(header: bytes) -> str | None:
    """`m-<sha256 of the Message-ID>` from a header-only fetch, as `plan_message` keys the whole
    message; None without exactly one usable Message-ID."""
    if not header or len(header) > META_BUDGET:
        return None
    try:
        parsed = BytesParser(policy=policy.default).parsebytes(header, headersonly=True)
        digest = message_id_digest(parsed)
    except (MessageError, ValueError, TypeError, LookupError, AttributeError):
        return None
    return None if digest is None else f"m-{digest}"


# The headers `header_hash` covers, in this order. Not the Message-ID (the key has it) and
# nothing a relay rewrites on the way (Received, trace headers), so a copy hashes the same.
_HASHED_HEADERS: Final = (b"date", b"from")


def header_hash(header: bytes) -> bytes | None:
    """SHA-256 of the Date and From headers in a header-only fetch (follow-up 212): a message
    reusing a Message-ID at the same size but sent at another time or by another sender is not
    a copy. Unfolded and stripped, each header's values in the order sent; the headers
    themselves are never stored. None for an empty answer or one over its budget."""
    fields = _hashed_fields(header)
    if fields is None:
        return None
    digest = hashlib.sha256()
    for name in _HASHED_HEADERS:
        for value in fields[name]:
            digest.update(b"%s:%d:%s\n" % (name, len(value), value))
        digest.update(b"\x00")
    return digest.digest()


def identifies_without_key(header: bytes) -> bool:
    """Whether `header_hash` can stand in for a message's key (follow-up 195): exactly one
    non-empty Date and one non-empty From, so the hash is not that of a message with neither."""
    fields = _hashed_fields(header)
    return fields is not None and all(
        len(fields[name]) == 1 and fields[name][0] for name in _HASHED_HEADERS
    )


def _hashed_fields(header: bytes) -> dict[bytes, list[bytes]] | None:
    if not header or len(header) > META_BUDGET:
        return None
    fields: dict[bytes, list[bytes]] = {name: [] for name in _HASHED_HEADERS}
    current: list[bytes] | None = None
    for line in header.replace(b"\r\n", b"\n").split(b"\n"):
        if line[:1] in (b" ", b"\t"):  # a folded continuation of the line before
            if current is not None and current:
                current[-1] = current[-1] + b" " + line.strip()
            continue
        name, colon, value = line.partition(b":")
        current = fields.get(name.strip().lower()) if colon else None
        if current is not None:
            current.append(value.strip())
    return fields


def _one_domain(values: Sequence[Any] | None) -> str | None:
    """The domain of the one address a header names, lowercased; None for anything else (no
    header, two headers, two addresses, the null sender `<>`, no local part)."""
    if values is None or len(values) != 1:
        return None
    addresses = getaddresses([str(values[0])])
    if len(addresses) != 1:
        return None
    local, at, domain = addresses[0][1].rpartition("@")
    if not at or not local or not domain:
        return None
    return domain.lower().rstrip(".")


def sender_allowed(raw: bytes, domains: Sequence[str], authserv_id: str | None = None) -> bool:
    """From and Return-Path each name one address and both domains are in `domains`; with
    `authserv_id`, the topmost `Authentication-Results` header also names that id and says
    `dmarc=pass` for the From domain (follow-up 209). Any header the parser can't read counts
    as not allowed."""
    try:
        head = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
        found = [_one_domain(head.get_all(name)) for name in ("from", "return-path")]
        topmost = _raw_topmost(head, "authentication-results") if authserv_id else None
    except (MessageError, ValueError, TypeError, LookupError, AttributeError):
        return False
    if not all(domain is not None and domain in domains for domain in found):
        return False
    if authserv_id is None:
        return True
    # The provider prepends its header, so it is the first; one lower down may be the
    # sender's own, claiming the provider's id.
    return topmost is not None and dmarc_pass_domain(topmost, authserv_id) == found[0]


def _raw_topmost(head: Any, name: str) -> str | None:
    """The first `name` header's value as the message holds it, unfolded by hand (RFC 5322
    §2.2.3), never decoded: `policy.default` decodes RFC 2047 encoded words on access, which
    would let a sender write `=?utf-8?q?;_dmarc=3Dpass?=` into a property value and have it
    read as a verdict (review of wave 23A). A value with an encoded word in it is never
    a verdict (`authresults.dmarc_pass_domain`)."""
    for key, value in head.raw_items():
        if str(key).strip().lower() == name:
            text = value if isinstance(value, str) else str(value)
            return re.sub(r"\r?\n(?=[ \t])", "", text).strip()
    return None


def message_key(plan: EmailPlan) -> str:
    return f"{'m' if plan.keyed_by == 'message_id' else 'r'}-{plan.message_key}"


def refusal_reason(exc: EmailRefused) -> RefusedReason:
    """`email_intake`'s refusal (the 422 detail `POST /emails` answers) as a recorded reason."""
    if isinstance(exc.detail, dict):
        return "no_accepted_attachment"
    detail = str(exc.detail)
    if "no attachments" in detail:
        return "no_attachments"
    if "could not be parsed" in detail:
        return "unparseable"
    return "over_limit"


# -- the poller -------------------------------------------------------------------------------

PassOutcome = Literal[
    "ok",
    "partial",
    "not_due",
    "retrying",
    "failed",
    "rate_limited",
    "swept_wait",  # the orphan sweep's guard refused an attachment's row (follow-up 315)
    "lease_lost",
    "no_tenant",
]


@dataclass
class PassReport:
    outcome: PassOutcome = "ok"
    taken: int = 0  # messages that created at least one document
    replayed: int = 0  # messages whose attachments were all documents already
    duplicates: int = 0  # recorded before (same key, size and header hash): skipped unfetched
    gone: int = 0  # expunged between the search and the fetch
    created: int = 0  # documents
    refused: Counter[str] = field(default_factory=Counter)
    after_failed: int = 0  # recorded, but the flag or move failed
    cursor_reset: bool = False
    error_class: str | None = None


@dataclass(frozen=True)
class _Claim:
    lease: UUID
    uidvalidity: int | None
    last_uid: int
    source_hash: bytes | None
    failures: int


class _LeaseLost(Exception):
    pass


class _RateLimited(Exception):
    def __init__(self, retry_after_s: int, limit: str) -> None:
        super().__init__(retry_after_s)
        self.retry_after_s = retry_after_s
        self.limit = limit  # `mailbox` or `tenant`


class ImapDeadLetter(Exception):
    """Reported to Sentry when a mailbox goes `failed` (the class only)."""

    def __init__(self, error_class: str) -> None:
        super().__init__(error_class)
        self.error_class = error_class


@dataclass
class _Ctx:
    mailbox: MailboxConfig
    mailbox_id: UUID
    claim: _Claim
    uidvalidity: int
    session: MailboxSession
    report: PassReport
    deadline: float
    # The message being decided on: its Date and From hash (`header_hash`), recorded with it.
    header_hash: bytes | None = None


@dataclass
class MailboxPoller:
    """Polls configured mailboxes one at a time; shared by the loop and the tests."""

    sessions: async_sessionmaker[AsyncSession]
    store: BlobStore
    settings: Settings
    imap: ImapSettings
    connector: Connector = connect
    rng: random.Random = field(default_factory=random.Random)

    async def poll_all(self, mailboxes: Sequence[MailboxConfig]) -> dict[str, PassReport]:
        """One pass of every due mailbox; one mailbox's failure never stops the others'."""
        reports: dict[str, PassReport] = {}
        for mailbox in mailboxes:
            try:
                reports[mailbox.name] = await self.poll(mailbox)
            except DBAPIError as exc:  # the lease lapses and the pass is tried again
                log.warning(
                    "imap poll (%s): database error: %s", mailbox.name, type(exc.orig).__name__
                )
        return reports

    async def _ensure(self, mailbox: MailboxConfig) -> UUID | None:
        c = imap_mailboxes.c
        try:
            async with tenant_session(self.sessions, mailbox.tenant_id) as session:
                async with session.begin():
                    await session.execute(
                        insert(imap_mailboxes)
                        .values(tenant_id=mailbox.tenant_id, name=mailbox.name)
                        .on_conflict_do_nothing(index_elements=[c.tenant_id, c.name])
                    )
                row = (await session.execute(select(c.id).where(c.name == mailbox.name))).one()
        except IntegrityError:
            log.error("imap poll (%s): the configured tenant does not exist", mailbox.name)
            return None
        mailbox_id: UUID = row.id
        return mailbox_id

    async def _claim(self, tenant_id: UUID, mailbox_id: UUID) -> _Claim | None:
        lease = uuid4()
        c = imap_mailboxes.c
        async with tenant_session(self.sessions, tenant_id) as session, session.begin():
            row = (
                await session.execute(
                    update(imap_mailboxes)
                    .where(c.id == mailbox_id, c.status == "active", c.next_poll_at <= func.now())
                    .values(
                        poll_lease=lease,
                        next_poll_at=func.now() + timedelta(seconds=self.imap.lease_s),
                        last_polled_at=func.now(),
                        updated_at=func.now(),
                    )
                    .returning(c.uidvalidity, c.last_uid, c.source_hash, c.consecutive_failures)
                )
            ).one_or_none()
        if row is None:
            return None
        return _Claim(
            lease, row.uidvalidity, row.last_uid, row.source_hash, row.consecutive_failures
        )

    async def _fenced(self, tenant_id: UUID, mailbox_id: UUID, lease: UUID, **values: Any) -> bool:
        c = imap_mailboxes.c
        async with tenant_session(self.sessions, tenant_id) as session, session.begin():
            row = (
                await session.execute(
                    update(imap_mailboxes)
                    .where(c.id == mailbox_id, c.poll_lease == lease)
                    .values(updated_at=func.now(), **values)
                    .returning(c.id)
                )
            ).one_or_none()
        if row is None:
            log.warning("imap poll: lease lost (mailbox %s)", mailbox_id)
            return False
        return True

    async def poll(self, mailbox: MailboxConfig) -> PassReport:
        """One pass of one mailbox: claim, read, record the outcome."""
        with logs.bound(tenant_id=mailbox.tenant_id):
            mailbox_id = await self._ensure(mailbox)
            if mailbox_id is None:
                return PassReport(outcome="no_tenant")
            claim = await self._claim(mailbox.tenant_id, mailbox_id)
            if claim is None:
                return PassReport(outcome="not_due")
            report = PassReport()
            deadline = time.monotonic() + self.imap.pass_deadline_s
            session: MailboxSession | None = None
            try:
                password = read_password(mailbox, self.imap.directory())
                session = await asyncio.to_thread(
                    self.connector, mailbox, password, self.imap, deadline
                )
                del password
                complete = await self._pass(mailbox, mailbox_id, claim, session, report, deadline)
            except ImapError as exc:
                return await self._failed(
                    mailbox, mailbox_id, claim, report, exc.error_class, exc.transient
                )
            except SweptObjectError as exc:
                # The orphan sweep removed an attachment's stored copy moments before (migration
                # 0026's guard, follow-up 315): not the mailbox's fault, so no failure is counted;
                # the cursor stays and the message is read again once the guard's window is over
                # (the attachments stored before it replay by their keys).
                report.outcome = "swept_wait"
                await self._fenced(
                    mailbox.tenant_id,
                    mailbox_id,
                    claim.lease,
                    poll_lease=None,
                    next_poll_at=func.now() + timedelta(seconds=exc.retry_after_s),
                )
                log.info(
                    "imap poll (%s): an attachment's stored copy was just swept; next in %d s",
                    mailbox.name,
                    exc.retry_after_s,
                )
                return report
            except IntakeError as exc:
                what = "Database" if exc.what == "database" else "Store"
                name = what + ("Unavailable" if exc.transient else "Refused")
                return await self._failed(mailbox, mailbox_id, claim, report, name, exc.transient)
            except _LeaseLost:
                report.outcome = "lease_lost"
                return report
            except _RateLimited as exc:
                report.outcome = "rate_limited"
                await self._fenced(
                    mailbox.tenant_id,
                    mailbox_id,
                    claim.lease,
                    poll_lease=None,
                    next_poll_at=func.now() + timedelta(seconds=exc.retry_after_s),
                )
                log.info(
                    "imap poll (%s): %s write limit reached; next in %d s",
                    mailbox.name,
                    exc.limit,
                    exc.retry_after_s,
                )
                return report
            except DBAPIError:
                raise
            except Exception as exc:  # a bug, or an answer of a shape no check expected
                # The class only, never the message (it may quote a server answer). Dead-
                # lettered so one bad mailbox can't fail every tick.
                log.error("imap poll (%s): unexpected %s", mailbox.name, type(exc).__name__)
                return await self._failed(
                    mailbox, mailbox_id, claim, report, "UnexpectedError", False
                )
            finally:
                if session is not None:
                    await asyncio.to_thread(session.close)
            report.outcome = "ok" if complete else "partial"
            # A partial pass (the per-pass bound, the deadline) goes on at the next tick.
            wait = self.imap.poll_interval_s if complete else 0
            await self._fenced(
                mailbox.tenant_id,
                mailbox_id,
                claim.lease,
                poll_lease=None,
                consecutive_failures=0,
                last_error_class=None,
                last_success_at=func.now(),
                next_poll_at=func.now() + timedelta(seconds=wait),
            )
            log.info(
                "imap poll (%s): %s, %d taken, %d replayed, %d known, %d refused, %d documents",
                mailbox.name,
                report.outcome,
                report.taken,
                report.replayed,
                report.duplicates,
                sum(report.refused.values()),
                report.created,
            )
            return report

    async def _failed(
        self,
        mailbox: MailboxConfig,
        mailbox_id: UUID,
        claim: _Claim,
        report: PassReport,
        error_class: str,
        transient: bool,
    ) -> PassReport:
        failures = claim.failures + 1
        report.error_class = error_class
        values: dict[str, Any] = {
            "poll_lease": None,
            "consecutive_failures": failures,
            "last_error_class": error_class,
        }
        if transient and failures < self.imap.max_failures:
            policy_ = RetryPolicy(
                base_s=self.imap.backoff_base_s, cap_s=self.imap.backoff_cap_s, rng=self.rng
            )
            wait = policy_.wait_s(failures)
            values["next_poll_at"] = func.now() + timedelta(seconds=wait)
            report.outcome = "retrying"
            log.warning(
                "imap poll (%s) failed (%s), attempt %d; next in %.0f s",
                mailbox.name,
                error_class,
                failures,
                wait,
            )
        else:
            values["status"] = "failed"
            report.outcome = "failed"
            log.error(
                "imap poll (%s) failed (%s); polling stopped (dead letter)",
                mailbox.name,
                error_class,
            )
        if (
            await self._fenced(mailbox.tenant_id, mailbox_id, claim.lease, **values)
            and report.outcome == "failed"
        ):
            observability.capture_dead(ImapDeadLetter(error_class))
        return report

    async def _pass(
        self,
        mailbox: MailboxConfig,
        mailbox_id: UUID,
        claim: _Claim,
        session: MailboxSession,
        report: PassReport,
        deadline: float,
    ) -> bool:
        """Read the folder from the cursor on; True when every new message was decided on."""
        state = await asyncio.to_thread(session.select, mailbox.folder, mailbox.after == "none")
        end = await asyncio.to_thread(self._folder_end, session, state, mailbox.folder)
        source = mailbox.source_hash()
        last_uid = claim.last_uid
        if claim.uidvalidity != state.uidvalidity or claim.source_hash != source:
            # A new folder, or one the server renumbered (RFC 3501 §2.3.1.1), or config that
            # points the name elsewhere: the old UIDs mean nothing. Start again from UID 1;
            # messages already decided on are known by their key and size.
            reset = claim.uidvalidity is not None
            last_uid = 0
            if claim.source_hash != source and mailbox.start == "new":
                # A new source with `start: new`: mail already in the folder is never read, so
                # pointing the poller at a folder with years of mail can't flood the tenant. A
                # renumbered folder of the same source starts again from 1 (known messages are
                # skipped by key and size). Without UIDNEXT, after the last message's UID
                # (`_folder_end`, follow-ups 194 and 211).
                last_uid = end
            values: dict[str, Any] = {
                "uidvalidity": state.uidvalidity,
                "source_hash": source,
                "last_uid": last_uid,
            }
            if reset:
                values["cursor_resets"] = imap_mailboxes.c.cursor_resets + 1
                report.cursor_reset = True
                log.warning(
                    "imap poll (%s): UIDVALIDITY or source changed; cursor reset", mailbox.name
                )
            if not await self._fenced(mailbox.tenant_id, mailbox_id, claim.lease, **values):
                raise _LeaseLost
        uids, scanned_to, at_end = await asyncio.to_thread(self._new_uids, session, end, last_uid)
        limit = self.imap.max_messages_per_pass
        ctx = _Ctx(mailbox, mailbox_id, claim, state.uidvalidity, session, report, deadline)
        for uid in uids[:limit]:
            if time.monotonic() >= deadline:
                return False
            if not await self._message(ctx, uid):
                return False
        if len(uids) > limit:
            return False
        # Every UID up to `scanned_to` was searched and decided on; new mail gets higher UIDs.
        if scanned_to > (uids[-1] if uids else last_uid):
            await self._advance(ctx, scanned_to)
        return at_end

    @staticmethod
    def _folder_end(session: MailboxSession, state: FolderState, folder: str) -> int:
        """The highest UID this pass searches to (follow-up 194): UIDNEXT - 1, from SELECT's
        answer or, on a server whose SELECT answer has none (RFC 3501 requires it), from
        `STATUS <folder> (UIDNEXT)`; failing both, the last message's UID (`UID FETCH *
        (UID)`). Each answer is a number, never the backlog, so the windows below bound every
        search. A folder SELECT counted empty is 0. One SELECT did not count as empty but whose
        last message names no UID is `NoHighestUid`, not retried: the mailbox dead-letters
        where it can be seen, instead of reading nothing for good (review of wave 23A)."""
        uidnext = state.uidnext if state.uidnext is not None else session.status_uidnext(folder)
        if uidnext is not None:
            return min(max(uidnext - 1, 0), UINT32)
        if state.exists == 0:
            return 0
        top = session.highest_uid()
        if top is None:
            raise ImapError("NoHighestUid", transient=False)
        return top

    def _new_uids(
        self, session: MailboxSession, end: int, last_uid: int
    ) -> tuple[list[int], int, bool]:
        """New UIDs up to `end` (`_folder_end`) in ascending order (at most one more than a
        pass takes), the highest UID searched, and whether the search reached `end`. Searched
        in windows, so neither a large mailbox nor a sparse UID range makes one huge answer."""
        low = last_uid + 1
        limit = self.imap.max_messages_per_pass + 1
        found: list[int] = []
        scanned_to = last_uid
        windows = 0
        while low <= end and len(found) < limit and windows < self.imap.max_search_windows:
            high = min(end, low + self.imap.search_window - 1)
            found.extend(u for u in session.search(low, high) if low <= u <= high)
            scanned_to = high
            low = high + 1
            windows += 1
        return sorted(found), scanned_to, scanned_to >= end

    async def _known(self, ctx: _Ctx, key: str, size: int) -> str | None:
        """The outcome recorded for a message with this key, size and header hash in this
        mailbox, if any. The size and the Date and From hash too (follow-up 212), so a reused
        Message-ID hides a different message only if it also has exactly the same size, Date and
        From: such a message is skipped unread, as a copy. A row recorded before migration 0025
        has no hash and matches on key and size, as it did then."""
        m = imap_messages.c
        async with tenant_session(self.sessions, ctx.mailbox.tenant_id) as session:
            query = (
                select(m.outcome)
                .where(m.mailbox_id == ctx.mailbox_id, m.message_key == key, m.size_bytes == size)
                .order_by(m.created_at)
                .limit(1)
            )
            if ctx.header_hash is not None:
                query = query.where(or_(m.header_hash.is_(None), m.header_hash == ctx.header_hash))
            outcome: str | None = (await session.execute(query)).scalar_one_or_none()
            return outcome

    async def _known_unkeyed(self, ctx: _Ctx, size: int) -> str | None:
        """The outcome recorded for a message without a key (refused `too_large` before its
        body was read, as it had no Message-ID) of this size and Date and From hash in this
        mailbox, if any (follow-up 195): so it is not recorded again after a cursor reset. A
        message is matched this way only when its header has one Date and one From
        (`identifies_without_key`); another message with no Message-ID and the same From, Date
        and size is taken for the same one. A `header_too_large` refusal has neither key nor
        hash (its header was never read), so it is still recorded again after a reset."""
        if ctx.header_hash is None:
            return None
        m = imap_messages.c
        async with tenant_session(self.sessions, ctx.mailbox.tenant_id) as session:
            query = (
                select(m.outcome)
                .where(
                    m.mailbox_id == ctx.mailbox_id,
                    m.message_key.is_(None),
                    m.reason == "too_large",
                    m.size_bytes == size,
                    m.header_hash == ctx.header_hash,
                )
                .order_by(m.created_at)
                .limit(1)
            )
            outcome: str | None = (await session.execute(query)).scalar_one_or_none()
            return outcome

    async def _advance(self, ctx: _Ctx, uid: int, message: dict[str, Any] | None = None) -> None:
        """Move the cursor to `uid` and, with `message`, record the decision on it: one
        transaction, fenced by the lease, so a pass that lost its lease records nothing."""
        c = imap_mailboxes.c
        values: dict[str, Any] = {"last_uid": func.greatest(c.last_uid, uid)}
        session_ = tenant_session(self.sessions, ctx.mailbox.tenant_id)
        async with session_ as session, session.begin():
            if message is not None:
                inserted = (
                    await session.execute(
                        insert(imap_messages)
                        .values(
                            tenant_id=ctx.mailbox.tenant_id,
                            mailbox_id=ctx.mailbox_id,
                            uidvalidity=ctx.uidvalidity,
                            uid=uid,
                            header_hash=ctx.header_hash,
                            **message,
                        )
                        .on_conflict_do_nothing()
                        .returning(imap_messages.c.uid)
                    )
                ).one_or_none()
                if inserted is not None:
                    refused = message["outcome"] == "refused"
                    counter = "messages_refused" if refused else "messages_taken"
                    values[counter] = c[counter] + 1
                    values["documents_created"] = c.documents_created + message.get(
                        "documents_created", 0
                    )
            row = (
                await session.execute(
                    update(imap_mailboxes)
                    .where(c.id == ctx.mailbox_id, c.poll_lease == ctx.claim.lease)
                    .values(updated_at=func.now(), **values)
                    .returning(c.id)
                )
            ).one_or_none()
            if row is None:
                raise _LeaseLost  # rolls the record back with the cursor

    async def _refuse(
        self, ctx: _Ctx, uid: int, key: str | None, size: int, reason: RefusedReason
    ) -> None:
        await self._advance(
            ctx,
            uid,
            {"message_key": key, "size_bytes": size, "outcome": "refused", "reason": reason},
        )
        ctx.report.refused[reason] += 1
        log.info("imap poll (%s): message uid %d refused (%s)", ctx.mailbox.name, uid, reason)

    async def _after(self, ctx: _Ctx, uid: int) -> None:
        """Flag or move a message, before it is recorded (follow-up 196). A refusal (the server
        answered NO) is counted and the message is recorded anyway: the worst case is a message
        left unflagged. A transient failure ends the pass with the message unrecorded and the
        cursor before it, so the next pass reads it again and tries again."""
        try:
            if ctx.mailbox.after == "flag":
                await asyncio.to_thread(ctx.session.mark_seen, uid)
            elif ctx.mailbox.after == "move" and ctx.mailbox.move_to is not None:
                await asyncio.to_thread(ctx.session.move, uid, ctx.mailbox.move_to)
        except ImapError as exc:
            ctx.report.after_failed += 1
            log.warning(
                "imap poll (%s): uid %d not %s (%s); %s",
                ctx.mailbox.name,
                uid,
                "moved" if ctx.mailbox.after == "move" else "flagged",
                exc.error_class,
                "not recorded: read again next pass"
                if exc.transient
                else "the server refused: recorded anyway",
            )
            if exc.transient:
                raise  # the connection is likely gone: the pass backs off

    async def _skip_known(self, ctx: _Ctx, uid: int, outcome: str) -> None:
        """A message decided on before (a copy, or the same one after a cursor reset): not
        fetched or recorded again; flagged or moved unless it was refused, before the cursor
        passes it (follow-up 196)."""
        ctx.report.duplicates += 1
        if outcome != "refused":
            await self._after(ctx, uid)
        await self._advance(ctx, uid)

    async def _message(self, ctx: _Ctx, uid: int) -> bool:
        """Decide on one message; False when the pass must stop (the connection is unusable)."""
        cap = self.imap.message_cap(self.settings)
        ctx.header_hash = None  # never the message before's
        try:
            meta = await asyncio.to_thread(ctx.session.fetch_meta, uid)
        except ResponseTooLarge:
            await self._refuse(ctx, uid, None, 0, "header_too_large")
            return False
        if meta is None:
            ctx.report.gone += 1
            await self._advance(ctx, uid)
            return True
        ctx.header_hash = header_hash(meta.header)
        pre_key = header_key(meta.header)
        known = None if pre_key is None else await self._known(ctx, pre_key, meta.size)
        if known is None and pre_key is None and identifies_without_key(meta.header):
            # No Message-ID: one refused before its body was read has no key (follow-up 195).
            known = await self._known_unkeyed(ctx, meta.size)
        if known is not None:
            await self._skip_known(ctx, uid, known)
            return True
        if meta.size > cap:
            await self._refuse(ctx, uid, pre_key, meta.size, "too_large")
            return True
        try:
            raw = await asyncio.to_thread(ctx.session.fetch_message, uid, cap)
        except ResponseTooLarge:  # the server sent more than RFC822.SIZE said
            await self._refuse(ctx, uid, pre_key, meta.size, "too_large")
            return False
        if raw is None:
            ctx.report.gone += 1
            await self._advance(ctx, uid)
            return True
        try:
            plan = await asyncio.to_thread(plan_message, raw, self.settings.upload_max_bytes)
        except EmailRefused as exc:
            key = pre_key or f"r-{sha256_hex(raw)}"
            known = None if pre_key is not None else await self._known(ctx, key, meta.size)
            if known is not None:
                await self._skip_known(ctx, uid, known)
            else:
                await self._refuse(ctx, uid, key, meta.size, refusal_reason(exc))
            return True
        domains = ctx.mailbox.allowed_sender_domains
        allowed = domains is None or await asyncio.to_thread(
            sender_allowed, raw, domains, ctx.mailbox.trusted_authserv_id
        )
        del raw
        key = message_key(plan)
        known = None if key == pre_key else await self._known(ctx, key, meta.size)
        if known is not None:
            await self._skip_known(ctx, uid, known)
            return True
        if not allowed:
            await self._refuse(ctx, uid, key, meta.size, "sender_not_allowed")
            return True
        return await self._store(ctx, uid, key, meta.size, plan)

    async def _store(self, ctx: _Ctx, uid: int, key: str, size: int, plan: EmailPlan) -> bool:
        tenant_id = ctx.mailbox.tenant_id
        # The charge `POST /emails` makes: each attachment that will create a document is one
        # write, all or nothing, on the mailbox's own counter (the mailbox is the caller, as an
        # API key is; follow-up 200) and then the tenant's. Over either limit nothing is
        # created (a refused charge of several writes is rolled back whole) and the message is
        # read again after the window.
        keys = {idempotency_key(plan, a) for a in plan.attachments}
        held = await held_keys(self.sessions, tenant_id, sorted(keys), source=SOURCE)
        decision = await check_write(
            self.sessions,
            tenant_id,
            mailbox_scope(ctx.mailbox.name),
            window_s=self.settings.rate_limit_window_s,
            caller_limit=self.imap.rate_limit_writes,
            tenant_limit=self.settings.rate_limit_tenant_writes,
            writes=len(keys - held),
        )
        if not decision.allowed:
            raise _RateLimited(
                decision.retry_after_s or self.settings.rate_limit_window_s,
                "mailbox" if decision.limit == "caller" else "tenant",
            )
        try:
            results = await store_attachments(self.sessions, self.store, tenant_id, plan)
        except KeyClash:
            log.error("imap poll (%s): idempotency key held by another file", ctx.mailbox.name)
            await self._refuse(ctx, uid, key, size, "key_clash")
            return True
        created = sum(r.created for r in results)
        # Flag or move first, then record (follow-up 196): a pass cut off between the two
        # leaves the message ahead of the cursor, to be read, replayed and recorded next pass.
        await self._after(ctx, uid)
        await self._advance(
            ctx,
            uid,
            {
                "message_key": key,
                "size_bytes": size,
                "outcome": "taken" if created else "replayed",
                "documents_created": created,
                "parts_skipped": len(plan.skipped),
            },
        )
        ctx.report.created += created
        if created:
            ctx.report.taken += 1
        else:
            ctx.report.replayed += 1
        return True


async def retry_mailbox(sessions: async_sessionmaker[AsyncSession], mailbox: MailboxConfig) -> bool:
    """Re-arm a `failed` mailbox (the dead letter): due now, failures forgotten, cursor kept."""
    c = imap_mailboxes.c
    async with tenant_session(sessions, mailbox.tenant_id) as session, session.begin():
        row = (
            await session.execute(
                update(imap_mailboxes)
                .where(c.name == mailbox.name, c.status == "failed")
                .values(
                    status="active",
                    consecutive_failures=0,
                    last_error_class=None,
                    poll_lease=None,
                    next_poll_at=func.now(),
                    updated_at=func.now(),
                )
                .returning(c.id)
            )
        ).one_or_none()
    return row is not None


_STATUS_COLUMNS: Final = (
    "status",
    "uidvalidity",
    "last_uid",
    "consecutive_failures",
    "last_error_class",
    "cursor_resets",
    "messages_taken",
    "messages_refused",
    "documents_created",
    "next_poll_at",
    "last_success_at",
)


async def mailbox_status(
    sessions: async_sessionmaker[AsyncSession], mailbox: MailboxConfig
) -> dict[str, Any] | None:
    c = imap_mailboxes.c
    async with tenant_session(sessions, mailbox.tenant_id) as session:
        row = (
            await session.execute(
                select(*(c[name] for name in _STATUS_COLUMNS)).where(c.name == mailbox.name)
            )
        ).one_or_none()
    return None if row is None else dict(row._mapping)


# -- the API's status read (follow-up 197) ---------------------------------------------------
# `GET /integrations/imap`: the tenant's mailboxes as the database has them, counts and states
# only. The API never holds the poller's config, so no server, account, folder or password is
# in it (the mailbox is its config's slug), and no cursor value either. Mounted by `app.py`.

router = APIRouter(prefix="/integrations/imap", tags=["integrations"])

# An active mailbox due longer than this was claimed by no poller: a pass claims a due mailbox
# within one tick (30 s) and pushes `next_poll_at` past its lease. A first value, not measured.
OVERDUE_S: Final = 900


class MailboxOut(BaseModel):
    name: str
    status: Literal["active", "failed"]
    consecutive_failures: int
    last_error_class: str | None
    cursor_resets: int
    messages_taken: int
    messages_refused: int
    documents_created: int
    next_poll_at: datetime
    last_polled_at: datetime | None
    last_success_at: datetime | None
    created_at: datetime
    # Active, but due for over OVERDUE_S: the poller is most likely not running.
    overdue: bool
    # What the person should do next, in words; null when nothing is needed.
    action: str | None


class ImapStatus(BaseModel):
    mailboxes: list[MailboxOut]
    # The first mailbox's action, or what to do when none is configured; null when nothing is.
    action: str | None


_MAILBOX_COLUMNS: Final = tuple(
    name for name in MailboxOut.model_fields if name not in ("overdue", "action")
)


def _mailbox_action(mailbox: dict[str, Any]) -> str | None:
    if mailbox["status"] == "failed":
        return (
            f"polling stopped ({mailbox['last_error_class']}): fix it, then run"
            f" `python -m intake_api.imap retry {mailbox['name']}` (docs/runbooks/imap.md)"
        )
    if mailbox["overdue"]:
        return "not polled for over 15 minutes: is the IMAP poller running? (docs/runbooks/imap.md)"
    return None


@router.get("", responses={503: {"description": "Database unavailable"}})
async def imap_status(request: Request, tenant_id: Tenant) -> ImapStatus:
    """The tenant's mailboxes, their poll state and counts, and what to do next."""
    c = imap_mailboxes.c
    overdue = and_(
        c.status == "active", c.next_poll_at < func.now() - timedelta(seconds=OVERDUE_S)
    ).label("overdue")
    query = select(*(c[name] for name in _MAILBOX_COLUMNS), overdue).order_by(c.name)
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            rows = (await session.execute(query)).all()
    except DBAPIError as exc:
        raise _db_error(exc, "imap status") from exc
    mailboxes = []
    for row in rows:
        values = row._asdict()
        mailboxes.append(MailboxOut(**values, action=_mailbox_action(values)))
    if not mailboxes:
        action: str | None = "no mailbox is configured for this tenant (docs/runbooks/imap.md)"
    else:
        action = next((m.action for m in mailboxes if m.action is not None), None)
    return ImapStatus(mailboxes=mailboxes, action=action)


# -- the poller process -----------------------------------------------------------------------


@asynccontextmanager
async def _poller(settings: Settings, imap: ImapSettings) -> AsyncIterator[MailboxPoller]:
    from intake_api.blobstore import open_s3
    from intake_api.db import create_engine
    from intake_api.tenancy import session_factory

    engine = create_engine(settings.database_url)
    try:
        async with open_s3(settings) as store:
            yield MailboxPoller(session_factory(engine), store, settings, imap)
    finally:
        await engine.dispose()


def _load(imap: ImapSettings) -> list[MailboxConfig] | None:
    try:
        mailboxes = load_mailboxes(imap)
    except ImapConfigError as exc:
        log.error("imap poller: %s", exc)
        return None
    if not mailboxes:
        log.error("imap poller: no mailbox configured in %s", MAILBOXES_FILE)
        return None
    return mailboxes


async def run_poller(*, once: bool = False) -> int:
    from intake_api.settings import load_settings

    # The API service's second process, as the Drive poller (ADR 0024 P4): the `api` role and
    # the API's object-store keys; the mailbox config and passwords come from its own folder.
    settings = load_settings("api")
    logs.configure(logging.INFO, settings.log_format)
    observability.init("worker", queue="imap")
    imap = ImapSettings()
    mailboxes = _load(imap)
    if mailboxes is None:
        return 2
    async with _poller(settings, imap) as poller:
        log.info("imap poller starting: %d mailboxes", len(mailboxes))
        while True:
            await poller.poll_all(mailboxes)
            if once:
                return 0
            await asyncio.sleep(imap.tick_s)


async def _admin(command: str, name: str | None) -> int:
    from intake_api.db import create_engine
    from intake_api.settings import load_settings
    from intake_api.tenancy import session_factory

    settings = load_settings("api")
    logs.configure(logging.INFO, "text")
    mailboxes = _load(ImapSettings())
    if mailboxes is None:
        return 2
    if name is not None:
        mailboxes = [m for m in mailboxes if m.name == name]
        if not mailboxes:
            log.error("imap: no configured mailbox is named %s", name)
            return 2
    engine = create_engine(settings.database_url)
    try:
        sessions = session_factory(engine)
        for mailbox in mailboxes:
            if command == "retry":
                done = await retry_mailbox(sessions, mailbox)
                print(f"{mailbox.name}: {'re-armed' if done else 'not failed; nothing to do'}")
            else:
                state = await mailbox_status(sessions, mailbox)
                print(json.dumps({"mailbox": mailbox.name, "state": state}, default=str))
    finally:
        await engine.dispose()
    return 0


def check_config(imap: ImapSettings) -> int:
    """Validate the config and the password files without connecting. Prints names, tenants,
    hosts and choices only: never a username or a password."""
    mailboxes = _load(imap)
    if mailboxes is None:
        return 2
    status = 0
    for m in mailboxes:
        try:
            read_password(m, imap.directory())
            readable = "ok"
        except ImapError as exc:
            readable, status = exc.error_class, 2
        print(
            f"{m.name}: tenant {m.tenant_id}, {m.host}:{m.port} ({m.tls}), folder {m.folder!r},"
            f" after {m.after}, password file {readable}"
        )
    return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m intake_api.imap")
    sub = parser.add_subparsers(dest="command", required=True)
    poll = sub.add_parser("poll", help="poll the configured mailboxes (the API's IMAP poller)")
    poll.add_argument("--once", action="store_true", help="one round, then exit")
    sub.add_parser("check", help="validate mailboxes.json and the password files; no connection")
    status = sub.add_parser("status", help="each configured mailbox's cursor and outcome")
    status.add_argument("name", nargs="?")
    retry = sub.add_parser("retry", help="re-arm a failed (dead-lettered) mailbox")
    retry.add_argument("name")
    args = parser.parse_args(argv)
    if args.command == "check":
        logs.configure(logging.INFO, "text")
        return check_config(ImapSettings())
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    if args.command == "poll":
        return asyncio.run(run_poller(once=args.once), loop_factory=loop_factory)
    return asyncio.run(_admin(args.command, args.name), loop_factory=loop_factory)


if __name__ == "__main__":
    raise SystemExit(main())
