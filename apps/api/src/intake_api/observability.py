"""Error reporting and tracing with Sentry (S7.1, D24; runbook docs/runbooks/sentry.md).

- On only with a DSN. `init(service)` reads `INTAKE_SENTRY_DSN_API` or `_WORKER` from the real
  environment, else from the gitignored `infra/local/sentry.env` (only in a repo checkout,
  `settings.local_sentry_env_file`; follow-up 19). No DSN (tests, CI, a fresh clone), or an
  empty one, and nothing is set up: `sentry_sdk.init` is not called, so no event can leave the
  process.
- What is sent: an exception's type, its stack (code only: no local variables), the route or
  stage, and the correlation IDs (`document_id`, `stage`, `request_id`, `run_id`, `job_id`;
  IDs, not PII). What is never sent: exception messages (they can quote document text or
  extracted values: find the full error in the JSON logs by its `document_id` or `request_id`),
  request bodies, cookies, query strings, headers outside `HEADER_ALLOWLIST`, the user or the
  client address, `extra`, file names. Collection is switched off in the SDK
  (`data_collection`), and `scrub_event`, `scrub_span` and `scrub_breadcrumb` enforce it again
  on what is about to be sent, allowlist first, then every string through `logs.redact` (the
  same secret patterns as the logs). A scrubber that fails drops the event (a span, which the
  SDK can't drop, is cut to its name).
- Integrations are listed, never auto-enabled: an auto-enabled AI-library integration would
  record prompts and responses, which are document text. No trace headers go to any outgoing
  request (`trace_propagation_targets=[]`): a webhook receiver or a model provider learns
  nothing of our traces.
- Volume (Developer plan, 5,000 errors a month, docs/PROJECT.md §4): the API reports unhandled
  errors and 5xx responses other than its deliberate 503s (`REPORTED_STATUS_CODES`); a worker
  reports a stage only when it goes dead, once per dead transition, never a retry
  (`worker.ReportingStageRunner`). Each process also stops sending after
  `sentry_max_events_per_hour` error events in a clock hour (first value, not measured).
  Logs are not sent (no logging integration).
- Tracing (S7.2) is off unless `INTAKE_SENTRY_TRACES_SAMPLE_RATE` is above 0 (default 0). Then
  a share of API requests (one segment span per request, named after its route template:
  `/documents/{document_id}`, never the path) and of stage jobs (one segment span per job,
  named after the stage, with `stage`, `attempt` and `outcome`) is traced, with their database
  queries, outgoing HTTP calls, model calls (`model_span`) and object-store calls
  (`store_span`, named after the operation and bucket, never the key) as child spans. The sampler
  follows no incoming `sampled` flag, continues an incoming trace only from the same Sentry
  organisation (`strict_trace_continuation`; the web app sends one to the API) and only from
  `sentry_trace_peers` (the web server's address; other callers' trace headers are dropped
  before Sentry reads them, `gate_trace_headers`), and stops
  after `sentry_max_traces_per_hour` traces in a clock hour. A query's span keeps its SQL text
  with every literal replaced (`clean_sql`); bound values are never collected.
"""

import ipaddress
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, cast
from uuid import UUID

import sentry_sdk
from pydantic import Field, IPvAnyAddress, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sentry_sdk.integrations import Integration
from sentry_sdk.integrations.atexit import AtexitIntegration
from sentry_sdk.integrations.dedupe import DedupeIntegration
from sentry_sdk.integrations.excepthook import ExcepthookIntegration
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.httpx import HttpxIntegration
from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration
from starlette.types import ASGIApp, Receive, Scope, Send

from intake_api import logs
from intake_api.settings import local_sentry_env_file

if TYPE_CHECKING:
    from sentry_sdk._types import DataCollectionUserOptions, Event, Hint, SpanJSON

log = logging.getLogger(__name__)

Service = Literal["api", "worker"]

# The log context fields sent as tags (errors) and attributes (spans). IDs only: the tenant ID is
# left out, so an event says nothing about whose document it was.
ID_FIELDS: Final = ("document_id", "stage", "request_id", "run_id", "job_id")

# Request headers kept on an event; every other header is dropped, not masked.
HEADER_ALLOWLIST: Final = frozenset(
    {"accept", "content-length", "content-type", "host", "x-request-id"}
)


def data_collection() -> "DataCollectionUserOptions":
    """What the SDK itself collects (sentry-sdk 3 `data_collection`): as little as it allows."""
    return {
        "user_info": False,
        "cookies": {"mode": "off"},
        "http_headers": {"request": {"mode": "allowlist", "terms": sorted(HEADER_ALLOWLIST)}},
        "http_bodies": [],
        "url_query_params": {"mode": "off"},
        "graphql": {"document": False, "variables": False},
        "gen_ai": {"inputs": False, "outputs": False},
        "mcp": {"inputs": False, "outputs": False},
        "database_query_data": False,
        "queues": False,
        "stack_frame_variables": False,
    }


# -- the allowlists the scrubbers keep --------------------------------------------------------

_EVENT_KEYS: Final = frozenset(
    {
        *("event_id", "timestamp", "level", "platform", "logger", "type", "fingerprint"),
        *("transaction", "transaction_info", "server_name", "release", "dist", "environment"),
        *("tags", "contexts", "exception", "threads", "breadcrumbs", "request", "sdk"),
        *("logentry", "message", "modules", "debug_meta"),
    }
)
_REQUEST_KEYS: Final = frozenset({"method", "url", "headers"})
_EXCEPTION_KEYS: Final = frozenset({"type", "module", "mechanism", "stacktrace", "thread_id"})
_THREAD_KEYS: Final = frozenset({"id", "name", "crashed", "current", "main", "stacktrace"})
_FRAME_KEYS: Final = frozenset(
    {
        *("filename", "abs_path", "function", "module", "lineno", "colno", "in_app"),
        *("context_line", "pre_context", "post_context", "platform", "instruction_addr"),
    }
)
_MECHANISM_KEYS: Final = frozenset({"type", "handled", "synthetic", "exception_id", "parent_id"})
_CONTEXTS: Final[Mapping[str, frozenset[str]]] = {
    "trace": frozenset({"trace_id", "span_id", "parent_span_id", "op", "status", "origin"}),
    "runtime": frozenset({"name", "version", "build"}),
    "os": frozenset({"name", "version", "build", "kernel_version"}),
    "response": frozenset({"status_code"}),
}
_BREADCRUMB_KEYS: Final = frozenset({"type", "category", "level", "timestamp", "message", "data"})
_SPAN_KEYS: Final = frozenset(
    {
        *("trace_id", "span_id", "parent_span_id", "name", "status", "is_segment"),
        *("start_timestamp", "end_timestamp", "links", "_segment_span"),
    }
)
# Span and breadcrumb attributes kept, by exact name; then by prefix.
_ATTRIBUTES: Final = frozenset(
    {
        *("db.system", "db.system.name", "db.name", "db.namespace", "db.user"),
        *("db.operation", "db.operation.name", "db.driver.name", "db.query.text"),
        *("http.method", "http.request.method", "http.status_code", "http.response.status_code"),
        *("http.route", "url.full", "url.scheme", "url", "method", "status_code"),
        *("reason", "server.address", "server.port", "messaging.destination.name"),
        *("messaging.message.id", "service", "queue", *ID_FIELDS),
        # A stage job's segment (`stage_span`) and a model call (`model_span`).
        *("attempt", "outcome", "provider", "gen_ai.operation.name", "gen_ai.provider.name"),
        "gen_ai.request.model",
        # An object-store call (`store_span`): the operation and the bucket, never the key.
        *("store.operation", "store.bucket"),
    }
)
_ATTRIBUTE_PREFIXES: Final = ("sentry.", "network.", "code.", "thread.", "process.runtime.")
# Inside the kept prefixes, nothing that holds a value somebody passed in.
_ATTRIBUTE_DENIED: Final = re.compile(r"parameter|query|body|header|cookie|user|address|message\.")

# A URL anywhere in free text: kept as scheme and host (and port). A webhook URL can carry its
# secret in the path as well as in the query (ADR 0018), and an outgoing request's span is named
# after its URL; the API's own routes are in the segment name (`/documents/{document_id}`).
_URL: Final = re.compile(
    r"\b([A-Za-z][A-Za-z0-9+.-]*)://(?:[^\s/?#@\"']*@)?([^\s/?#\"']*)[^\s\"']*"
)
# A bare path's query string or fragment (`GET /documents?q=…`): cut, as the web does.
_PATH_TAIL: Final = re.compile(r"(^|[\s\"'(=])(/[^\s?#\"']*)[?#][^\s\"')]*")
# IDs in a span name: one name per route, not one per document (the ID itself may be an
# attribute: `document_id`).
_NAME_IDS: Final = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
    r"|(?<![\w.:-])\d{4,}(?![\w.:-])"
)
# Literals in SQL text: quoted strings (also E'', U&'' and dollar-quoted), comments, numbers. Our
# statements bind every value (`hide_parameters`, `database_query_data` off), so this only
# matters for a literal someone writes into a statement later.
_SQL_VALUES: Final = re.compile(
    r"(?P<dollar>\$(?P<tag>[A-Za-z_]\w*|)\$.*?\$(?P=tag)\$)"
    r"|(?P<string>(?:(?<!\w)(?:[EeBbXxNn]|[Uu]&))?'(?:[^']|'')*'?)"
    r"|(?P<comment>--[^\n]*|/\*.*?(?:\*/|$))"
    r"|(?P<number>(?<![\w$.%])\d+(?:\.\d+)?(?:[eE][+-]?\d+)?(?!\w))",
    re.S,
)
_SQL_PLACEHOLDERS: Final = {"dollar": "$?$", "string": "'?'", "comment": " ", "number": "?"}

NOT_SENT: Final = "[not sent]"
# The name an API request's span gets when no route matched it (a 404): the path itself is the
# client's text.
UNROUTED: Final = "unrouted request"
# Segment name sources whose name is the request's own path (sentry-sdk `SegmentNameSource`).
_RAW_NAME_SOURCES: Final = frozenset({"url"})


# -- settings ---------------------------------------------------------------------------------


class SentrySettings(BaseSettings):
    """`INTAKE_SENTRY_*`, `INTAKE_ENVIRONMENT` and `INTAKE_RELEASE`. The web DSN in the same file
    is the web app's (`apps/web/next.config.ts`) and is ignored here."""

    model_config = SettingsConfigDict(env_prefix="INTAKE_", extra="ignore")

    sentry_dsn_api: SecretStr | None = None
    sentry_dsn_worker: SecretStr | None = None
    environment: str = Field(default="local", pattern=r"^[A-Za-z0-9._-]{1,64}$")
    # The git SHA the process runs, set by whoever starts it (a deploy, a CI job).
    release: str = Field(default="unknown", pattern=r"^[A-Za-z0-9._@+-]{1,128}$")
    # The share of API requests and stage jobs traced (S7.2). 0, the default, is tracing off.
    sentry_traces_sample_rate: float = Field(default=0.0, ge=0, le=1, allow_inf_nan=False)
    # First value, not measured: error events one process sends in a clock hour, at most.
    sentry_max_events_per_hour: int = Field(default=50, ge=0, le=5000)
    # First value, not measured: traces (segment spans) one process sends in a clock hour, at
    # most; the traces already running when the cap is reached still finish.
    sentry_max_traces_per_hour: int = Field(default=100, ge=0, le=100_000)
    # The TCP peers whose incoming trace headers the API follows (follow-up 236): the web
    # server's address. Any other caller's `sentry-trace`, `baggage`, `traceparent` and
    # `tracestate` are dropped before Sentry reads them (`TRACE_HEADERS`), so a client can't
    # pick its own sample draw. Default: loopback, where the web server runs locally (it binds
    # to 127.0.0.1). The address checked is the request's `client` as uvicorn sets it, which by
    # default comes from `X-Forwarded-For` when the TCP peer is loopback (uvicorn's
    # `forwarded_allow_ips`): runbook `sentry.md` says what that means behind a proxy.
    sentry_trace_peers: list[IPvAnyAddress] = Field(
        default_factory=lambda: [ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1")],
        max_length=16,
    )

    @field_validator("sentry_trace_peers")
    @classmethod
    def _plain_peers(
        cls, value: list[ipaddress.IPv4Address | ipaddress.IPv6Address]
    ) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
        """An IPv4-mapped IPv6 peer (`::ffff:a.b.c.d`) as its IPv4 address, as requests are
        compared (`_trusted_peer`)."""
        return [_plain(address) for address in value]

    @field_validator("sentry_dsn_api", "sentry_dsn_worker", mode="before")
    @classmethod
    def _empty_means_off(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    def dsn(self, service: Service) -> str | None:
        secret = self.sentry_dsn_api if service == "api" else self.sentry_dsn_worker
        return secret.get_secret_value().strip() if secret is not None else None


def load_settings(env_file: Path | None = None) -> SentrySettings:
    """The settings, with `env_file` (by default `infra/local/sentry.env` of the repo checkout
    this package runs from; none from an installed copy, follow-up 19) under the real
    environment, if the file exists."""
    path = env_file if env_file is not None else local_sentry_env_file()
    if path is not None and path.is_file():
        return SentrySettings(_env_file=path, _env_file_encoding="utf-8")
    return SentrySettings()


# -- setup ------------------------------------------------------------------------------------


# The traces this codebase starts: an API request (the Starlette integration) and a stage job
# (`stage_span`). A span outside them (a maintenance task's query) would be a trace of its own.
TRACED_OPS: Final = frozenset({"http.server", "queue.process"})


def traces_sampler(
    rate: float, budget: "_Budget | None" = None
) -> Callable[[dict[str, Any]], float]:
    """`rate` for an API request or a stage job, whatever an incoming trace header asks (its
    `sampled` flag is never followed: a client can't turn tracing on); none for anything else,
    none at rate 0, and none once `budget` (the process's hourly trace cap) is spent.

    The sampler is passed even at rate 0: without one, sentry-sdk follows an incoming
    `sampled=1` header and would send that request's spans."""
    traces = budget if budget is not None else _trace_budget

    def sample(context: dict[str, Any]) -> float:
        if rate <= 0:
            return 0.0
        span = context.get("transaction_context") or {}
        if span.get("op") not in TRACED_OPS or traces.spent():
            return 0.0
        return rate

    return sample


# The 5xx responses reported. 503 is the API's own "retry later" (the write cap, readiness, a
# transient database or object-store outage): in an outage every request gets one, so it is
# logged, not reported.
REPORTED_STATUS_CODES: Final = frozenset(range(500, 600)) - {503}


def integrations(service: Service) -> list[Integration]:
    base: list[Integration] = [AtexitIntegration(), DedupeIntegration(), ExcepthookIntegration()]
    if service == "api":
        codes = set(REPORTED_STATUS_CODES)
        return [
            *base,
            StarletteIntegration(failed_request_status_codes=codes),
            FastApiIntegration(failed_request_status_codes=codes),
            SqlalchemyIntegration(),
        ]
    return [*base, SqlalchemyIntegration(), HttpxIntegration()]


def init(
    service: Service,
    *,
    queue: str | None = None,
    settings: SentrySettings | None = None,
    transport: sentry_sdk.Transport | None = None,
) -> bool:
    """Set up Sentry for this process if it has a DSN. Returns whether it did. `transport` is
    for tests only (a fake that keeps envelopes in memory)."""
    settings = settings if settings is not None else load_settings()
    dsn = settings.dsn(service)
    if dsn is None:
        log.info("error reporting off: no Sentry DSN", extra={"service": service})
        return False
    _budget.reset(settings.sentry_max_events_per_hour)
    _trace_budget.reset(settings.sentry_max_traces_per_hour)
    _trace_peers.clear()
    _trace_peers.update(settings.sentry_trace_peers)
    sentry_sdk.init(
        dsn=dsn,
        environment=settings.environment,
        release=settings.release,
        server_name=service,  # not the host name
        sample_rate=1.0,
        traces_sampler=traces_sampler(settings.sentry_traces_sample_rate),
        # An incoming trace (the web app's, to the API) is continued only when its baggage
        # names the same Sentry organisation as this DSN; any other starts a new trace.
        strict_trace_continuation=True,
        trace_propagation_targets=[],
        data_collection=data_collection(),
        default_integrations=False,
        auto_enabling_integrations=False,
        integrations=integrations(service),
        in_app_include=["intake_api"],
        attach_stacktrace=False,
        auto_session_tracking=False,
        before_send=_before_send,
        before_send_span=_before_send_span,
        before_breadcrumb=_before_breadcrumb,
        transport=transport,
    )
    scope = sentry_sdk.get_global_scope()
    scope.set_tag("service", service)
    scope.set_attribute("service", service)
    if queue is not None:
        scope.set_tag("queue", queue)
        scope.set_attribute("queue", queue)
    log.info(
        "error reporting on",
        extra={
            "service": service,
            "environment": settings.environment,
            "release": settings.release,
            "traces_sample_rate": settings.sentry_traces_sample_rate,
        },
    )
    return True


def enabled() -> bool:
    return sentry_sdk.is_initialized()


# -- the hooks the SDK calls ------------------------------------------------------------------


class _Budget:
    """At most `limit` items (error events, or traces) per clock hour from this process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.limit = 0
        self._hour = -1
        self._sent = 0

    def reset(self, limit: int) -> None:
        with self._lock:
            self.limit, self._hour, self._sent = limit, -1, 0

    def _roll(self, now: float | None) -> None:
        hour = int((time.time() if now is None else now) // 3600)
        if hour != self._hour:
            self._hour, self._sent = hour, 0

    def take(self, now: float | None = None) -> bool:
        with self._lock:
            self._roll(now)
            if self._sent >= self.limit:
                return False
            self._sent += 1
            return True

    def spent(self, now: float | None = None) -> bool:
        """Whether this clock hour's items are used up (takes none)."""
        with self._lock:
            self._roll(now)
            return self._sent >= self.limit


_budget = _Budget()
# Traces: counted as their segment span is sent (the sampler can't know its own decision), so
# the traces running when the cap is reached still finish.
_trace_budget = _Budget()

# Event types sent at all. sentry-sdk 3 sends traces as spans (`_before_send_span`), never as
# transaction events; any other type would bypass the span scrubber, so it is dropped.
_EVENT_TYPES: Final = frozenset({None, "error", "default"})


def _before_send(event: "Event", hint: "Hint") -> "Event | None":
    try:
        clean = scrub_event(cast(dict[str, Any], event), logs.current())
    except Exception:
        log.warning("Sentry event not sent: scrubbing failed")
        return None
    if clean.get("type") not in _EVENT_TYPES:
        return None
    if not _budget.take():
        log.warning("Sentry event not sent: hourly cap reached")
        return None
    return cast("Event", clean)


def _before_send_span(span: "SpanJSON", hint: "Hint") -> "SpanJSON":
    raw = cast(dict[str, Any], span)
    if raw.get("is_segment") is True:
        _trace_budget.take()
    try:
        return cast("SpanJSON", scrub_span(raw))
    except Exception:
        # The SDK can't drop a span, and keeps the original if this raises: cut it to nothing.
        return cast("SpanJSON", {**raw, "name": NOT_SENT, "attributes": {}})


def _before_breadcrumb(crumb: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any] | None:
    try:
        return scrub_breadcrumb(crumb)
    except Exception:
        return None


# -- the scrubbers ----------------------------------------------------------------------------


def _home_markers() -> tuple[str, ...]:
    home = str(Path.home())
    return (home, home.replace("\\", "/"), home.replace("\\", "\\\\")) if home else ()


_HOMES: Final = _home_markers()


# A private network address in free text (a span name, `server.address`, `url.full`): the GPU
# machine's tailnet address (100.64.0.0/10, or Tailscale's fd7a:115c:a1e0::/48) or a LAN one
# (RFC 1918, link-local). The Ollama probe and eval never record it, not even as a hash
# (ADR 0004, runbook ollama.md), so it does not go to Sentry either. Loopback and public
# addresses are kept.
PRIVATE_ADDRESS: Final = "[address]"
_IPV4: Final = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d{1,3}){3})(?!\.?\d|\w)")
_TAILSCALE_V6: Final = re.compile(r"\[?fd7a:115c:a1e0:[0-9a-f:]*\]?", re.IGNORECASE)
_PRIVATE_V4: Final = tuple(
    ipaddress.IPv4Network(n)
    for n in ("100.64.0.0/10", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16")
)


def _private_v4(match: re.Match[str]) -> str:
    try:
        address = ipaddress.IPv4Address(match.group(1))
    except ValueError:
        return match.group(0)
    return PRIVATE_ADDRESS if any(address in n for n in _PRIVATE_V4) else match.group(0)


def clean_text(text: str) -> str:
    """Secret shapes redacted (`logs.redact`), each URL cut to its scheme and host (`_URL`) and
    each bare path's query string cut (`_PATH_TAIL`), each private network address replaced
    (`PRIVATE_ADDRESS`), the home folder (a user name on Windows and macOS) replaced by `~`."""
    text = _PATH_TAIL.sub(r"\1\2", _URL.sub(r"\1://\2", logs.redact(text)))
    text = _TAILSCALE_V6.sub(PRIVATE_ADDRESS, _IPV4.sub(_private_v4, text))
    for home in _HOMES:
        if home in text:
            text = text.replace(home, "~")
    return text


def clean_name(name: str) -> str:
    """A span or segment name: `clean_text`, then each UUID or long number replaced by `{id}`."""
    return _NAME_IDS.sub("{id}", clean_text(name))


def clean_sql(sql: str) -> str:
    """SQL text with every literal (string, dollar-quoted string, number) and comment replaced,
    then `clean_text`: the statement's shape, never a value in it."""
    return clean_text(_SQL_VALUES.sub(_sql_placeholder, sql))


def _sql_placeholder(match: re.Match[str]) -> str:
    return next(
        (text for kind, text in _SQL_PLACEHOLDERS.items() if match.group(kind) is not None), "?"
    )


def _deep_clean(value: Any) -> Any:
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, Mapping):
        return {k: _deep_clean(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_deep_clean(v) for v in value]
    return value


def _keep(mapping: Any, keys: frozenset[str]) -> dict[str, Any]:
    return {k: v for k, v in mapping.items() if k in keys} if isinstance(mapping, Mapping) else {}


def _id_fields(context: Mapping[str, str]) -> dict[str, str]:
    return {name: context[name] for name in ID_FIELDS if context.get(name)}


def _frames(stacktrace: Any) -> dict[str, Any]:
    frames = stacktrace.get("frames", []) if isinstance(stacktrace, Mapping) else []
    return {"frames": [_keep(frame, _FRAME_KEYS) for frame in frames]}


def _with_stacktrace(item: Any, keys: frozenset[str]) -> dict[str, Any]:
    clean = _keep(item, keys)
    if "stacktrace" in clean:
        clean["stacktrace"] = _frames(clean["stacktrace"])
    return clean


def _values(container: Any) -> list[Any]:
    if isinstance(container, Mapping):
        values = container.get("values", [])
        return list(values) if isinstance(values, list) else []
    return list(container) if isinstance(container, list) else []


def scrub_attributes(attributes: Any) -> dict[str, Any]:
    """Span and breadcrumb attributes on the allowlist, every string through `clean_text`."""
    if not isinstance(attributes, Mapping):
        return {}
    kept: dict[str, Any] = {}
    for key, value in attributes.items():
        if not isinstance(key, str):
            continue
        allowed = key in _ATTRIBUTES or (
            key.startswith(_ATTRIBUTE_PREFIXES) and not _ATTRIBUTE_DENIED.search(key)
        )
        if not allowed:
            continue
        kept[key] = _deep_clean(value)
    return kept


def scrub_event(event: Mapping[str, Any], context: Mapping[str, str]) -> dict[str, Any]:
    """The event as it may leave the process. `context` is `logs.current()` at capture time;
    its IDs become tags (tags set on the scope earlier win)."""
    clean = _keep(event, _EVENT_KEYS)
    tags = {k: v for k, v in _keep_any(clean.get("tags")).items() if isinstance(k, str)}
    clean["tags"] = {**_id_fields(context), **tags}
    if "request" in clean:
        request = _keep(clean["request"], _REQUEST_KEYS)
        headers = request.get("headers")
        request["headers"] = {
            k: v
            for k, v in (headers.items() if isinstance(headers, Mapping) else [])
            if isinstance(k, str) and k.lower() in HEADER_ALLOWLIST
        }
        clean["request"] = request
    if "exception" in clean:
        exceptions = []
        for item in _values(clean["exception"]):
            exc = _with_stacktrace(item, _EXCEPTION_KEYS)
            if "mechanism" in exc:
                exc["mechanism"] = _keep(exc["mechanism"], _MECHANISM_KEYS)
            exc["value"] = NOT_SENT  # messages can quote document text or extracted values
            exceptions.append(exc)
        clean["exception"] = {"values": exceptions}
    if "threads" in clean:
        clean["threads"] = {
            "values": [_with_stacktrace(t, _THREAD_KEYS) for t in _values(clean["threads"])]
        }
    if "contexts" in clean:
        contexts = _keep_any(clean["contexts"])
        clean["contexts"] = {
            name: _keep(contexts[name], keys)
            for name, keys in _CONTEXTS.items()
            if name in contexts
        }
    if "breadcrumbs" in clean:
        crumbs = [scrub_breadcrumb(b) for b in _values(clean["breadcrumbs"])]
        clean["breadcrumbs"] = {"values": [b for b in crumbs if b is not None]}
    if "logentry" in clean:
        # The template only: its arguments are values.
        entry = _keep_any(clean["logentry"])
        clean["logentry"] = {"message": str(entry.get("message", ""))}
    if isinstance(clean.get("message"), Mapping):
        clean["message"] = str(clean["message"].get("message", ""))
    cleaned: dict[str, Any] = _deep_clean(clean)
    return cleaned


def _keep_any(value: Any) -> dict[Any, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def scrub_span(span: Mapping[str, Any]) -> dict[str, Any]:
    """The span as it may leave the process (sentry-sdk keeps only its name and attributes from
    what this returns). Attributes on the allowlist; a query's SQL with its literals replaced;
    a name with IDs replaced, or `UNROUTED` when it is a request's own path."""
    clean = _keep(span, _SPAN_KEYS)
    raw = span.get("attributes")
    attributes = scrub_attributes(raw)
    name = str(span.get("name", ""))
    if attributes.get("sentry.op") == "db":
        clean["name"] = clean_sql(name)
        query = raw.get("db.query.text") if isinstance(raw, Mapping) else None
        if isinstance(query, str):
            attributes["db.query.text"] = clean_sql(query)
        else:
            attributes.pop("db.query.text", None)
    else:
        attributes.pop("db.query.text", None)
        clean["name"] = clean_name(name)
    if attributes.get("sentry.segment.name.source") in _RAW_NAME_SOURCES:
        clean["name"] = UNROUTED
        attributes["sentry.segment.name"] = UNROUTED
    elif "sentry.segment.name" in attributes:
        attributes["sentry.segment.name"] = clean_name(str(attributes["sentry.segment.name"]))
    clean["attributes"] = attributes
    return clean


def scrub_breadcrumb(crumb: Mapping[str, Any]) -> dict[str, Any] | None:
    clean = _keep(crumb, _BREADCRUMB_KEYS)
    if "message" in clean and clean.get("category") == "query":
        clean["message"] = clean_sql(str(clean["message"]))
    elif "message" in clean:
        clean["message"] = clean_text(str(clean["message"]))
    if "data" in clean:
        clean["data"] = scrub_attributes(clean["data"])
    cleaned: dict[str, Any] = _deep_clean(clean)
    return cleaned


# -- the API's request IDs on its events and spans --------------------------------------------


def tag_ids(context: Mapping[str, str]) -> None:
    """The context's IDs as tags (errors) and attributes (spans) on the isolation scope."""
    fields = _id_fields(context)
    if fields:
        scope = sentry_sdk.get_isolation_scope()
        scope.set_tags(fields)
        scope.set_attributes(dict(fields))


class SentryContext:
    """ASGI middleware, inside `logs.RequestContext`: once the request is routed and handled
    (or has failed), puts its `request_id` and route `document_id` on the request's Sentry
    scope, so an error captured outside the log context (the SDK's outermost wrapper) and the
    request's span carry them. Does nothing while Sentry is off."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not enabled():
            await self.app(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)
        finally:
            tag_ids(logs.current())


# Incoming trace context, as sentry-sdk reads it (its own `sentry-trace` and `baggage`, and the
# W3C `traceparent` and `tracestate`): followed only from `sentry_trace_peers` (follow-up 236).
TRACE_HEADERS: Final = frozenset({b"sentry-trace", b"baggage", b"traceparent", b"tracestate"})
_trace_peers: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()


def _plain(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _trusted_peer(scope: Scope) -> bool:
    client = scope.get("client")
    if not client:
        return False
    try:
        address = ipaddress.ip_address(str(client[0]))
    except ValueError:  # a Unix socket's path, or no address at all
        return False
    return _plain(address) in _trace_peers


def gate_trace_headers(scope: Scope) -> Scope:
    """The request's scope without its trace headers unless it comes from a trusted peer
    (`sentry_trace_peers`; follow-up 236). Without them Sentry starts the request a new trace
    and draws its own sample: the sampler already ignores an incoming `sampled` flag, and this
    takes away the `sentry-sample_rand` in incoming baggage too, so a client can't have its
    requests always sampled and spend the hourly trace cap. Applied outside Sentry's own ASGI
    wrapper (`app.IntakeApp`). A no-op while Sentry is off, for other scope types and for a
    request with no trace header."""
    if scope["type"] != "http" or not enabled() or _trusted_peer(scope):
        return scope
    headers = scope.get("headers") or []
    kept = [(name, value) for name, value in headers if name.lower() not in TRACE_HEADERS]
    if len(kept) == len(headers):
        return scope
    return {**scope, "headers": kept}


# -- workers ----------------------------------------------------------------------------------


@dataclass
class _StageTrace:
    span: Any  # a sentry_sdk Span, or its no-op stand-in when the job isn't sampled
    outcome: str | None = None


_STAGE_TRACE: ContextVar[_StageTrace | None] = ContextVar("intake_stage_trace", default=None)

# What a stage job's span says when the job raised (follow-up 235): `retrying` or `dead` when
# the runner recorded the failure so (`worker.ReportingStageRunner`), `failed` for anything else
# that raised (an error before a stage run existed, or while recording one).
RETRYING: Final = "retrying"
DEAD: Final = "dead"
FAILED: Final = "failed"


@contextmanager
def stage_span(stage: str, document_id: UUID, attempt: int) -> Iterator[None]:
    """A stage job as its own trace: a fresh scope, a new trace and one segment span, named
    after the stage, with `stage`, `attempt` (the queue's, from 1), the `document_id` (an ID,
    as on error events; never the tenant) and, at its end, `outcome`: the runner's `Outcome`,
    `retrying` or `dead` as it recorded a failure (`worker.ReportingStageRunner`, through
    `note_stage_outcome`), or `failed` when the job raised anything else."""
    if not enabled():
        yield
        return
    with sentry_sdk.isolation_scope():
        sentry_sdk.new_trace()
        with sentry_sdk.start_span(
            name=stage,
            attributes={
                "sentry.op": "queue.process",
                "sentry.segment.name.source": "task",
                "stage": stage,
                "attempt": attempt,
                "document_id": str(document_id),
                "messaging.destination.name": stage,
            },
            parent_span=None,
        ) as span:
            trace = _StageTrace(span)
            token = _STAGE_TRACE.set(trace)
            try:
                yield
            except BaseException:
                if trace.outcome is None:
                    note_stage_outcome(FAILED)
                raise
            finally:
                _STAGE_TRACE.reset(token)


def note_stage_outcome(outcome: str) -> None:
    """Put the job's outcome, and its `job_id` and `run_id` from the log context, on the stage
    job's span (`stage_span`). Does nothing outside one, or while Sentry is off."""
    trace = _STAGE_TRACE.get()
    if trace is None:
        return
    trace.outcome = str(outcome)
    trace.span.set_attribute("outcome", trace.outcome)
    ids = {k: v for k, v in _id_fields(logs.current()).items() if k in ("job_id", "run_id")}
    if ids:
        trace.span.set_attributes(ids)


@contextmanager
def model_span(provider: str, kind: str, model: str) -> Iterator[None]:
    """One model call, as a child span of the stage job that makes it: op `gen_ai.chat`, the
    configured provider's name and kind and the pinned model as attributes; its duration is the
    call's latency. Nothing of the request or the reply (prompt, images, schema, output) is
    put on it; the HTTP call below it is a span of its own, named after the host. Outside a
    sampled trace (the eval harness) it is a no-op span, never sent."""
    if not enabled():
        yield
        return
    with sentry_sdk.start_span(
        name=f"chat {model}",
        attributes={
            "sentry.op": "gen_ai.chat",
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": kind,
            "gen_ai.request.model": model,
            "provider": provider,
        },
    ):
        yield


# The object-store operations a span may name (`store_span`): a fixed set, so no caller's text
# becomes a span name.
STORE_OPERATIONS: Final = frozenset({"put", "get", "stream", "head", "head bucket"})


@contextmanager
def store_span(operation: str, bucket: str) -> Iterator[None]:
    """One object-store call (follow-up 234), as a child span of the request or stage job that
    makes it: op `http.client`, named `{operation} {bucket}` (`get uploads`), with the
    operation and bucket as attributes. Never the object key: it holds the tenant ID and the
    file's hash. aiobotocore's own HTTP calls are not traced (no integration for them), so
    this span is all a trace shows of the store. Outside a sampled trace it is a no-op span.
    An operation outside `STORE_OPERATIONS` is refused whether Sentry is on or off."""
    if operation not in STORE_OPERATIONS:
        raise ValueError(f"unknown object-store operation: {operation!r}")
    if not enabled():
        yield
        return
    with sentry_sdk.start_span(
        name=f"{operation} {bucket}",
        attributes={
            "sentry.op": "http.client",
            "store.operation": operation,
            "store.bucket": bucket,
        },
    ):
        yield


def capture_dead(exc: BaseException, tags: Mapping[str, str] | None = None) -> None:
    """Report a stage that has just gone dead: once per dead transition (the caller's rule).
    The IDs come from the stage job's log context. `tags` adds the caller's own (counts and
    names only, never document data), as the maintenance pass's expired-revoke count."""
    if not enabled():
        return
    note_stage_outcome(DEAD)
    with sentry_sdk.new_scope() as scope:
        scope.set_tag("outcome", DEAD)
        scope.set_tags(_id_fields(logs.current()))
        if tags:
            scope.set_tags(dict(tags))
        sentry_sdk.capture_exception(exc)


def capture_task_failure(exc: BaseException, task: str) -> None:
    """Report a maintenance task's step that failed and was left for the next pass (follow-up
    151). The IDs come from the log context; the message is dropped as for every event."""
    if not enabled():
        return
    with sentry_sdk.new_scope() as scope:
        scope.set_tag("outcome", "task_failed")
        scope.set_tag("task", task)
        scope.set_tags(_id_fields(logs.current()))
        sentry_sdk.capture_exception(exc)


def reset_for_tests() -> None:
    """Back to no client and no global tags (tests that called `init` with a fake transport)."""
    client = sentry_sdk.get_client()
    if client.is_active():
        client.close()
    scope = sentry_sdk.get_global_scope()
    scope.set_client(None)
    scope.clear()
