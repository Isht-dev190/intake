"""The deliver stage and webhook endpoints (6.1; ADR 0018) against real Postgres and a local
HTTP receiver on 127.0.0.1. Documents reach `accepted` through the real parse, extract and
validate stages. Signatures are checked with a verifier written here from the Standard Webhooks
spec, not with the signer under test. Nothing leaves this machine: SSRF cases use a stub
resolver and a transport that fails the test if it is ever called."""

import asyncio
import base64
import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from uuid import UUID

import httpx
import psycopg
import pytest
from pydantic import ValidationError
from sqlalchemy import insert, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from intake_api import logs, worker
from intake_api.deliver import (
    MAX_ENDPOINTS,
    RUN_DEADLINE_S,
    DeliverStage,
    DeliveryFailed,
    Resolver,
    UrlRefused,
    WebhookSender,
    WebhookSettings,
    address_allowed,
    check_url,
    event_id,
    new_client,
    new_secret,
    sign,
)
from intake_api.queue import JobInfo, PermanentError
from intake_api.schema import webhook_endpoints, webhook_secrets
from intake_api.stages import Outcome, StageRunner
from intake_api.tenancy import tenant_session
from tests.conftest import (
    TENANT_A,
    TENANT_B,
    ClientFor,
    SessionsFor,
    api_settings,
    service_settings,
)
from tests.test_extract import ITEM, RECEIPT, extract_for, parsed  # noqa: F401 (fixtures)
from tests.test_parse import new_upload, runner_for  # noqa: F401 (fixtures)
from tests.test_queue import NO_WAIT, _doc, _jobs
from tests.test_validate import GROUNDED, Extracted, extracted, validator  # noqa: F401

pytestmark = pytest.mark.anyio


# -- a Standard Webhooks verifier, from the spec ----------------------------------------------


def verify(secret: str, headers: dict[str, str], body: bytes, tolerance_s: int = 300) -> bool:
    """Receiver-side check: the timestamp is recent and one `v1` signature is the base64
    HMAC-SHA256 of `{webhook-id}.{webhook-timestamp}.{body}` under the base64-decoded secret."""
    msg_id, timestamp = headers["webhook-id"], headers["webhook-timestamp"]
    if abs(time.time() - int(timestamp)) > tolerance_s:
        return False
    key = base64.b64decode(secret.split("_", 1)[1])
    signed = msg_id.encode() + b"." + timestamp.encode() + b"." + body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    offered = [p.split(",", 1) for p in headers["webhook-signature"].split(" ")]
    return any(v == "v1" and hmac.compare_digest(s, expected) for v, s in offered)


def test_signer_matches_the_spec_example() -> None:
    # The example from the Standard Webhooks reference tests (quoted from memory; the verifier
    # above, written independently, reproduces the same signature).
    secret = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"  # noqa: S105  gitleaks:allow (public test vector)
    msg_id, ts, body = "msg_p5jXN8AQM9LWM0D4loKWxJek", 1614265330, b'{"test": 2432232314}'
    expected = "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="
    assert sign(secret, msg_id, ts, body) == expected
    headers = {"webhook-id": msg_id, "webhook-timestamp": str(ts), "webhook-signature": expected}
    assert verify(secret, headers, body, tolerance_s=10**10)
    assert not verify(secret, headers, body + b" ", tolerance_s=10**10)


def test_new_secrets_are_32_random_bytes() -> None:
    a, b = new_secret(), new_secret()
    assert a != b
    assert a.startswith("whsec_")
    assert len(base64.b64decode(a.removeprefix("whsec_"))) == 32


# -- a local receiver -------------------------------------------------------------------------


@dataclass
class Received:
    path: str
    headers: dict[str, str]
    body: bytes


@dataclass
class Receiver:
    port: int
    received: list[Received] = field(default_factory=list)
    # Per path: the statuses to answer with, in order; the last one repeats. Default 200.
    script: dict[str, list[int]] = field(default_factory=dict)

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def hits(self, path: str) -> list[Received]:
        return [r for r in self.received if r.path == path]


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    state = Receiver(port=0)
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers.get("content-length", "0")))
            with lock:
                state.received.append(
                    Received(self.path, {k.lower(): v for k, v in self.headers.items()}, body)
                )
                statuses = state.script.get(self.path, [200])
                code = statuses.pop(0) if len(statuses) > 1 else statuses[0]
            self.send_response(code)
            if 300 <= code < 400:
                self.send_header("location", state.url("/redirected"))
            self.send_header("content-length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield state
    server.shutdown()
    server.server_close()


# -- fixtures ---------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _only_this_tests_endpoints(admin_sql: psycopg.Connection) -> None:
    """Tenants are shared across tests: endpoints another test left enabled are switched off."""
    admin_sql.execute(
        "UPDATE webhook_endpoints SET enabled = false, disabled_at = now() WHERE enabled"
    )


@pytest.fixture
def allow_loopback(monkeypatch: pytest.MonkeyPatch, receiver: Receiver) -> None:
    """The API allows plain http to loopback on the receiver's port and on port 9 only. Request
    it before `client`: the app reads these settings once, at startup (follow-up 94)."""
    monkeypatch.setenv("INTAKE_WEBHOOK_ALLOW_LOOPBACK", "true")
    monkeypatch.setenv("INTAKE_WEBHOOK_LOOPBACK_PORTS", f"9,{receiver.port}")


Accepted = Callable[[], Awaitable[UUID]]


@pytest.fixture
def accepted(extracted: Extracted, validator: StageRunner) -> Accepted:  # noqa: F811
    """A document through the real parse, extract and validate stages: at `accepted`."""

    async def make() -> UUID:
        doc_id = await extracted(GROUNDED)
        assert await validator.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
        return doc_id

    return make


Endpoint = tuple[UUID, str]  # id and secret


@pytest.fixture
def endpoint(sessions_for: SessionsFor) -> Callable[..., Awaitable[Endpoint]]:
    """An endpoint stored as the API stores one, for any tenant."""
    api = sessions_for("api")

    async def make(url: str, tenant: UUID = TENANT_A) -> Endpoint:
        secret = new_secret()
        async with tenant_session(api, tenant) as session, session.begin():
            endpoint_id: UUID = (
                await session.execute(
                    insert(webhook_endpoints)
                    .values(tenant_id=tenant, url=url)
                    .returning(webhook_endpoints.c.id)
                )
            ).scalar_one()
            await session.execute(
                insert(webhook_secrets).values(
                    endpoint_id=endpoint_id, tenant_id=tenant, secret=secret
                )
            )
        return endpoint_id, secret

    return make


@pytest.fixture
async def deliverer(sessions_for: SessionsFor, receiver: Receiver) -> AsyncIterator[StageRunner]:
    sessions = sessions_for("deliver")
    ports = frozenset({receiver.port})
    async with new_client(WebhookSettings(allow_loopback=True, loopback_ports=ports)) as client:
        sender = WebhookSender(client, allow_loopback=True, loopback_ports=ports)
        yield StageRunner("deliver", DeliverStage(sessions, sender, NO_WAIT), sessions, NO_WAIT)


async def _deliver(runner: StageRunner, doc_id: UUID, attempt: int = 1) -> Outcome:
    return await runner.run(JobInfo(None, attempt), TENANT_A, doc_id, 1)


def _deliveries(admin: psycopg.Connection, doc_id: UUID) -> dict[UUID, tuple[Any, ...]]:
    rows = admin.execute(
        "SELECT endpoint_id, status, attempts, last_status_code, last_error_class, event_id"
        " FROM deliveries WHERE document_id = %s",
        (doc_id,),
    ).fetchall()
    return {r[0]: tuple(r[1:]) for r in rows}


# -- delivery ---------------------------------------------------------------------------------


async def test_an_accepted_document_is_delivered_signed_to_every_enabled_endpoint(
    accepted: Accepted,
    endpoint: Callable[..., Awaitable[Endpoint]],
    deliverer: StageRunner,
    receiver: Receiver,
    admin_sql: psycopg.Connection,
    client: httpx.AsyncClient,
) -> None:
    doc_id = await accepted()
    # Validate's finishing commit queued the deliver job (the outbox entry).
    assert [j[0] for j in _jobs(admin_sql, doc_id)][-1] == "deliver"
    (one, one_secret), (two, two_secret) = (
        await endpoint(receiver.url("/one")),
        await endpoint(receiver.url("/two")),
    )
    assert await _deliver(deliverer, doc_id) is Outcome.SUCCEEDED

    assert _doc(admin_sql, doc_id) == ("delivered", "ok", None, 1)
    [a], [b] = receiver.hits("/one"), receiver.hits("/two")
    assert verify(one_secret, a.headers, a.body)
    assert verify(two_secret, b.headers, b.body)
    assert not verify(two_secret, a.headers, a.body)  # each endpoint has its own secret
    assert a.headers["webhook-id"] == b.headers["webhook-id"] == event_id(doc_id, 1)
    assert a.headers["content-type"] == "application/json"
    assert a.headers["host"] == f"127.0.0.1:{receiver.port}"
    assert a.body == b.body
    event = json.loads(a.body)
    assert event["type"] == "document.accepted"
    data = event["data"]
    assert data["document_id"] == str(doc_id) and data["generation"] == 1
    assert data["receipt"]["total"] == "4.50"
    assert data["provenance"]["source"] == "extraction"
    assert data["provenance"]["rules_decision"] == "accepted"
    # No document bytes, filename or parsed text.
    assert "filename" not in data and "CORNER CAFE" not in a.body.decode()
    assert _deliveries(admin_sql, doc_id) == {
        one: ("delivered", 1, 200, None, event_id(doc_id, 1)),
        two: ("delivered", 1, 200, None, event_id(doc_id, 1)),
    }

    log = (await client.get(f"/documents/{doc_id}/deliveries")).json()
    assert sorted((d["endpoint_id"], d["status"], d["attempts"]) for d in log) == sorted(
        [(str(one), "delivered", 1), (str(two), "delivered", 1)]
    )
    assert "body" not in log[0]


async def test_a_retry_after_a_500_resends_only_the_failed_endpoint(
    accepted: Accepted,
    endpoint: Callable[..., Awaitable[Endpoint]],
    deliverer: StageRunner,
    receiver: Receiver,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await accepted()
    (ok, _), (flaky, secret) = (
        await endpoint(receiver.url("/ok")),
        await endpoint(receiver.url("/flaky")),
    )
    receiver.script["/flaky"] = [500, 200]

    with pytest.raises(DeliveryFailed):
        await _deliver(deliverer, doc_id)
    assert _doc(admin_sql, doc_id) == ("accepted", "retrying", "deliver", 1)
    assert _deliveries(admin_sql, doc_id)[flaky][:4] == ("failed", 1, 500, "HttpStatus")

    assert await _deliver(deliverer, doc_id, attempt=2) is Outcome.SUCCEEDED
    assert _doc(admin_sql, doc_id) == ("delivered", "ok", None, 1)
    assert len(receiver.hits("/ok")) == 1  # delivered once, never re-sent
    first, second = receiver.hits("/flaky")
    assert first.headers["webhook-id"] == second.headers["webhook-id"]  # receivers can dedupe
    assert first.body == second.body
    assert verify(secret, second.headers, second.body)
    assert _deliveries(admin_sql, doc_id) == {
        ok: ("delivered", 1, 200, None, event_id(doc_id, 1)),
        flaky: ("delivered", 2, 200, None, event_id(doc_id, 1)),
    }


async def test_a_failing_endpoint_goes_dead_after_max_attempts_and_a_manual_retry_resends_it(
    accepted: Accepted,
    endpoint: Callable[..., Awaitable[Endpoint]],
    deliverer: StageRunner,
    receiver: Receiver,
    admin_sql: psycopg.Connection,
    client: httpx.AsyncClient,
) -> None:
    doc_id = await accepted()
    down, _ = await endpoint(receiver.url("/down"))
    receiver.script["/down"] = [503, 503, 503, 200]

    for attempt in range(1, NO_WAIT.max_attempts + 1):
        with pytest.raises(DeliveryFailed):
            await _deliver(deliverer, doc_id, attempt)
    assert _doc(admin_sql, doc_id) == ("accepted", "dead", "deliver", 1)
    assert _deliveries(admin_sql, doc_id)[down][:4] == ("dead", 3, 503, "HttpStatus")
    # A dead stage is skipped until an operator retries it.
    assert await _deliver(deliverer, doc_id, 4) is Outcome.SKIPPED
    assert len(receiver.hits("/down")) == 3

    # The runner was called directly, so the deliver job queued at accept is still waiting; a
    # worker would have ended it as failed. A retry with it waiting is a 409 (follow-up 22).
    waiting = await client.post(f"/documents/{doc_id}/retry", json={"generation": 1})
    assert waiting.status_code == 409, waiting.text
    admin_sql.execute(
        "UPDATE procrastinate_jobs SET status = 'failed'"
        " WHERE args->>'document_id' = %s AND status = 'todo'",
        (str(doc_id),),
    )
    retried = await client.post(f"/documents/{doc_id}/retry", json={"generation": 1})
    assert retried.status_code == 200, retried.text
    assert await _deliver(deliverer, doc_id, 1) is Outcome.SUCCEEDED
    assert _doc(admin_sql, doc_id) == ("delivered", "ok", None, 1)
    assert _deliveries(admin_sql, doc_id)[down][:3] == ("delivered", 4, 200)


async def test_a_redirect_is_not_followed_and_is_permanent(
    accepted: Accepted,
    endpoint: Callable[..., Awaitable[Endpoint]],
    deliverer: StageRunner,
    receiver: Receiver,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await accepted()
    moved, _ = await endpoint(receiver.url("/moved"))
    receiver.script["/moved"] = [302]

    with pytest.raises(PermanentError):
        await _deliver(deliverer, doc_id)
    assert receiver.hits("/redirected") == []
    assert _doc(admin_sql, doc_id) == ("accepted", "dead", "deliver", 1)
    assert _deliveries(admin_sql, doc_id)[moved][:4] == ("dead", 1, 302, "Redirect")


async def test_a_disabled_endpoint_is_skipped_and_does_not_block(
    accepted: Accepted,
    endpoint: Callable[..., Awaitable[Endpoint]],
    deliverer: StageRunner,
    receiver: Receiver,
    admin_sql: psycopg.Connection,
    client: httpx.AsyncClient,
) -> None:
    doc_id = await accepted()
    gone, _ = await endpoint(receiver.url("/gone"))
    receiver.script["/gone"] = [500]
    with pytest.raises(DeliveryFailed):
        await _deliver(deliverer, doc_id)

    assert (await client.post(f"/webhooks/{gone}/disable")).status_code == 200
    assert await _deliver(deliverer, doc_id, 2) is Outcome.SUCCEEDED
    assert len(receiver.hits("/gone")) == 1
    assert _deliveries(admin_sql, doc_id)[gone][:4] == ("dead", 1, 500, "EndpointDisabled")


async def test_with_no_endpoints_the_document_is_delivered_with_an_empty_log(
    accepted: Accepted, deliverer: StageRunner, admin_sql: psycopg.Connection
) -> None:
    doc_id = await accepted()
    assert await _deliver(deliverer, doc_id) is Outcome.SUCCEEDED
    assert _doc(admin_sql, doc_id) == ("delivered", "ok", None, 1)
    assert _deliveries(admin_sql, doc_id) == {}


async def test_another_tenants_endpoints_never_receive(
    accepted: Accepted,
    endpoint: Callable[..., Awaitable[Endpoint]],
    deliverer: StageRunner,
    receiver: Receiver,
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
) -> None:
    doc_id = await accepted()
    mine, _ = await endpoint(receiver.url("/a"))
    await endpoint(receiver.url("/b"), tenant=TENANT_B)
    assert await _deliver(deliverer, doc_id) is Outcome.SUCCEEDED

    assert len(receiver.hits("/a")) == 1
    assert receiver.hits("/b") == []
    assert list(_deliveries(admin_sql, doc_id)) == [mine]
    # As `deliver` under tenant A, tenant B's endpoints and secrets don't exist.
    async with tenant_session(sessions_for("deliver"), TENANT_A) as session:
        tenants = set(
            (await session.execute(text("SELECT tenant_id FROM webhook_secrets"))).scalars()
        )
    assert tenants <= {TENANT_A}


@pytest.mark.parametrize("edit", [True, False], ids=["corrected", "approved-as-is"])
async def test_a_review_approved_through_the_api_delivers_the_reviewed_receipt(
    edit: bool,
    extracted: Extracted,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    endpoint: Callable[..., Awaitable[Endpoint]],
    deliverer: StageRunner,
    receiver: Receiver,
    admin_sql: psycopg.Connection,
    client: httpx.AsyncClient,
) -> None:
    """Follow-up 75: needs_review, the review API's edit and approve, then the deliver stage. The
    signed body carries the reviewer's receipt (read through `review.reviewed_receipt`) and says
    so; approved without an edit, it carries the extraction's output."""
    doc_id = await extracted()  # the default parse text never prints the total: needs_review
    assert await validator.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    assert _doc(admin_sql, doc_id)[0] == "needs_review"
    row = admin_sql.execute(
        "SELECT id FROM review_tasks WHERE document_id = %s", (doc_id,)
    ).fetchone()
    assert row is not None
    task = row[0]
    if edit:
        edited = await client.post(
            f"/review/tasks/{task}/edit",
            json={
                "generation": 1,
                "reviewer": "tester",
                "edits": [{"path": "total", "value": "5.25"}],
            },
        )
        assert edited.status_code == 200, edited.text
    approved = await client.post(
        f"/review/tasks/{task}/approve", json={"generation": 1, "reviewer": "tester"}
    )
    assert approved.status_code == 200, approved.text
    # The approval's commit queued the deliver job.
    assert [j[0] for j in _jobs(admin_sql, doc_id)][-1] == "deliver"
    _, secret = await endpoint(receiver.url("/reviewed"))

    assert await _deliver(deliverer, doc_id) is Outcome.SUCCEEDED
    assert _doc(admin_sql, doc_id) == ("delivered", "ok", None, 1)
    [hit] = receiver.hits("/reviewed")
    assert verify(secret, hit.headers, hit.body)
    data = json.loads(hit.body)["data"]
    assert data["receipt"]["total"] == ("5.25" if edit else "4.50")
    provenance = data["provenance"]
    assert provenance["source"] == "review"
    assert provenance["review"] == {"task_id": str(task), "corrected": edit}
    assert provenance["rules_decision"] == "needs_review"
    assert "tester" not in hit.body.decode()  # reviewer names stay out of the payload


async def test_add_ons_corrected_in_review_are_what_is_delivered(
    extracted: Extracted,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    endpoint: Callable[..., Awaitable[Endpoint]],
    deliverer: StageRunner,
    receiver: Receiver,
    client: httpx.AsyncClient,
    admin_sql: psycopg.Connection,
) -> None:
    """Follow-up 974, with the edits the review form sends (`draft.ts`): an add-on's values
    corrected cell by cell, then a wrong one removed by the item's remaining list."""
    wrong = {"name": "FLAT WHITE", "quantity": "9", "price": "4.50"}
    misread = {"name": "0AT MILK", "quantity": None, "price": "5.00"}
    item = {**ITEM, "add_ons": [wrong, misread]}
    doc_id = await extracted(reply=json.dumps({**RECEIPT, "line_items": [item]}))
    assert await validator.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    row = admin_sql.execute(
        "SELECT id FROM review_tasks WHERE document_id = %s", (doc_id,)
    ).fetchone()
    assert row is not None
    right = {"name": "OAT MILK", "quantity": "1", "price": "0.50"}
    cells = [{"path": f"line_items/0/add_ons/1/{k}", "value": v} for k, v in right.items()]
    for edits in (cells, [{"path": "line_items/0/add_ons", "value": [right]}]):
        body = {"generation": 1, "reviewer": "tester", "edits": edits}
        edited = await client.post(f"/review/tasks/{row[0]}/edit", json=body)
        assert edited.status_code == 200, edited.text
    approved = await client.post(
        f"/review/tasks/{row[0]}/approve", json={"generation": 1, "reviewer": "tester"}
    )
    assert approved.status_code == 200, approved.text
    await endpoint(receiver.url("/add-ons"))
    assert await _deliver(deliverer, doc_id) is Outcome.SUCCEEDED
    [hit] = receiver.hits("/add-ons")
    data = json.loads(hit.body)["data"]
    assert data["receipt"]["line_items"] == [{**item, "add_ons": [right]}]
    assert data["provenance"]["review"]["corrected"] is True
    for gone in ("0AT MILK", '"9"', "5.00"):  # what the reviewer corrected or removed
        assert gone not in hit.body.decode()


# -- SSRF -------------------------------------------------------------------------------------


def _never_called(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"a refused URL was requested: {request.url}")


def _resolver(answers: dict[str, list[str]]) -> Callable[[str, int], Awaitable[list[str]]]:
    async def resolve(host: str, port: int) -> list[str]:
        return answers.get(host, [host])

    return resolve


DNS = {
    "internal.example": ["192.168.1.5"],
    "mixed.example": ["93.184.216.34", "10.0.0.7"],
    "tailnet.example": ["100.100.1.1"],
    "rebind.example": ["127.0.0.1"],
    "nat64.example": ["64:ff9b::a9fe:a9fe"],
}
# Stub answers for the tests that send through a mock transport (documentation addresses).
PUBLIC_DNS = {
    "hooks.example": ["93.184.216.34"],
    "xn--bcher-kva.example": ["93.184.216.35"],
}


@pytest.mark.parametrize(
    "url",
    [
        "https://10.0.0.5/hook",  # private
        "https://169.254.169.254/latest/meta-data/",  # cloud metadata (link-local)
        "https://[fd00:ec2::254]/",  # IPv6 metadata (unique local)
        "https://[::ffff:127.0.0.1]/",  # loopback mapped into IPv6
        "https://127.0.0.1/",  # loopback, not allowed here
        "https://0.0.0.0/",  # unspecified
        "https://224.0.0.1/",  # multicast
        "http://example.com/hook",  # plain http to a non-loopback host
        "ftp://example.com/hook",
        "https://user:pw@example.com/hook",  # credentials in the URL
        "https://internal.example/hook",  # a name that resolves to a private address
        "https://mixed.example/hook",  # one private address in the answer refuses it
        "https://tailnet.example/hook",  # CGNAT / Tailscale
        "https://rebind.example/hook",  # a public-looking name pointing at loopback
        "https://nat64.example/hook",  # a name that resolves to NAT64 metadata
        "https://example.com/" + "a" * 2048,
        # Review M1, L3: what httpx can't send, or a host that isn't a DNS name.
        "https://example.com/\x01x",  # a control character
        "https://exa mple.com/",
        "https://ex%41.com/",
        "https://ex\\ample.com/",
        "https://example.com\\@evil.example/",  # parsers split this one differently
        "https://2130706433/",  # an IPv4 address in disguise (inet_aton reads it as 127.0.0.1)
        "https://[2606:4700::1111%25eth0]/",  # an IPv6 zone ID
        # Review L2: port 0 (and one out of range).
        "https://example.com:0/",
        "https://example.com:99999/",
        # Review L1: IPv6 forms that carry an IPv4 address.
        "https://[64:ff9b::a9fe:a9fe]/",  # NAT64 of cloud metadata
        "https://[64:ff9b::a00:1]/",  # NAT64 of a private address
        "https://[64:ff9b:1::a00:1]/",  # local-use NAT64
        "https://[::7f00:1]/",  # IPv4-compatible loopback
        "https://[::ffff:0:a00:1]/",  # IPv4-translated private
    ],
)
async def test_refused_urls_are_never_requested(url: str) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(_never_called)) as client:
        sender = WebhookSender(client, allow_loopback=False, resolver=_resolver(DNS))
        result = await sender.send(url, new_secret(), "evt_x", b"{}")
    assert (result.delivered, result.permanent, result.error_class) == (False, True, "UrlRefused")


@pytest.mark.parametrize(
    ("address", "allow_loopback", "allowed"),
    [
        ("::1", True, True),  # loopback stays loopback, not an embedded 0.0.0.1
        ("::1", False, False),
        ("::", True, False),
        ("2606:4700::1111", False, True),
        ("64:ff9b::5db8:d822", False, True),  # NAT64 of a global address (93.184.216.34)
        ("::ffff:93.184.216.34", False, True),
    ],
)
def test_ipv6_addresses_are_judged_by_the_ipv4_address_they_carry(
    address: str, allow_loopback: bool, allowed: bool
) -> None:
    ip = ipaddress.IPv6Address(address)
    assert address_allowed(ip, allow_loopback=allow_loopback) is allowed


async def test_the_sender_connects_to_the_checked_address_and_keeps_the_name() -> None:
    """DNS rebinding: the request goes to the address that was checked, with the hostname in
    the Host header and TLS SNI (so the certificate is verified against the name)."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    secret = new_secret()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sender = WebhookSender(
            client, resolver=_resolver({"hooks.example": ["93.184.216.34"]}), clock=time.time
        )
        result = await sender.send("https://hooks.example:8443/in?x=1", secret, "evt_y", b"{}")
    assert result.delivered and result.status_code == 204
    [request] = seen
    assert str(request.url) == "https://93.184.216.34:8443/in?x=1"
    assert request.headers["host"] == "hooks.example:8443"
    assert request.extensions["sni_hostname"] == "hooks.example"
    assert verify(secret, dict(request.headers), b"{}")


@pytest.mark.parametrize(
    ("status", "permanent"), [(408, False), (429, False), (500, False), (404, True), (400, True)]
)
async def test_status_codes_are_classified_as_adr_0015_says(status: int, permanent: bool) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(status))
    async with httpx.AsyncClient(transport=transport) as client:
        sender = WebhookSender(client, resolver=_resolver({"hooks.example": ["93.184.216.34"]}))
        result = await sender.send("https://hooks.example/", new_secret(), "evt_z", b"{}")
    assert (result.delivered, result.permanent, result.status_code) == (False, permanent, status)


async def test_a_timeout_is_transient() -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as client:
        sender = WebhookSender(client, resolver=_resolver({"hooks.example": ["93.184.216.34"]}))
        result = await sender.send("https://hooks.example/", new_secret(), "evt_t", b"{}")
    assert (result.delivered, result.permanent, result.error_class) == (False, False, "Timeout")


async def test_a_failed_connect_moves_on_to_the_next_checked_address() -> None:
    """Review L5: every checked address in turn, the same signed request to each."""
    seen: list[httpx.Request] = []
    down = {"93.184.216.34"}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host in down:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(204)

    two = _resolver({"hooks.example": ["93.184.216.34", "2606:4700::1111"]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sender = WebhookSender(client, resolver=two)
        result = await sender.send("https://hooks.example/in", new_secret(), "evt_n", b"{}")
        assert result.delivered and result.status_code == 204
        assert [str(r.url) for r in seen] == [
            "https://93.184.216.34/in",
            "https://[2606:4700::1111]/in",
        ]
        assert {r.headers["host"] for r in seen} == {"hooks.example"}
        assert seen[0].headers["webhook-signature"] == seen[1].headers["webhook-signature"]

        down.add("2606:4700::1111")
        result = await sender.send("https://hooks.example/in", new_secret(), "evt_n", b"{}")
    assert (result.delivered, result.permanent, result.error_class) == (
        False,
        False,
        "ConnectError",
    )


async def test_an_unexpected_error_in_an_attempt_is_permanent() -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("a bug")

    async with httpx.AsyncClient(transport=httpx.MockTransport(broken)) as client:
        sender = WebhookSender(client, resolver=_resolver(PUBLIC_DNS))
        result = await sender.send("https://hooks.example/", new_secret(), "evt_b", b"{}")
    assert (result.delivered, result.permanent, result.error_class) == (False, True, "RuntimeError")


# -- one endpoint never stops the others (review M1) -------------------------------------------


def _answer_204(seen: list[httpx.Request]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    return handler


@contextlib.asynccontextmanager
async def _mock_deliverer(
    sessions_for: SessionsFor,
    seen: list[httpx.Request],
    *,
    resolver: Resolver | None = None,
    run_deadline_s: float = RUN_DEADLINE_S,
    timeout_s: float = 300.0,
) -> AsyncIterator[StageRunner]:
    """A deliver runner whose requests go to a mock transport that answers 204."""
    sessions = sessions_for("deliver")
    transport = httpx.MockTransport(_answer_204(seen))
    async with httpx.AsyncClient(transport=transport) as client:
        sender = WebhookSender(client, resolver=resolver or _resolver(PUBLIC_DNS))
        stage = DeliverStage(sessions, sender, NO_WAIT, run_deadline_s=run_deadline_s)
        yield StageRunner("deliver", stage, sessions, NO_WAIT, timeout_s=timeout_s)


async def test_an_idn_endpoint_is_sent_with_its_ascii_name_and_the_others_still_receive(
    accepted: Accepted,
    endpoint: Callable[..., Awaitable[Endpoint]],
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await accepted()
    # Stored as written, as a row from before the API normalised URLs would be.
    idn, _ = await endpoint("https://bücher.example/hook")
    ok, _ = await endpoint("https://hooks.example/ok")
    seen: list[httpx.Request] = []
    async with _mock_deliverer(sessions_for, seen) as runner:
        assert await _deliver(runner, doc_id) is Outcome.SUCCEEDED

    assert sorted((r.headers["host"], r.extensions["sni_hostname"], r.url.path) for r in seen) == [
        ("hooks.example", "hooks.example", "/ok"),
        ("xn--bcher-kva.example", "xn--bcher-kva.example", "/hook"),
    ]
    assert _doc(admin_sql, doc_id) == ("delivered", "ok", None, 1)
    rows = _deliveries(admin_sql, doc_id)
    assert rows[idn][:4] == rows[ok][:4] == ("delivered", 1, 204, None)


async def test_a_url_httpx_cannot_send_is_refused_and_the_others_still_receive(
    accepted: Accepted,
    endpoint: Callable[..., Awaitable[Endpoint]],
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await accepted()
    bad, _ = await endpoint("https://hooks.example/\x01x")
    ok, _ = await endpoint("https://hooks.example/ok")
    seen: list[httpx.Request] = []
    async with _mock_deliverer(sessions_for, seen) as runner:
        with pytest.raises(PermanentError):
            await _deliver(runner, doc_id)

    assert [r.url.path for r in seen] == ["/ok"]
    assert _doc(admin_sql, doc_id) == ("accepted", "dead", "deliver", 1)
    rows = _deliveries(admin_sql, doc_id)
    assert rows[bad][:4] == ("dead", 1, None, "UrlRefused")
    assert rows[ok][:4] == ("delivered", 1, 204, None)


async def test_a_run_cut_off_by_the_stage_timeout_records_the_attempt_and_buries_on_the_last(
    accepted: Accepted,
    endpoint: Callable[..., Awaitable[Endpoint]],
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await accepted()
    hung, _ = await endpoint("https://hooks.example/hang")

    async def never_answers(host: str, port: int) -> list[str]:
        await asyncio.Event().wait()
        return []

    seen: list[httpx.Request] = []
    async with _mock_deliverer(sessions_for, seen, resolver=never_answers, timeout_s=1.0) as runner:
        with pytest.raises(TimeoutError):
            await _deliver(runner, doc_id, 1)
        assert _doc(admin_sql, doc_id) == ("accepted", "retrying", "deliver", 1)
        assert _deliveries(admin_sql, doc_id)[hung][:4] == ("failed", 1, None, "Interrupted")

        with pytest.raises(TimeoutError):
            await _deliver(runner, doc_id, NO_WAIT.max_attempts)
    assert seen == []
    assert _doc(admin_sql, doc_id) == ("accepted", "dead", "deliver", 1)
    assert _deliveries(admin_sql, doc_id)[hung][:4] == ("dead", 2, None, "Interrupted")


async def test_a_run_out_of_time_starts_no_attempt_and_the_rows_go_dead_on_the_last(
    accepted: Accepted,
    endpoint: Callable[..., Awaitable[Endpoint]],
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await accepted()
    late, _ = await endpoint("https://hooks.example/late")
    seen: list[httpx.Request] = []
    async with _mock_deliverer(sessions_for, seen, run_deadline_s=0.0) as runner:
        with pytest.raises(DeliveryFailed):
            await _deliver(runner, doc_id, 1)
        assert _doc(admin_sql, doc_id) == ("accepted", "retrying", "deliver", 1)
        assert _deliveries(admin_sql, doc_id)[late][:4] == ("pending", 0, None, None)

        with pytest.raises(DeliveryFailed):
            await _deliver(runner, doc_id, NO_WAIT.max_attempts)
    assert seen == []
    assert _doc(admin_sql, doc_id) == ("accepted", "dead", "deliver", 1)
    assert _deliveries(admin_sql, doc_id)[late][:4] == ("dead", 0, None, None)


# -- endpoints API and secrets ----------------------------------------------------------------


async def test_endpoints_api_returns_the_secret_once_and_never_lists_it(
    allow_loopback: None, client: httpx.AsyncClient, receiver: Receiver
) -> None:
    created = await client.post("/webhooks", json={"url": receiver.url("/api")})
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["secret"].startswith("whsec_") and body["enabled"] is True

    listed = (await client.get("/webhooks")).json()
    [mine] = [e for e in listed if e["id"] == body["id"]]
    assert "secret" not in mine
    assert body["secret"] not in json.dumps(listed)

    disabled = await client.post(f"/webhooks/{body['id']}/disable")
    assert disabled.json()["enabled"] is False
    again = await client.post(f"/webhooks/{body['id']}/disable")
    assert (
        again.status_code == 200 and again.json()["disabled_at"] == disabled.json()["disabled_at"]
    )
    missing = "00000000-0000-4000-8000-0000000000ff"
    assert (await client.post(f"/webhooks/{missing}/disable")).status_code == 404
    assert (await client.get(f"/documents/{missing}/deliveries")).status_code == 404


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/hook",
        "https://10.0.0.1/hook",
        "https://169.254.169.254/",
        "http://127.0.0.1:9/hook",  # loopback is off unless INTAKE_WEBHOOK_ALLOW_LOOPBACK
        "https://u:p@example.com/",
        "not a url",
        "https://example.com/\x01x",
        "https://exa mple.com/",
        "https://ex%41.com/",
        "https://ex\\ample.com/",
        "https://example.com:0/",
        "https://[64:ff9b::a9fe:a9fe]/",
    ],
)
async def test_endpoints_api_refuses_bad_urls(client: httpx.AsyncClient, url: str) -> None:
    response = await client.post("/webhooks", json={"url": url})
    assert response.status_code == 422, response.text


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        # Review L4: the table's CHECK (`url ~ '^https?://'`) is case-sensitive.
        ("HTTPS://Hooks.EXAMPLE/In?x=1", "https://hooks.example/In?x=1"),
        ("https://bücher.example./hook", "https://xn--bcher-kva.example/hook"),
        ("https://hooks.example:443/", "https://hooks.example/"),
    ],
)
async def test_endpoints_api_stores_the_url_normalised(
    client: httpx.AsyncClient, admin_sql: psycopg.Connection, given: str, stored: str
) -> None:
    created = await client.post("/webhooks", json={"url": given})
    assert created.status_code == 201, created.text
    assert created.json()["url"] == stored
    row = admin_sql.execute(
        "SELECT url FROM webhook_endpoints WHERE id = %s", (created.json()["id"],)
    ).fetchone()
    assert row == (stored,)


async def test_endpoints_api_caps_enabled_endpoints(
    allow_loopback: None, client: httpx.AsyncClient
) -> None:
    for i in range(10):
        made = await client.post("/webhooks", json={"url": f"http://127.0.0.1:9/{i}"})
        assert made.status_code == 201
    assert (await client.post("/webhooks", json={"url": "http://127.0.0.1:9/x"})).status_code == 409


async def test_concurrent_creates_never_pass_the_endpoint_cap(
    client: httpx.AsyncClient, admin_sql: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow-up 69: the count and the insert run under the tenant's advisory lock, so creates
    racing each other (as the `api` role, through the API) stop at the cap exactly. Every
    statement yields to the loop after it runs, so without the lock each racer counts before
    any inserts (checked: all 8 then pass the cap). Fewer racers than the API's 10 pooled
    connections, or the pool itself would queue them."""
    execute = AsyncSession.execute

    async def yielding(self: AsyncSession, *args: Any, **kwargs: Any) -> Any:
        result = await execute(self, *args, **kwargs)
        await asyncio.sleep(0.02)
        return result

    free, racers = 3, 8
    for i in range(MAX_ENDPOINTS - free):
        first = await client.post("/webhooks", json={"url": f"https://hooks.example/a{i}"})
        assert first.status_code == 201, first.text
    monkeypatch.setattr(AsyncSession, "execute", yielding)
    made = await asyncio.gather(
        *(
            client.post("/webhooks", json={"url": f"https://hooks.example/{i}"})
            for i in range(racers)
        )
    )
    codes = sorted(r.status_code for r in made)
    assert codes == [201] * free + [409] * (racers - free), [r.text for r in made]
    row = admin_sql.execute(
        "SELECT count(*) FROM webhook_endpoints WHERE tenant_id = %s AND enabled", (TENANT_A,)
    ).fetchone()
    assert row == (MAX_ENDPOINTS,)


# -- loopback ports (follow-up 79) -------------------------------------------------------------


def test_loopback_needs_an_explicit_port_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INTAKE_WEBHOOK_ALLOW_LOOPBACK", "true")
    monkeypatch.delenv("INTAKE_WEBHOOK_LOOPBACK_PORTS", raising=False)
    with pytest.raises(ValidationError, match="INTAKE_WEBHOOK_LOOPBACK_PORTS is required"):
        WebhookSettings()
    monkeypatch.setenv("INTAKE_WEBHOOK_LOOPBACK_PORTS", "")
    assert WebhookSettings().allowed_loopback_ports == frozenset()  # empty: no port
    monkeypatch.setenv("INTAKE_WEBHOOK_LOOPBACK_PORTS", "8901, 8902")
    assert WebhookSettings().allowed_loopback_ports == {8901, 8902}
    monkeypatch.setenv("INTAKE_WEBHOOK_LOOPBACK_PORTS", "0")
    with pytest.raises(ValidationError):
        WebhookSettings()
    # With loopback off, a listed port allows nothing.
    monkeypatch.setenv("INTAKE_WEBHOOK_ALLOW_LOOPBACK", "false")
    monkeypatch.setenv("INTAKE_WEBHOOK_LOOPBACK_PORTS", "8901")
    assert WebhookSettings().allowed_loopback_ports == frozenset()


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/webhooks/x/disable",  # the API's own port, unlisted
        "http://127.0.0.1/hook",  # port 80, unlisted
        "http://localhost:8000/hook",
        "https://[::1]:8000/hook",
        "https://[::ffff:127.0.0.1]:8000/hook",
    ],
)
def test_an_unlisted_loopback_port_is_refused(url: str) -> None:
    with pytest.raises(UrlRefused, match="loopback port not allowed"):
        check_url(url, allow_loopback=True, loopback_ports={8901})


def test_a_listed_loopback_port_is_allowed() -> None:
    for url in ("http://127.0.0.1:8901/hook", "http://localhost:8901/hook", "http://[::1]:8901/"):
        assert check_url(url, allow_loopback=True, loopback_ports={8901}).port == 8901
    with pytest.raises(UrlRefused):  # an empty list allows no loopback port at all
        check_url("http://127.0.0.1:8901/hook", allow_loopback=True, loopback_ports=())


async def test_a_name_resolving_to_loopback_gets_the_port_list() -> None:
    seen: list[httpx.Request] = []
    rebind = _resolver({"rebind.example": ["127.0.0.1"]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(_answer_204(seen))) as client:
        sender = WebhookSender(
            client, allow_loopback=True, loopback_ports=frozenset({8901}), resolver=rebind
        )
        refused = await sender.send("https://rebind.example:8000/", new_secret(), "evt_l", b"{}")
        sent = await sender.send("https://rebind.example:8901/", new_secret(), "evt_l", b"{}")
    assert (refused.delivered, refused.permanent, refused.error_class) == (
        False,
        True,
        "UrlRefused",
    )
    assert sent.delivered
    assert [str(r.url) for r in seen] == ["https://127.0.0.1:8901/"]


async def test_the_deliver_worker_passes_the_port_list_to_its_sender(
    monkeypatch: pytest.MonkeyPatch, sessions_for: SessionsFor
) -> None:
    monkeypatch.setenv("INTAKE_WEBHOOK_ALLOW_LOOPBACK", "true")
    monkeypatch.setenv("INTAKE_WEBHOOK_LOOPBACK_PORTS", "8901")
    async with worker.stage_work(
        "deliver", service_settings("deliver"), sessions_for("deliver")
    ) as work:
        assert isinstance(work, DeliverStage)
        assert (work.sender.allow_loopback, work.sender.loopback_ports) == (True, {8901})
    monkeypatch.delenv("INTAKE_WEBHOOK_LOOPBACK_PORTS")
    with pytest.raises(ValidationError):  # the worker refuses to start without the list
        async with worker.stage_work(
            "deliver", service_settings("deliver"), sessions_for("deliver")
        ):
            pass


async def test_the_api_refuses_to_start_without_the_loopback_port_list(
    monkeypatch: pytest.MonkeyPatch, client_for: ClientFor
) -> None:
    """Follow-up 94: the API reads the webhook settings at startup, as the deliver worker does,
    so a bad combination stops it there instead of failing every `POST /webhooks` with a 500."""
    monkeypatch.setenv("INTAKE_WEBHOOK_ALLOW_LOOPBACK", "true")
    monkeypatch.delenv("INTAKE_WEBHOOK_LOOPBACK_PORTS", raising=False)
    with pytest.raises(ValidationError, match="INTAKE_WEBHOOK_LOOPBACK_PORTS is required"):
        async with client_for(api_settings()):
            pass


async def test_the_api_reads_the_webhook_settings_once_at_startup(
    monkeypatch: pytest.MonkeyPatch, client: httpx.AsyncClient
) -> None:
    """Started with loopback off: allowing it in the environment afterwards changes nothing."""
    monkeypatch.setenv("INTAKE_WEBHOOK_ALLOW_LOOPBACK", "true")
    monkeypatch.setenv("INTAKE_WEBHOOK_LOOPBACK_PORTS", "9")
    refused = await client.post("/webhooks", json={"url": "http://127.0.0.1:9/hook"})
    assert refused.status_code == 422, refused.text


async def test_endpoints_api_refuses_an_unlisted_loopback_port(
    allow_loopback: None, client: httpx.AsyncClient, receiver: Receiver
) -> None:
    refused = await client.post("/webhooks", json={"url": "http://127.0.0.1:8000/webhooks"})
    assert refused.status_code == 422, refused.text
    assert "loopback port not allowed" in refused.text
    listed = await client.post("/webhooks", json={"url": receiver.url("/listed")})
    assert listed.status_code == 201, listed.text


async def test_the_api_cannot_read_secrets_and_deliver_can(
    endpoint: Callable[..., Awaitable[Endpoint]], sessions_for: SessionsFor
) -> None:
    endpoint_id, secret = await endpoint("https://hooks.example/")
    async with tenant_session(sessions_for("api"), TENANT_A) as session:
        with pytest.raises(DBAPIError) as caught:
            await session.execute(text("SELECT secret FROM webhook_secrets"))
    assert isinstance(caught.value.orig, psycopg.errors.InsufficientPrivilege)
    async with tenant_session(sessions_for("deliver"), TENANT_A) as session:
        stored = (
            await session.execute(
                text("SELECT secret FROM webhook_secrets WHERE endpoint_id = :id"),
                {"id": endpoint_id},
            )
        ).scalar_one()
    assert stored == secret


@pytest.fixture
def worker_logging() -> Iterator[None]:
    """The workers' logging setup (`logs.configure`) for one test, levels restored after."""
    before = {name: logging.getLogger(name).level for name in logs.QUIET}
    logs.configure()
    yield
    for name, level in before.items():
        logging.getLogger(name).setLevel(level)


async def test_httpx_request_urls_are_not_logged_at_info(caplog: pytest.LogCaptureFixture) -> None:
    """Follow-up 74: httpx logs each request's URL at INFO; the central setup quiets it."""
    url = "https://hooks.example/token-5a4b3c2d"

    async def request() -> None:
        transport = httpx.MockTransport(lambda r: httpx.Response(204))
        async with httpx.AsyncClient(transport=transport) as http:
            await http.post(url)

    before = {name: logging.getLogger(name).level for name in logs.QUIET}
    try:
        for name in logs.QUIET:
            logging.getLogger(name).setLevel(logging.NOTSET)
        caplog.set_level(logging.INFO)
        await request()
        assert "token-5a4b3c2d" in caplog.text  # the control: httpx does log it, unconfigured

        caplog.clear()
        logs.configure(logging.INFO)
        await request()
        assert "token-5a4b3c2d" not in caplog.text
    finally:
        for name, level in before.items():
            logging.getLogger(name).setLevel(level)


async def test_no_secret_or_url_reaches_the_logs(
    accepted: Accepted,
    deliverer: StageRunner,
    receiver: Receiver,
    allow_loopback: None,
    client: httpx.AsyncClient,
    worker_logging: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    doc_id = await accepted()
    caplog.set_level("DEBUG")
    path = "/token-0f9e8d7c"
    created = (await client.post("/webhooks", json={"url": receiver.url(path)})).json()
    receiver.script[path] = [500, 200]
    with pytest.raises(DeliveryFailed):
        await _deliver(deliverer, doc_id)
    assert await _deliver(deliverer, doc_id, 2) is Outcome.SUCCEEDED

    assert len(receiver.hits(path)) == 2
    logged = caplog.text + " ".join(str(r.__dict__) for r in caplog.records)
    assert created["secret"] not in logged
    assert created["secret"].removeprefix("whsec_") not in logged
    assert "token-0f9e8d7c" not in logged
    # No body values either: quoted, as JSON or a logged string's repr would show them (a bare
    # 4.50 can be a timing at DEBUG, which made this flaky in a full run).
    assert '"4.50"' not in logged and "'4.50'" not in logged
