"""The deliver stage (6.1; ADR 0018): an accepted document's receipt to every enabled webhook
endpoint of its tenant, signed to the Standard Webhooks spec.

- The deliver job, enqueued in the same commit that accepted the document, is the outbox entry.
  The first run writes one `deliveries` row per enabled endpoint (the endpoint set is then
  fixed) with the exact body every attempt sends.
- Each run sends every row not yet delivered, one at a time, with no transaction open across
  a request. Delivered rows are never sent again; `webhook-id` is the same for every attempt
  and endpoint, so receivers can deduplicate the at-least-once deliveries.
- Failures follow ADR 0015: timeouts, connection errors, 408, 429 and 5xx are transient and
  the queue retries the stage with backoff and jitter; a redirect, another 4xx or a refused
  URL is permanent, and so is any other error in an attempt. When the stage will not retry
  (also when it is cut off on its last attempt), every undelivered row becomes `dead`.
- A run stops sending before `RUN_DEADLINE_S`, under the runner's own timeout, so it ends by
  itself and records what it did; the rows it did not reach wait for the next run.
- Every attempt checks the URL against SSRF (`check_url`, `address_allowed`) and connects only
  to addresses it checked (the next one on a connect error), never to a second DNS answer.
- Logs carry IDs, status codes and error classes only: never a URL, a secret or a body.
"""

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import logging
import re
import secrets
import socket
import time
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Any, Final, Self
from urllib.parse import urlsplit
from uuid import UUID, uuid5

import httpx
from pydantic import Field, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api import __version__
from intake_api.queue import PermanentError, RetryPolicy
from intake_api.review import reviewed_receipt
from intake_api.schema import (
    deliveries,
    documents,
    extraction_runs,
    review_tasks,
    stage_runs,
    validation_results,
    webhook_endpoints,
    webhook_secrets,
)
from intake_api.stages import Document, StageJob, StageResult
from intake_api.tenancy import tenant_session
from intake_schemas import events
from intake_schemas.receipt import SCHEMA_VERSION, Receipt

# httpx logs every request's URL at INFO, and a webhook URL can carry a token (ADR 0018):
# `intake_api.logs.configure` quiets it in every worker process.
log = logging.getLogger(__name__)

EVENT_TYPE: Final = events.EVENT_TYPE
SECRET_PREFIX: Final = "whsec_"  # noqa: S105 (a prefix, not a secret)
MAX_URL_LENGTH: Final = 2048
# At most this many enabled endpoints per tenant: one run is then at most this many attempts of
# `ATTEMPT_DEADLINE_S` each, inside the stage's 300 s timeout. First values, not measured.
MAX_ENDPOINTS: Final = 10
ATTEMPT_DEADLINE_S: Final = 15.0
# A run starts no attempt that could end after this, so it finishes, records and buries by
# itself well inside `StageRunner.timeout_s` (300 s) rather than being cut off by it.
RUN_DEADLINE_S: Final = 240.0
# The bound on a database write made while the run is being cut off.
CLEANUP_S: Final = 10.0
# Fixed, so an event's ID is the same on every run (ADR 0018).
_EVENT_NAMESPACE: Final = UUID("6f1f3b1e-2c55-4c1e-9a52-1d0c2f6a8e01")


class WebhookSettings(BaseSettings):
    """Delivery settings, read by the deliver worker and the API's endpoint checks."""

    model_config = SettingsConfigDict(env_prefix="INTAKE_WEBHOOK_", extra="ignore")

    # Local development only: plain http to a loopback receiver. Off by default.
    allow_loopback: bool = False
    # With loopback allowed, the only loopback ports an endpoint may use, comma-separated (empty:
    # none). Required then, so the API's own port is never a valid endpoint by default.
    loopback_ports: Annotated[frozenset[int] | None, NoDecode] = None
    timeout_s: float = Field(default=10.0, gt=0, le=ATTEMPT_DEADLINE_S)

    @field_validator("loopback_ports", mode="before")
    @classmethod
    def _split_ports(cls, value: object) -> object:
        if isinstance(value, str):
            return frozenset(int(p) for p in value.split(",") if p.strip())
        return value

    @field_validator("loopback_ports")
    @classmethod
    def _valid_ports(cls, value: frozenset[int] | None) -> frozenset[int] | None:
        if value is not None and any(not 0 < p < 65536 for p in value):
            raise ValueError("ports must be in 1-65535")
        return value

    @model_validator(mode="after")
    def _ports_listed(self) -> Self:
        if self.allow_loopback and self.loopback_ports is None:
            raise ValueError(
                "INTAKE_WEBHOOK_LOOPBACK_PORTS is required when INTAKE_WEBHOOK_ALLOW_LOOPBACK is"
                " on (comma-separated; empty allows no loopback port)"
            )
        return self

    @property
    def allowed_loopback_ports(self) -> frozenset[int]:
        """The loopback ports endpoints may use: none unless loopback is allowed."""
        return (self.loopback_ports or frozenset()) if self.allow_loopback else frozenset()


# -- signing (Standard Webhooks) --------------------------------------------------------------


def new_secret() -> str:
    """A signing secret: `whsec_` and 32 random bytes in base64."""
    return SECRET_PREFIX + base64.b64encode(secrets.token_bytes(32)).decode("ascii")


def sign(secret: str, msg_id: str, timestamp: int, body: bytes) -> str:
    """The `webhook-signature` value: `v1,` and the base64 HMAC-SHA256 of `id.timestamp.body`
    under the secret's decoded bytes."""
    if not secret.startswith(SECRET_PREFIX):
        raise ValueError("not a webhook secret")
    key = base64.b64decode(secret.removeprefix(SECRET_PREFIX), validate=True)
    signed = f"{msg_id}.{timestamp}.".encode() + body
    digest = hmac.new(key, signed, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode("ascii")


def event_id(document_id: UUID, generation: int, event_type: str = EVENT_TYPE) -> str:
    """The `webhook-id` of one event: stable across runs, attempts and endpoints."""
    return "evt_" + uuid5(_EVENT_NAMESPACE, f"{event_type}:{document_id}:{generation}").hex


# -- SSRF checks ------------------------------------------------------------------------------


class UrlRefused(PermanentError):
    """An endpoint URL or address delivery will not connect to. The message is a fixed reason,
    never the URL."""


IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True)
class Target:
    scheme: str
    host: str  # ASCII (IDNA-encoded), lower case, without IPv6 brackets or a trailing dot
    port: int
    url: str  # the URL normalised: what the API stores and every attempt sends


# One DNS label (letters, digits, hyphens; underscores are tolerated). A last label like the
# second is refused: `inet_aton` reads it as an IPv4 address (`https://2130706433/`, `127.1`).
_DNS_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")
_NUMERIC_LABEL = re.compile(r"[0-9]+|0x[0-9a-f]*")


def check_url(url: str, *, allow_loopback: bool, loopback_ports: Collection[int] = ()) -> Target:
    """The URL's checks that need no DNS, made on the URL as httpx parses and sends it: https
    (http only to loopback, when allowed), no user-info, a port in 1-65535, a bounded length, no
    whitespace or control characters, and a host that is a DNS name (IDNA-encoded) or an IP
    literal that `address_allowed` takes. A loopback host (`localhost` or a loopback literal) must
    use one of `loopback_ports`."""
    if len(url) > MAX_URL_LENGTH:
        raise UrlRefused("URL too long")
    if any(ch.isspace() or not ch.isprintable() for ch in url):
        raise UrlRefused("URL has whitespace or control characters")
    try:
        parsed = httpx.URL(url)
        netloc = urlsplit(url).netloc
        host = parsed.raw_host.decode("ascii").lower().rstrip(".")
        port = parsed.port
    except Exception as exc:  # httpx.InvalidURL, an IDNA error, ValueError
        raise UrlRefused("URL does not parse") from exc
    scheme = parsed.scheme.lower()
    if scheme not in ("https", "http"):
        raise UrlRefused("scheme must be https")
    if not host:
        raise UrlRefused("URL has no host")
    if parsed.userinfo or "@" in netloc:
        raise UrlRefused("URL must not carry credentials")
    if port is not None and not 0 < port < 65536:
        raise UrlRefused("port not allowed")
    # `%` would also let an IPv6 literal carry a zone ID.
    literal = None if "%" in host else _ip_literal(host)
    if literal is None and not _is_dns_name(host):
        raise UrlRefused("host is not a DNS name")
    if literal is not None and not address_allowed(literal, allow_loopback=allow_loopback):
        raise UrlRefused("address not allowed")
    loopback = _is_loopback_host(host, literal) or (
        literal is not None and not address_allowed(literal, allow_loopback=False)
    )
    if scheme == "http" and not (allow_loopback and loopback):
        raise UrlRefused("scheme must be https")
    port = port or (443 if scheme == "https" else 80)
    if loopback and port not in loopback_ports:
        raise UrlRefused("loopback port not allowed")
    normalised = str(parsed.copy_with(scheme=scheme, host=host))
    if len(normalised) > MAX_URL_LENGTH:
        raise UrlRefused("URL too long")
    return Target(scheme, host, port, normalised)


def _is_dns_name(host: str) -> bool:
    labels = host.split(".")
    return (
        len(host) <= 253
        and all(_DNS_LABEL.fullmatch(label) for label in labels)
        and not _NUMERIC_LABEL.fullmatch(labels[-1])
    )


# IPv6 forms that carry an IPv4 address in their last 32 bits: NAT64 (RFC 6052), IPv4-compatible
# (deprecated) and IPv4-translated (RFC 2765); IPv4-mapped is `IPv6Address.ipv4_mapped`.
_EMBEDS_IPV4: Final = tuple(
    ipaddress.IPv6Network(n) for n in ("64:ff9b::/96", "::/96", "::ffff:0:0:0/96")
)
# Refused whatever they carry: local-use NAT64 (RFC 8215), 6to4 and Teredo.
_REFUSED_IPV6: Final = tuple(
    ipaddress.IPv6Network(n) for n in ("64:ff9b:1::/48", "2002::/16", "2001::/32")
)


def address_allowed(address: IPAddress, *, allow_loopback: bool) -> bool:
    """Only global unicast addresses: no private, loopback (unless allowed), link-local (cloud
    metadata), shared (CGNAT, Tailscale), multicast, reserved or unspecified ones, and the same
    for an IPv4 address carried in an IPv6 one (mapped, NAT64, compatible, translated)."""
    if isinstance(address, ipaddress.IPv6Address):
        if any(address in net for net in _REFUSED_IPV6):
            return False
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        elif not (address.is_loopback or address.is_unspecified) and any(
            address in net for net in _EMBEDS_IPV4
        ):
            address = ipaddress.IPv4Address(int(address) & 0xFFFF_FFFF)
    if address.is_loopback:
        return allow_loopback
    return address.is_global and not address.is_multicast


def _ip_literal(host: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _is_loopback_host(host: str, literal: IPAddress | None) -> bool:
    return host == "localhost" if literal is None else literal.is_loopback


Resolver = Callable[[str, int], Awaitable[list[str]]]


async def resolve(host: str, port: int) -> list[str]:
    """Every address the host resolves to (a literal resolves to itself)."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


# -- sending ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class SendResult:
    delivered: bool
    permanent: bool = False
    status_code: int | None = None
    error_class: str | None = None


def new_client(settings: WebhookSettings) -> httpx.AsyncClient:
    """The delivery HTTP client: no redirects, no proxies or credentials from the environment,
    timeouts on every phase, and no kept-alive connections: the pool is keyed by the pinned IP,
    so a TLS connection made for one hostname must never carry another's request (ADR 0018)."""
    return httpx.AsyncClient(
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(settings.timeout_s, connect=min(5.0, settings.timeout_s)),
        limits=httpx.Limits(max_keepalive_connections=0),
    )


@dataclass(frozen=True)
class WebhookSender:
    client: httpx.AsyncClient
    allow_loopback: bool = False
    # The loopback ports endpoints may use when loopback is allowed (`WebhookSettings`).
    loopback_ports: frozenset[int] = frozenset()
    resolver: Resolver = resolve
    deadline_s: float = ATTEMPT_DEADLINE_S
    clock: Callable[[], float] = time.time

    async def send(self, url: str, secret: str, msg_id: str, body: bytes) -> SendResult:
        try:
            async with asyncio.timeout(self.deadline_s):
                return await self._send(url, secret, msg_id, body)
        except UrlRefused:
            return SendResult(False, permanent=True, error_class="UrlRefused")
        except (TimeoutError, httpx.TimeoutException):
            return SendResult(False, error_class="Timeout")
        except socket.gaierror:
            return SendResult(False, error_class="DnsError")
        except httpx.TransportError as exc:
            return SendResult(False, error_class=type(exc).__name__)
        except Exception as exc:
            # Anything else is a bug or a URL this module failed to refuse: retrying won't help,
            # and the other endpoints must still be attempted.
            return SendResult(False, permanent=True, error_class=type(exc).__name__)

    async def _send(self, url: str, secret: str, msg_id: str, body: bytes) -> SendResult:
        target = check_url(
            url, allow_loopback=self.allow_loopback, loopback_ports=self.loopback_ports
        )
        addresses = await self.resolver(target.host, target.port)
        parsed = [_ip_literal(a.split("%", 1)[0]) for a in addresses]
        checked = [a for a in parsed if a is not None]
        if (
            not checked
            or len(checked) != len(parsed)
            or any(not address_allowed(a, allow_loopback=self.allow_loopback) for a in checked)
        ):
            # One refused address refuses the URL: a DNS answer can mix public and private ones.
            raise UrlRefused("address not allowed")
        if target.port not in self.loopback_ports and any(
            not address_allowed(a, allow_loopback=False) for a in checked
        ):
            # A name that resolves to loopback gets the same port list as a loopback literal.
            raise UrlRefused("loopback port not allowed")
        timestamp = int(self.clock())
        default_port = 443 if target.scheme == "https" else 80
        host_header = target.host if ":" not in target.host else f"[{target.host}]"
        if target.port != default_port:
            host_header += f":{target.port}"
        headers = {
            # Connect to a checked address; the Host header and SNI keep the name, so TLS still
            # verifies the certificate against it.
            "host": host_header,
            "content-type": "application/json",
            "user-agent": f"Intake-Webhooks/{__version__}",
            "webhook-id": msg_id,
            "webhook-timestamp": str(timestamp),
            "webhook-signature": sign(secret, msg_id, timestamp, body),
        }
        extensions = {"sni_hostname": target.host} if target.scheme == "https" else {}
        unreachable: httpx.TransportError | None = None
        # Each checked address in turn, all under the one attempt deadline. Only a failed connect
        # moves on: nothing was sent yet, so the next address can't make a duplicate.
        for address in checked:
            request = self.client.build_request(
                "POST",
                httpx.URL(target.url).copy_with(host=str(address)),
                content=body,
                headers=headers,
                extensions=extensions,
            )
            try:
                response = await self.client.send(request, stream=True)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                unreachable = exc
                continue
            # The body is never read: only the status code is kept.
            await response.aclose()
            return classify(response.status_code)
        if unreachable is None:  # `checked` is never empty here
            raise UrlRefused("address not allowed")
        raise unreachable


def classify(status_code: int) -> SendResult:
    if 200 <= status_code < 300:
        return SendResult(True, status_code=status_code)
    if 300 <= status_code < 400:
        return SendResult(False, permanent=True, status_code=status_code, error_class="Redirect")
    transient = status_code in (408, 429) or status_code >= 500
    return SendResult(
        False, permanent=not transient, status_code=status_code, error_class="HttpStatus"
    )


# -- the stage --------------------------------------------------------------------------------


class DeliveryFailed(Exception):
    """Some endpoint failed transiently: the queue retries the stage (ADR 0015)."""


@dataclass(frozen=True)
class _Pending:
    id: UUID
    endpoint_id: UUID
    event_id: str
    body: str
    enabled: bool
    url: str
    secret: str


@dataclass(frozen=True)
class DeliverStage:
    """The deliver stage's work function for `StageRunner("deliver", ...)`. `sessions` connect
    as `deliver`, the only role that can read webhook secrets. `policy` must be the runner's,
    so the stage knows when the runner will not retry."""

    sessions: async_sessionmaker[AsyncSession]
    sender: WebhookSender
    policy: RetryPolicy = field(default_factory=RetryPolicy)
    run_deadline_s: float = RUN_DEADLINE_S

    async def __call__(self, job: StageJob) -> StageResult:
        doc = job.document
        attempt = max(job.job.attempt, job.run_attempt)
        try:
            failures = await self._send_pending(doc)
        except BaseException as error:
            # An unexpected error, or the run cut off (the runner's timeout, which it records as
            # a transient TimeoutError, or a shutdown): when the runner won't retry, the stage
            # goes dead and so must the rows. Burying early is harmless: any later run, such as
            # the stalled job's or a manual retry, sends dead rows again.
            if not self.policy.will_retry(error, attempt):
                await self._quietly(doc, "bury", self._bury(doc))
            raise
        if not failures:
            return StageResult("delivered")
        exc: Exception
        if any(f.permanent for f in failures):
            exc = PermanentError(f"{len(failures)} endpoint(s) refused the delivery")
        else:
            exc = DeliveryFailed(f"{len(failures)} endpoint(s) failed")
        if not self.policy.will_retry(exc, attempt):
            await self._bury(doc)
        raise exc

    async def _send_pending(self, doc: Document) -> list[SendResult]:
        """One attempt per row not yet delivered; the failures."""
        pending = await self._outbox(doc)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.run_deadline_s
        failures: list[SendResult] = []
        for i, row in enumerate(pending):
            ctx = {"document_id": str(doc.id), "endpoint_id": str(row.endpoint_id)}
            if not row.enabled:
                await self._record(doc, row.id, SendResult(False, error_class="EndpointDisabled"))
                log.info("delivery skipped: endpoint disabled", extra=ctx)
                continue
            if loop.time() + self.sender.deadline_s > deadline:
                # No room left for a whole attempt: stop cleanly, the rest go out next run.
                log.warning(
                    "delivery run out of time: %d row(s) left for the next run",
                    len(pending) - i,
                    extra={"document_id": str(doc.id)},
                )
                failures.append(SendResult(False, error_class="RunDeadline"))
                break
            try:
                result = await self.sender.send(
                    row.url, row.secret, row.event_id, row.body.encode()
                )
            except BaseException:
                # Cut off mid-attempt (`send` itself returns every Exception): it was an attempt.
                interrupted = SendResult(False, error_class="Interrupted")
                await self._quietly(doc, "record", self._record(doc, row.id, interrupted))
                raise
            await self._record(doc, row.id, result)
            log.info(
                "delivery attempt: %s (status %s, %s)",
                "delivered" if result.delivered else "failed",
                result.status_code,
                result.error_class or "ok",
                extra=ctx,
            )
            if not result.delivered:
                failures.append(result)
        return failures

    async def _quietly(self, doc: Document, what: str, write: Awaitable[None]) -> None:
        """A best-effort, bounded database write while another error is on its way out: it must
        neither hang nor replace that error."""
        try:
            async with asyncio.timeout(CLEANUP_S):
                await write
        except Exception as exc:
            log.warning(
                "delivery %s failed: %s",
                what,
                type(exc).__name__,
                extra={"document_id": str(doc.id)},
            )

    async def _outbox(self, doc: Document) -> list[_Pending]:
        """Write the event's rows on the first run, then return every row not yet delivered."""
        async with tenant_session(self.sessions, doc.tenant_id) as session, session.begin():
            mine = [deliveries.c.document_id == doc.id, deliveries.c.generation == doc.generation]
            existing = (
                await session.execute(select(func.count()).select_from(deliveries).where(*mine))
            ).scalar_one()
            if existing == 0:
                endpoints = list(
                    (
                        await session.execute(
                            select(webhook_endpoints.c.id)
                            .where(webhook_endpoints.c.enabled)
                            .order_by(webhook_endpoints.c.created_at, webhook_endpoints.c.id)
                        )
                    ).scalars()
                )
                if endpoints:
                    body = await _event_body(session, doc)
                    msg_id = event_id(doc.id, doc.generation)
                    await session.execute(
                        insert(deliveries)
                        .values(
                            [
                                {
                                    "tenant_id": doc.tenant_id,
                                    "document_id": doc.id,
                                    "generation": doc.generation,
                                    "endpoint_id": endpoint_id,
                                    "event_id": msg_id,
                                    "event_type": EVENT_TYPE,
                                    "body": body,
                                }
                                for endpoint_id in endpoints
                            ]
                        )
                        # A concurrent run (a stalled job run again) wrote them already.
                        .on_conflict_do_nothing(
                            index_elements=["document_id", "generation", "endpoint_id"]
                        )
                    )
                log.info(
                    "outbox written: %d endpoint(s)",
                    len(endpoints),
                    extra={"document_id": str(doc.id)},
                )
            rows = (
                await session.execute(
                    select(
                        deliveries.c.id,
                        deliveries.c.endpoint_id,
                        deliveries.c.event_id,
                        deliveries.c.body,
                        webhook_endpoints.c.enabled,
                        webhook_endpoints.c.url,
                        webhook_secrets.c.secret,
                    )
                    .join(webhook_endpoints, webhook_endpoints.c.id == deliveries.c.endpoint_id)
                    .join(
                        webhook_secrets, webhook_secrets.c.endpoint_id == deliveries.c.endpoint_id
                    )
                    .where(*mine, deliveries.c.status != "delivered")
                    .order_by(deliveries.c.created_at, deliveries.c.id)
                )
            ).all()
        return [_Pending(**r._asdict()) for r in rows]

    async def _record(self, doc: Document, delivery_id: UUID, result: SendResult) -> None:
        disabled = result.error_class == "EndpointDisabled"
        values: dict[str, Any] = {
            "status": "delivered" if result.delivered else ("dead" if disabled else "failed"),
            "last_error_class": result.error_class,
            "updated_at": func.now(),
        }
        if not disabled:  # a skip is not an attempt: the last attempt's result stays
            values |= {
                "attempts": deliveries.c.attempts + 1,
                "last_attempt_at": func.now(),
                "last_status_code": result.status_code,
            }
        if result.delivered:
            values["delivered_at"] = func.now()
        async with tenant_session(self.sessions, doc.tenant_id) as session, session.begin():
            # A concurrent run may have delivered it meanwhile: never undo that.
            await session.execute(
                update(deliveries)
                .where(deliveries.c.id == delivery_id, deliveries.c.status != "delivered")
                .values(**values)
            )

    async def _bury(self, doc: Document) -> None:
        """The stage goes dead: so does every row not delivered (the dead letter; a manual retry
        of the stage sends them again)."""
        async with tenant_session(self.sessions, doc.tenant_id) as session, session.begin():
            await session.execute(
                update(deliveries)
                .where(
                    deliveries.c.document_id == doc.id,
                    deliveries.c.generation == doc.generation,
                    deliveries.c.status.in_(["pending", "failed"]),
                )
                .values(status="dead", updated_at=func.now())
            )


async def _event_body(session: AsyncSession, doc: Document) -> str:
    """The event as every connector carries it (`intake_schemas.events.event_json`)."""
    return events.event_json(await build_event(session, doc))


async def build_event(session: AsyncSession, doc: Document) -> events.DocumentAcceptedEvent:
    """The output contract's event (`intake_schemas.events`, ADR 0026): the accepted receipt,
    its validation flags and its provenance, never document bytes, filename or text."""
    accepted = (
        await session.execute(
            select(
                validation_results.c.id.label("validation_result_id"),
                validation_results.c.decision,
                validation_results.c.rules_version,
                validation_results.c.verdict,
                extraction_runs.c.id.label("extraction_run_id"),
                extraction_runs.c.provider,
                extraction_runs.c.model_served,
                extraction_runs.c.input_mode,
                extraction_runs.c.schema_version,
                extraction_runs.c.pipeline_version,
                extraction_runs.c.output,
            )
            .join(extraction_runs, extraction_runs.c.id == validation_results.c.extraction_run_id)
            # Only a verdict whose validate run finished counts (as `intake_api.results`).
            .join(stage_runs, stage_runs.c.id == validation_results.c.stage_run_id)
            .where(
                validation_results.c.document_id == doc.id,
                validation_results.c.generation == doc.generation,
                stage_runs.c.stage == "validate",
                stage_runs.c.outcome == "succeeded",
            )
            .order_by(validation_results.c.created_at.desc())
            .limit(1)
        )
    ).one_or_none()
    if accepted is None:
        raise PermanentError("no validation result for the accepted generation")
    receipt: dict[str, Any] = accepted.output
    review: dict[str, Any] | None = None
    if accepted.decision != "accepted":
        # The rules sent it to review and a reviewer approved it: send the receipt as reviewed.
        # The approval must be of this verdict (validate writes the task in the verdict's run,
        # so it is live with it); the corrected receipt comes from the review module's reader.
        task_id: UUID | None = (
            await session.execute(
                select(review_tasks.c.id).where(
                    review_tasks.c.validation_result_id == accepted.validation_result_id,
                    review_tasks.c.status == "approved",
                )
            )
        ).scalar_one_or_none()
        if task_id is None:
            raise PermanentError("accepted document has neither an accepted verdict nor a review")
        try:
            # By document and generation: with this verdict's task approved, a second approved
            # task there raises, so another task's corrections are never sent.
            corrected = await reviewed_receipt(session, doc.id, doc.generation)
        except MultipleResultsFound as exc:
            raise PermanentError("more than one approved review for the generation") from exc
        if corrected is not None:
            receipt = corrected
        review = {"task_id": str(task_id), "corrected": corrected is not None}
    source = (
        await session.execute(select(documents.c.source).where(documents.c.id == doc.id))
    ).scalar_one()
    event = {
        "id": event_id(doc.id, doc.generation),
        "type": EVENT_TYPE,
        "version": events.CONTRACT_VERSION,
        "timestamp": datetime.now(UTC).isoformat(),
        "data": {
            "document_id": str(doc.id),
            "generation": doc.generation,
            "source": source,
            "sha256": doc.sha256,
            "content_type": doc.content_type,
            "receipt_schema_version": SCHEMA_VERSION,
            "receipt": _receipt_json(receipt),
            "validation": _flags(accepted.rules_version, accepted.decision, accepted.verdict),
            "provenance": {
                "source": "review" if review else "extraction",
                "review": review,
                "extraction_run_id": str(accepted.extraction_run_id),
                "provider": accepted.provider,
                "model_served": accepted.model_served,
                "input_mode": accepted.input_mode,
                "schema_version": accepted.schema_version,
                "pipeline_version": accepted.pipeline_version,
                "validation_result_id": str(accepted.validation_result_id),
                "rules_version": accepted.rules_version,
                "rules_decision": accepted.decision,
            },
        },
    }
    try:
        return events.DocumentAcceptedEvent.model_validate(event)
    except ValidationError as exc:
        count = exc.error_count()
        where = ", ".join(sorted({".".join(map(str, e["loc"][:2])) for e in exc.errors()}))
    # Locations only, raised after the `except` (as `_receipt_json`): never the input values.
    raise PermanentError(f"the event does not match the output contract: {count} errors ({where})")


def _flags(rules_version: str, decision: str, verdict: Any) -> dict[str, Any]:
    """The validation flags of the contract from a stored verdict (`rules.Verdict.as_json`):
    each field's state and each rule's status, never a rule's free-text detail."""
    stored: dict[str, Any] = verdict if isinstance(verdict, dict) else {}
    listed = stored.get("rules")
    rules: list[Any] = listed if isinstance(listed, list) else []
    fields = stored.get("fields")
    return {
        "rules_version": rules_version,
        "decision": decision,
        "fields": fields if isinstance(fields, dict) else {},
        "rules": [
            {"rule": r.get("rule"), "status": r.get("status"), "fields": r.get("fields") or []}
            for r in rules
            if isinstance(r, dict)
        ],
    }


def _receipt_json(receipt: dict[str, Any]) -> dict[str, Any]:
    try:
        return Receipt.model_validate(receipt).model_dump(mode="json")
    except ValidationError as exc:
        # Extract and review both stored it only after this same check: a schema change.
        count = exc.error_count()
        types = ", ".join(sorted({e["type"] for e in exc.errors(include_input=False)}))
    # Error types only, raised after the `except`, so nothing is chained, not even as context:
    # Pydantic's errors quote the input (receipt values), which the logged traceback would print.
    raise PermanentError(
        f"accepted receipt does not match the receipt schema: {count} errors ({types})"
    )
