"""Sentry (S7.1): off without a DSN, the DSN file under the real environment, what an event and a
span may carry, and a worker reporting a dead stage once and a retry never. Every test that sets
Sentry up gives it a fake transport (`Captured`), so nothing leaves the process; secrets and
document text are built at run time, so no source line (sent as stack context) quotes them."""

import json
import secrets
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import sentry_sdk
from fastapi import FastAPI, HTTPException
from sentry_sdk.envelope import Envelope
from sqlalchemy import insert

from intake_api import logs, observability
from intake_api.app import create_app
from intake_api.observability import NOT_SENT, SentrySettings
from intake_api.queue import JobInfo, PermanentError, RetryPolicy, enqueue
from intake_api.schema import documents
from intake_api.stages import Outcome, StageJob, StageResult
from intake_api.tenancy import tenant_session
from intake_api.worker import ReportingStageRunner
from tests.conftest import TENANT_A, SessionsFor, api_settings

NO_WAIT = RetryPolicy(max_attempts=3, base_s=0, cap_s=0)
DSN_KEYS = ("INTAKE_SENTRY_DSN_API", "INTAKE_SENTRY_DSN_WORKER", "INTAKE_SENTRY_DSN_WEB")


def fake_dsn() -> str:
    """Never dialled: every test that uses one also passes a `Captured` transport."""
    return f"https://{secrets.token_hex(16)}@127.0.0.1:9/{secrets.randbelow(1000) + 1}"


class Captured(sentry_sdk.Transport):
    """A transport that keeps envelopes in memory instead of sending them."""

    def __init__(self, options: dict[str, Any] | None = None) -> None:
        super().__init__(options)
        self.envelopes: list[Envelope] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        self.envelopes.append(envelope)

    def items(self, kind: str) -> list[dict[str, Any]]:
        sentry_sdk.flush()
        found = []
        for envelope in self.envelopes:
            for item in envelope.items:
                if item.type == kind:
                    found.append(json.loads(item.payload.get_bytes()))
        return found

    def events(self) -> list[dict[str, Any]]:
        return self.items("event")

    def spans(self) -> list[dict[str, Any]]:
        return [span for batch in self.items("span") for span in batch["items"]]

    def everything(self) -> str:
        sentry_sdk.flush()
        return "\n".join(e.serialize().decode("utf-8", "replace") for e in self.envelopes)


@pytest.fixture(autouse=True)
def _no_dsn_from_outside(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for key in DSN_KEYS:
        monkeypatch.delenv(key, raising=False)
    yield
    observability.reset_for_tests()


def start(service: observability.Service, **settings: Any) -> Captured:
    transport = Captured()
    key = "sentry_dsn_api" if service == "api" else "sentry_dsn_worker"
    config = SentrySettings(**{key: fake_dsn(), "sentry_traces_sample_rate": 1.0, **settings})
    assert observability.init(service, queue="parse", settings=config, transport=transport)
    return transport


# -- on or off ----------------------------------------------------------------------------------


def test_without_a_dsn_sentry_is_never_initialised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("sentry_sdk.init must not be called without a DSN")

    monkeypatch.setattr(sentry_sdk, "init", refuse)
    missing = observability.load_settings(tmp_path / "no-such.env")
    assert missing.dsn("api") is None and missing.dsn("worker") is None
    assert observability.init("api", settings=missing) is False
    assert observability.init("worker", settings=missing) is False
    assert not observability.enabled()

    # An empty variable in the real environment wins over the file: off.
    file = tmp_path / "sentry.env"
    file.write_text(f"INTAKE_SENTRY_DSN_API={fake_dsn()}\n", encoding="utf-8")
    monkeypatch.setenv("INTAKE_SENTRY_DSN_API", "")
    assert observability.init("api", settings=observability.load_settings(file)) is False
    assert not observability.enabled()


def test_the_dsn_file_is_read_under_the_real_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api, web, worker = fake_dsn(), fake_dsn(), fake_dsn()
    file = tmp_path / "sentry.env"
    file.write_text(
        "# Sentry DSNs, local only\n"
        f"INTAKE_SENTRY_DSN_API={api}\nINTAKE_SENTRY_DSN_WEB={web}\n"
        f"INTAKE_SENTRY_DSN_WORKER={worker}\n",
        encoding="utf-8",
    )
    settings = observability.load_settings(file)
    assert (settings.dsn("api"), settings.dsn("worker")) == (api, worker)
    assert (settings.environment, settings.release) == ("local", "unknown")
    assert settings.sentry_traces_sample_rate == 0.1
    assert web not in repr(settings) and api not in repr(settings)

    other = fake_dsn()
    monkeypatch.setenv("INTAKE_SENTRY_DSN_WORKER", other)
    monkeypatch.setenv("INTAKE_ENVIRONMENT", "ci")
    monkeypatch.setenv("INTAKE_RELEASE", "0123abc")
    settings = observability.load_settings(file)
    assert (settings.dsn("worker"), settings.environment, settings.release) == (
        other,
        "ci",
        "0123abc",
    )


def test_the_api_puts_sentry_context_inside_the_request_context() -> None:
    app = create_app(api_settings())
    order = [m.cls for m in app.user_middleware]
    assert order.index(logs.RequestContext) < order.index(observability.SentryContext)


# -- what an event may carry --------------------------------------------------------------------


def test_scrub_event_keeps_the_shape_and_drops_bodies_secrets_and_document_text() -> None:
    secret = "intk_" + secrets.token_hex(8)
    doc_text = f"TOTAL {uuid4()}"
    filename = f"receipt-{uuid4()}.pdf"
    home = str(Path.home())
    event = {
        "event_id": "e1",
        "level": "error",
        "transaction": "/documents/{document_id}",
        "user": {"id": "u", "ip_address": "203.0.113.7"},
        "extra": {"filename": filename},
        "request": {
            "method": "POST",
            "url": f"http://127.0.0.1:8000/documents/x?token={secret}",
            "query_string": f"filename={filename}",
            "cookies": {"intake_session": secret},
            "data": doc_text,
            "env": {"REMOTE_ADDR": "203.0.113.7"},
            "headers": {
                "Content-Type": "text/plain",
                "Authorization": f"Bearer {secret}",
                "Cookie": f"s={secret}",
                "User-Agent": "probe",
            },
        },
        "exception": {
            "values": [
                {
                    "type": "ValueError",
                    "value": f"{doc_text} in {filename}",
                    "mechanism": {"type": "starlette", "handled": False, "data": {"f": filename}},
                    "stacktrace": {
                        "frames": [
                            {
                                "filename": "intake_api/extract.py",
                                "abs_path": f"{home}/x/extract.py",
                                "lineno": 3,
                                "function": "run",
                                "vars": {"text": doc_text},
                            }
                        ]
                    },
                }
            ]
        },
        "breadcrumbs": {
            "values": [
                {
                    "category": "httpx",
                    "message": f"GET https://hooks.invalid/{secret}?sig={secret}",
                    "data": {"url": f"https://hooks.invalid/{secret}", "body": doc_text},
                }
            ]
        },
        "contexts": {"trace": {"trace_id": "t", "data": {"f": filename}}, "doc": {"t": doc_text}},
        "tags": {"service": "api"},
    }
    context = {"document_id": str(uuid4()), "tenant_id": str(TENANT_A), "request_id": "r1"}

    clean = observability.scrub_event(event, context)

    sent = json.dumps(clean)
    for value in (secret, doc_text, filename, "probe", "203.0.113.7", home):
        assert value not in sent
    assert clean["request"] == {
        "method": "POST",
        "url": "http://127.0.0.1:8000",
        "headers": {"Content-Type": "text/plain"},
    }
    (exc,) = clean["exception"]["values"]
    assert (exc["type"], exc["value"]) == ("ValueError", NOT_SENT)
    assert exc["stacktrace"]["frames"][0] == {
        "filename": "intake_api/extract.py",
        "abs_path": "~/x/extract.py",
        "lineno": 3,
        "function": "run",
    }
    assert clean["breadcrumbs"]["values"] == [
        {
            "category": "httpx",
            "message": "GET https://hooks.invalid",
            "data": {"url": "https://hooks.invalid"},
        }
    ]
    assert clean["contexts"] == {"trace": {"trace_id": "t"}}
    # IDs from the log context, the tenant left out; the scope's own tags kept.
    assert clean["tags"] == {
        "document_id": context["document_id"],
        "request_id": "r1",
        "service": "api",
    }
    assert "user" not in clean and "extra" not in clean


def test_a_scrubber_that_fails_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: object) -> dict[str, Any]:
        raise RuntimeError("scrubber bug")

    monkeypatch.setattr(observability, "scrub_event", broken)
    monkeypatch.setattr(observability, "scrub_span", broken)
    assert observability._before_send({"level": "error"}, {}) is None  # type: ignore[arg-type]
    span = {"name": "GET https://hooks.invalid/x?sig=y", "attributes": {"url.full": "x"}}
    bare = observability._before_send_span(span, {})  # type: ignore[arg-type]
    assert bare["name"] == NOT_SENT and bare["attributes"] == {}  # type: ignore[typeddict-item]


def test_the_hourly_cap_stops_error_events() -> None:
    budget = observability._Budget()
    budget.reset(2)
    hour = 3600.0 * 1000
    assert [budget.take(hour), budget.take(hour + 1), budget.take(hour + 2)] == [True, True, False]
    assert budget.take(hour + 3600) is True  # a new clock hour


async def test_an_api_error_reaches_sentry_scrubbed_with_its_ids() -> None:
    transport = start("api")
    secret = "intk_" + secrets.token_hex(8)
    doc_text = f"TOTAL {uuid4()}"
    body = f"BODY {uuid4()}"
    document_id = uuid4()

    app = FastAPI()
    app.add_middleware(observability.SentryContext)
    app.add_middleware(logs.RequestContext)

    @app.post("/documents/{document_id}/fail")
    async def fail(document_id: UUID) -> None:
        raise ValueError(doc_text + " " + secret)

    asgi = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=asgi, base_url="http://127.0.0.1") as client:
        response = await client.post(
            f"/documents/{document_id}/fail?token={secret}",
            content=body.encode(),
            headers={"Authorization": f"Bearer {secret}", "Cookie": f"s={secret}"},
        )
    assert response.status_code == 500

    (event,) = transport.events()
    assert event["exception"]["values"][-1]["type"] == "ValueError"
    assert event["tags"]["document_id"] == str(document_id)
    # The 500 page comes from Starlette's outermost handler, without the X-Request-ID header.
    assert logs.REQUEST_ID.fullmatch(event["tags"]["request_id"])
    assert (event["tags"]["service"], event["environment"], event["release"]) == (
        "api",
        "local",
        "unknown",
    )
    assert event["transaction"] == "/documents/{document_id}/fail"
    (segment,) = [s for s in transport.spans() if s["is_segment"]]
    assert segment["attributes"]["document_id"]["value"] == str(document_id)
    sent = transport.everything()
    for value in (secret, doc_text, body):
        assert value not in sent


# -- workers ------------------------------------------------------------------------------------


@pytest.fixture
def new_doc(sessions_for: SessionsFor) -> Callable[[], Awaitable[UUID]]:
    api = sessions_for("api")

    async def make() -> UUID:
        digest = uuid4().hex * 2
        async with tenant_session(api, TENANT_A) as session, session.begin():
            doc_id: UUID = (
                await session.execute(
                    insert(documents)
                    .values(
                        tenant_id=TENANT_A,
                        source="upload",
                        filename="r.png",
                        content_type="image/png",
                        size_bytes=10,
                        sha256=digest,
                        object_key=f"{TENANT_A}/{digest}",
                    )
                    .returning(documents.c.id)
                )
            ).scalar_one()
            await enqueue(session, "parse", doc_id, 1)
        return doc_id

    return make


async def test_a_dead_stage_is_reported_once_and_a_retry_never(
    new_doc: Callable[[], Awaitable[UUID]], sessions_for: SessionsFor
) -> None:
    transport = start("worker")
    doc_text = f"TOTAL {uuid4()}"

    async def slow(job: StageJob) -> StageResult:
        raise TimeoutError(doc_text)

    runner = ReportingStageRunner("parse", slow, sessions_for("parse_driver"), NO_WAIT)
    doc_id = await new_doc()
    for attempt in (1, 2):  # the queue will retry these: nothing reported
        with pytest.raises(TimeoutError):
            await runner.run(JobInfo(None, attempt), TENANT_A, doc_id, 1)
        assert transport.events() == []
    with pytest.raises(TimeoutError):  # the last attempt: dead, reported
        await runner.run(JobInfo(7, 3), TENANT_A, doc_id, 1)
    # A late job for the dead stage changes nothing and reports nothing.
    assert await runner.run(JobInfo(None, 4), TENANT_A, doc_id, 1) is Outcome.SKIPPED

    (event,) = transport.events()
    exc = event["exception"]["values"][-1]
    assert (exc["type"], exc["value"]) == ("TimeoutError", NOT_SENT)
    assert all("vars" not in frame for frame in exc["stacktrace"]["frames"])
    tags = event["tags"]
    assert (tags["outcome"], tags["stage"], tags["document_id"], tags["job_id"]) == (
        "dead",
        "parse",
        str(doc_id),
        "7",
    )
    assert (tags["service"], tags["queue"]) == ("worker", "parse")
    assert "tenant_id" not in tags

    # A permanent error goes dead on its first attempt: one more event, no more.
    async def bad(job: StageJob) -> StageResult:
        raise PermanentError(doc_text)

    other = await new_doc()
    with pytest.raises(PermanentError):
        await ReportingStageRunner("parse", bad, sessions_for("parse_driver"), NO_WAIT).run(
            JobInfo(None, 1), TENANT_A, other, 1
        )
    events = transport.events()
    assert [e["tags"]["document_id"] for e in events] == [str(doc_id), str(other)]

    # Each job is its own trace, its segment span named after the stage; the queries made
    # outside a job (`new_doc`) start no trace.
    segments = [s for s in transport.spans() if s["is_segment"]]
    assert {s["name"] for s in segments} == {"stage parse"}
    assert len({s["trace_id"] for s in segments}) == len(segments) == 5
    children = [s for s in transport.spans() if not s["is_segment"]]
    assert children and {s["trace_id"] for s in children} <= {s["trace_id"] for s in segments}
    assert doc_text not in transport.everything()


async def test_with_sentry_off_the_worker_runner_reports_nothing(
    new_doc: Callable[[], Awaitable[UUID]], sessions_for: SessionsFor
) -> None:
    async def bad(job: StageJob) -> StageResult:
        raise PermanentError("not a receipt")

    assert not observability.enabled()
    doc_id = await new_doc()
    runner = ReportingStageRunner("parse", bad, sessions_for("parse_driver"), NO_WAIT)
    with pytest.raises(PermanentError):
        await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1)
    assert sentry_sdk.last_event_id() is None


async def test_a_deliberate_503_is_logged_not_reported_and_a_502_is() -> None:
    transport = start("api")
    app = FastAPI()
    app.add_middleware(observability.SentryContext)
    app.add_middleware(logs.RequestContext)

    @app.get("/busy")
    async def busy() -> None:
        raise HTTPException(503, "write slots full, retry later")

    @app.get("/upstream")
    async def upstream() -> None:
        raise HTTPException(502, "bad gateway")

    asgi = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=asgi, base_url="http://127.0.0.1") as client:
        assert (await client.get("/busy")).status_code == 503
        assert transport.events() == []
        assert (await client.get("/upstream")).status_code == 502
    (event,) = transport.events()
    assert event["transaction"] == "/upstream"
