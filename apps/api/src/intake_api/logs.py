"""Process logging, in one place: each entry point calls `configure` once at start (S7.2).

- Format: one JSON object per line on stderr (`INTAKE_LOG_FORMAT=json`, the default), or one
  plain line (`text`, for local development). The fields are in `docs/runbooks/logs.md`.
- Correlation: `bound` and `bind` hold the context fields (`CONTEXT_FIELDS`) in a context
  variable, so every line logged inside a request or a stage job carries them, across `await`
  and into `asyncio.to_thread` (which copies the context). The API binds `request_id` and the
  route's `document_id` per request (`RequestContext`); `StageRunner.run` binds the job's.
- Redaction: `RedactFilter` and the formatters replace secret-shaped values (`SECRET_PATTERNS`)
  as a backstop. Code still must not log secrets; this catches the mistake, it is not the rule.
- `QUIET` holds third-party loggers that would log what must stay out of the logs: httpx logs
  every request's URL at INFO, and a webhook URL can carry a token (ADR 0018); httpcore logs
  hosts and ports at DEBUG. They are held at WARNING.
- uvicorn's access line (`uvicorn.access`) keeps the method, path and status but loses the query
  string (`AccessQueryFilter`): the Drive callback's carries an OAuth authorization code and its
  state, and `GET /documents?q=` a person's search text.
- Error reporting (Sentry, D24) lives in `intake_api.observability`: it tags events with the
  same context through `current` and sends no log records (runbook `docs/runbooks/sentry.md`).
"""

import copy
import json
import logging
import re
import sys
import uuid
from collections.abc import Iterator, Mapping, MutableMapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, Final, Literal

from starlette.types import ASGIApp, Message, Receive, Scope, Send

LogFormat = Literal["json", "text"]

FORMAT: Final = "%(asctime)s %(levelname)s %(name)s %(message)s"

QUIET: Final[Mapping[str, int]] = {"httpx": logging.WARNING, "httpcore": logging.WARNING}

# The correlation fields, in output order. `run_id` is the stage attempt's `stage_runs` row.
CONTEXT_FIELDS: Final = ("request_id", "tenant_id", "document_id", "stage", "job_id", "run_id")

REDACTED: Final = "[redacted]"

# Secret shapes this codebase hands out or holds, kept to the value: the prefix stays, so a line
# still says what kind of secret was nearly logged. No pattern matches `"` or `\`, so redacting a
# serialised JSON line never breaks it, and each replacement leaves nothing a pattern matches.
#
# The web copy (apps/web/src/lib/sentry-scrub.ts `SECRET_PATTERNS`) has the same sources, and
# both are run against one case list, tests/data/redaction-cases.json (follow-up 158). So
# they behave alike: every pattern is compiled with `re.ASCII` (JavaScript's `\b` and case
# folding without the `u` flag are ASCII-only), and whitespace is spelled `[ \t\n\r\f\v]`
# (Python's ASCII `\s`; JavaScript's `\s` also takes Unicode spaces).
_W: Final = r" \t\n\r\f\v"
# Before `1//` and `AQ.`: not after a letter or digit (`FAQ.` is a word, not a key), unless
# after a percent-escape (`%3DAQ.…`, a URL-encoded `=`), so an encoded value is still caught.
_START: Final = r"(?:(?<![A-Za-z0-9])|(?<=%[0-9A-Fa-f]{2}))"
SECRET_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = tuple(
    (re.compile(source, re.ASCII | flags), replacement)
    for source, flags, replacement in (
        (r"whsec_[A-Za-z0-9+/=]+", 0, "whsec_" + REDACTED),  # webhook signing secrets
        (r"intk_[A-Za-z0-9_]+", 0, "intk_" + REDACTED),  # API keys
        (r"ises_[A-Za-z0-9_-]+", 0, "ises_" + REDACTED),  # web session tokens
        (rf"\bBearer[{_W}]+[A-Za-z0-9._~+/=-]+", re.IGNORECASE, "Bearer " + REDACTED),
        # Google's own documentation confirms none of the four Google shapes below exactly
        # (docs/research/2026-12-30-google-key-token-formats.md, follow-up 158), so each is
        # kept wide, failing safe: a pattern that over-matches only redacts more. Standard API
        # keys: Google's example key is `AIza` and 35 more characters, but no length is
        # promised, so a longer one is redacted whole rather than leaving its tail. No anchor
        # before `AIza` or `ya29.`: a word boundary would miss `%3DAIza…`.
        (r"AIza[0-9A-Za-z_-]{35,}", 0, REDACTED),
        # OAuth access and refresh tokens: documented only as opaque, up to 2048 and 512
        # bytes; the prefixes are observed, not specified.
        (r"ya29\.[A-Za-z0-9._-]+", 0, "ya29." + REDACTED),
        (_START + r"1//[A-Za-z0-9._-]{20,}", 0, "1//" + REDACTED),
        # Gemini auth keys in the `AQ.` form: Google AI Studio creates every new key as an
        # auth key starting 2026-05-28, and documents the key type, never its string format.
        (_START + r"AQ\.[A-Za-z0-9._-]{20,}", 0, "AQ." + REDACTED),
        # A URL's password: `scheme://user:password@host`.
        (
            rf"([A-Za-z][A-Za-z0-9+.-]*://[^{_W}:/@\"\\]*):[^{_W}/@\"\\]*@",
            0,
            r"\1:" + REDACTED + "@",
        ),
        # Credential-named query parameters.
        (
            r"([?&](?:token|access_token|refresh_token|api_key|apikey|key|secret|password|sig"
            rf"|code|state)=)[^&{_W}\"\\]+",
            re.IGNORECASE,
            r"\1" + REDACTED,
        ),
    )
)

# An upstream's X-Request-ID is reused only if it is this shape; anything else is replaced, so a
# client can't write arbitrary text (or a forged second line) into the logs.
REQUEST_ID: Final = re.compile(r"[A-Za-z0-9._-]{1,64}")
REQUEST_ID_HEADER: Final = b"x-request-id"

# What a LogRecord carries on its own; everything else on a record came from `extra=`.
_RECORD_ATTRS: Final = frozenset(
    {*logging.LogRecord("", 0, "", 0, "", (), None).__dict__, "message", "asctime", "taskName"}
)

# The record's own fields an unformattable record keeps (`_unformattable`).
_SAFE_RECORD_ATTRS: Final = (
    *("name", "levelno", "levelname", "pathname", "filename", "module", "lineno", "funcName"),
    *("created", "msecs", "relativeCreated", "thread", "threadName", "process", "processName"),
    "taskName",
)

_fields: ContextVar[Mapping[str, str]] = ContextVar(
    "intake_log_fields", default=MappingProxyType({})
)
_scope: ContextVar[MutableMapping[str, Any] | None] = ContextVar("intake_log_scope", default=None)


# -- context --------------------------------------------------------------------------------


def _checked(fields: Mapping[str, object]) -> dict[str, str]:
    unknown = set(fields) - set(CONTEXT_FIELDS)
    if unknown:
        raise ValueError(f"not a log context field: {sorted(unknown)}")
    return {name: str(value) for name, value in fields.items() if value is not None}


@contextmanager
def bound(**fields: object) -> Iterator[None]:
    """Add context fields for the block (`None` values are left out); restored on exit."""
    token = _fields.set({**_fields.get(), **_checked(fields)})
    try:
        yield
    finally:
        _fields.reset(token)


def bind(**fields: object) -> None:
    """Add context fields for the rest of the current context. Inside a `bound` block (or a
    request) they end with it; call it only there, or they outlive the work they describe."""
    _fields.set({**_fields.get(), **_checked(fields)})


def current() -> dict[str, str]:
    """The context fields in force here, the request route's `document_id` included."""
    fields = dict(_fields.get())
    scope = _scope.get()
    if scope is not None and "document_id" not in fields:
        # The router fills `path_params` in the request's own scope after this middleware ran;
        # the value is client input, so only a well-formed UUID is taken.
        raw = scope.get("path_params", {}).get("document_id")
        with suppress(ValueError):
            fields["document_id"] = str(uuid.UUID(str(raw)))
    return fields


# -- redaction ------------------------------------------------------------------------------


def redact(text: str) -> str:
    for pattern, replacement in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _redact_value(value: object) -> object:
    return redact(value) if isinstance(value, str) else value


class RedactFilter(logging.Filter):
    """Hands the handler a copy of the record with secret-shaped values redacted: the message
    (arguments merged in), string `extra=` values, the traceback and the stack. The original
    record, which other handlers may see, is not changed.

    A handler runs its filters outside the `try` that sends emit errors to `handleError`, so an
    error here would raise at the call site (a format that does not match its arguments, an
    argument whose `__str__` fails, a traceback that cannot be formatted). It never does: such a
    record becomes a fixed line naming the error and the call site, so nothing is dropped."""

    def filter(self, record: logging.LogRecord) -> logging.LogRecord:
        try:
            return self._redacted(record)
        except Exception as error:
            return _unformattable(record, error)

    def _redacted(self, record: logging.LogRecord) -> logging.LogRecord:
        clean = copy.copy(record)
        clean.msg = redact(record.getMessage())
        clean.args = None
        for name, value in record.__dict__.items():
            if name not in _RECORD_ATTRS:
                setattr(clean, name, _redact_value(value))
        if record.exc_info and not record.exc_text:
            clean.exc_text = logging.Formatter().formatException(record.exc_info)
        if clean.exc_text:
            clean.exc_text = redact(clean.exc_text)
        if clean.stack_info:
            clean.stack_info = redact(clean.stack_info)
        return clean


def _unformattable(record: logging.LogRecord, error: Exception) -> logging.LogRecord:
    """A copy carrying only what is known to be safe to format: the record's own fields and the
    context fields (strings, set by `ContextFilter`), no arguments, extras or traceback. The
    message and arguments are left out, since they could not be read."""
    safe = (*_SAFE_RECORD_ATTRS, *CONTEXT_FIELDS)
    clean = logging.makeLogRecord(
        {name: getattr(record, name) for name in safe if hasattr(record, name)}
    )
    clean.msg = (
        f"unformattable log record ({type(error).__name__}) from {record.name}:{record.lineno}"
    )
    clean.args = None
    return clean


class ContextFilter(logging.Filter):
    """Copies the context fields onto each record; a field passed in `extra=` wins."""

    def filter(self, record: logging.LogRecord) -> bool:
        for name, value in current().items():
            if not hasattr(record, name):
                setattr(record, name, value)
        return True


# -- formatters -----------------------------------------------------------------------------


def _timestamp(record: logging.LogRecord) -> str:
    when = datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds")
    return when.replace("+00:00", "Z")


class JsonFormatter(logging.Formatter):
    """One JSON object per record: ts, level, logger, message, the context fields present, any
    other `extra=` fields, then `exc` and `stack` if there are any."""

    def format(self, record: logging.LogRecord) -> str:
        line: dict[str, object] = {
            "ts": _timestamp(record),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for name in CONTEXT_FIELDS:
            if (value := getattr(record, name, None)) is not None:
                line[name] = value
        for name, value in record.__dict__.items():
            if name not in _RECORD_ATTRS and name not in line:
                line[name] = value
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            line["exc"] = record.exc_text
        if record.stack_info:
            line["stack"] = self.formatStack(record.stack_info)
        return redact(json.dumps(line, default=str))


class TextFormatter(logging.Formatter):
    """`FORMAT`, then the context fields present as `name=value`."""

    def __init__(self) -> None:
        super().__init__(FORMAT)

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        context = " ".join(
            f"{name}={value}"
            for name in CONTEXT_FIELDS
            if (value := getattr(record, name, None)) is not None
        )
        if context:
            head, sep, tail = text.partition("\n")  # after the message, before any traceback
            text = f"{head} [{context}]{sep}{tail}"
        return redact(text)


def handler(fmt: LogFormat = "json", stream: Any = None) -> logging.Handler:
    """A stream handler (stderr by default) with the context and redaction filters."""
    out = logging.StreamHandler(stream if stream is not None else sys.stderr)
    out.addFilter(ContextFilter())
    out.addFilter(RedactFilter())
    out.setFormatter(JsonFormatter() if fmt == "json" else TextFormatter())
    return out


# -- setup ----------------------------------------------------------------------------------


ACCESS_LOGGER: Final = "uvicorn.access"


class AccessQueryFilter(logging.Filter):
    """Cuts the query string from uvicorn's access line. Its arguments are (client, method,
    path with query string, HTTP version, status); anything else passes as it is, to the
    redaction filter that still runs on every line."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
            record.args = (*args[:2], args[2].split("?", 1)[0], *args[3:])
        return True


def quiet_third_party() -> None:
    """Hold the `QUIET` loggers at their level, whatever the root logger's level, and cut the
    query string from uvicorn's access line."""
    for name, level in QUIET.items():
        logging.getLogger(name).setLevel(level)
    access = logging.getLogger(ACCESS_LOGGER)
    if not any(isinstance(f, AccessQueryFilter) for f in access.filters):
        access.addFilter(AccessQueryFilter())


def configure(level: int = logging.INFO, fmt: LogFormat = "json") -> None:
    """The root handler and level (left alone if the root logger has handlers already, as under
    pytest), then `QUIET`."""
    root = logging.getLogger()
    if not root.handlers:
        root.addHandler(handler(fmt))
        root.setLevel(level)
    quiet_third_party()


# -- the API's per-request context ----------------------------------------------------------


def request_id_from(scope: Scope) -> str:
    """The request's X-Request-ID if it is well formed, else a new one."""
    for name, value in scope.get("headers", []):
        if name == REQUEST_ID_HEADER:
            candidate: str = value.decode("latin-1")
            if REQUEST_ID.fullmatch(candidate):
                return candidate
            break
    return uuid.uuid4().hex


class RequestContext:
    """ASGI middleware: binds a fresh context with `request_id` (and, once routed, the path's
    `document_id`) for each HTTP request, and echoes the id in the X-Request-ID response header."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = request_id_from(scope)

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (k, v) for k, v in message.get("headers", []) if k.lower() != REQUEST_ID_HEADER
                ]
                headers.append((REQUEST_ID_HEADER, request_id.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        fields = _fields.set(MappingProxyType({"request_id": request_id}))
        routed = _scope.set(scope)
        try:
            await self.app(scope, receive, send_with_id)
        finally:
            _scope.reset(routed)
            _fields.reset(fields)
