"""Sentry (S7.1): off without a DSN, the DSN file under the real environment, what an event and a
span may carry, and a worker reporting a dead stage once and a retry never. Every test that sets
Sentry up gives it a fake transport (`Captured`), so nothing leaves the process; secrets and
document text are built at run time, so no source line (sent as stack context) quotes them."""

import asyncio
import json
import re
import secrets
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import sentry_sdk
from fastapi import FastAPI, HTTPException
from pydantic import SecretStr, ValidationError
from sentry_sdk.envelope import Envelope
from sqlalchemy import insert, literal, select

from intake_api import logs, observability
from intake_api.app import create_app
from intake_api.observability import NOT_SENT, SentrySettings
from intake_api.providers import GeminiProvider, ModelRequest, OllamaProvider, ProviderConfig
from intake_api.queue import JobInfo, PermanentError, RetryPolicy, enqueue, is_final
from intake_api.schema import documents
from intake_api.stages import Outcome, StageJob, StageResult, StageRunner
from intake_api.tenancy import tenant_session
from intake_api.worker import ReportingStageRunner
from tests.conftest import TENANT_A, TENANT_B, SessionsFor, api_settings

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
    assert settings.sentry_traces_sample_rate == 0.0  # tracing off unless asked for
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
    assert {s["name"] for s in segments} == {"parse"}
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


# -- tracing (S7.2) -----------------------------------------------------------------------------


def attributes(span: dict[str, Any]) -> dict[str, Any]:
    """A sent span's attributes as plain values (the transport writes `{type, value}`)."""
    return {key: item["value"] for key, item in span["attributes"].items()}


def segments(transport: Captured) -> list[dict[str, Any]]:
    return [s for s in transport.spans() if s["is_segment"]]


def test_tracing_is_off_by_default_and_the_rate_is_validated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert SentrySettings().sentry_traces_sample_rate == 0.0
    monkeypatch.setenv("INTAKE_SENTRY_TRACES_SAMPLE_RATE", "0.25")
    assert SentrySettings().sentry_traces_sample_rate == 0.25
    for bad in ("-0.1", "1.5", "nan", "inf", "lots"):
        monkeypatch.setenv("INTAKE_SENTRY_TRACES_SAMPLE_RATE", bad)
        with pytest.raises(ValidationError):
            SentrySettings()


def test_the_sampler_traces_only_requests_and_jobs_within_the_cap() -> None:
    def context(op: str) -> dict[str, Any]:
        return {"transaction_context": {"op": op}, "parent_sampled": True}

    budget = observability._Budget()
    budget.reset(1)
    # Rate 0: nothing, whatever an incoming header says (`parent_sampled`).
    assert observability.traces_sampler(0.0, budget)(context("http.server")) == 0.0
    sample = observability.traces_sampler(0.5, budget)
    assert sample(context("http.server")) == sample(context("queue.process")) == 0.5
    assert sample(context("db")) == sample(context("gen_ai.chat")) == 0.0
    assert budget.take() is True  # one trace sent: the hour's cap is reached
    assert sample(context("http.server")) == 0.0


def http_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(observability.SentryContext)
    app.add_middleware(logs.RequestContext)

    @app.get("/documents/{document_id}")
    async def read(document_id: UUID) -> dict[str, str]:
        return {"ok": "yes"}

    @app.get("/boom")
    async def boom() -> None:
        raise ValueError("boom")

    return app


async def test_at_rate_zero_nothing_is_traced_even_when_a_header_asks() -> None:
    transport = start("api", sentry_traces_sample_rate=0.0)
    trace_id = secrets.token_hex(16)
    asks = {
        "sentry-trace": f"{trace_id}-{secrets.token_hex(8)}-1",
        "baggage": f"sentry-trace_id={trace_id},sentry-sampled=true,sentry-sample_rand=0.000001",
    }
    asgi = httpx.ASGITransport(app=http_app(), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=asgi, base_url="http://127.0.0.1") as client:
        assert (await client.get(f"/documents/{uuid4()}", headers=asks)).status_code == 200
        assert (await client.get("/boom", headers=asks)).status_code == 500
    with observability.stage_span("parse", uuid4(), 1):
        pass
    assert transport.spans() == []
    # Errors are still reported: the rate is about traces only.
    assert [e["exception"]["values"][-1]["type"] for e in transport.events()] == ["ValueError"]


async def test_an_api_request_span_is_named_after_its_route_never_its_path() -> None:
    transport = start("api")
    secret = "intk_" + secrets.token_hex(8)
    filename = f"receipt-{uuid4()}.pdf"
    document_id = uuid4()
    asgi = httpx.ASGITransport(app=http_app(), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=asgi, base_url="http://127.0.0.1") as client:
        response = await client.get(
            f"/documents/{document_id}?filename={filename}&token={secret}",
            headers={"Authorization": f"Bearer {secret}", "User-Agent": filename},
        )
        assert response.status_code == 200
        assert (await client.get(f"/receipts/{filename}")).status_code == 404

    sent = segments(transport)
    assert sorted(s["name"] for s in sent) == ["/documents/{document_id}", observability.UNROUTED]
    routed = next(s for s in sent if s["name"] == "/documents/{document_id}")
    attrs = attributes(routed)
    assert attrs["sentry.op"] == "http.server"
    assert attrs["http.response.status_code"] == 200
    assert attrs["url.full"] == "http://127.0.0.1"  # scheme and host only
    assert attrs["document_id"] == str(document_id)  # an ID, as on error events
    assert not [k for k in attrs if re.search(r"query|header|user_agent|client|path", k)]
    everything = transport.everything()
    for value in (secret, filename):
        assert value not in everything


async def test_the_api_continues_the_web_apps_trace_and_no_foreign_one() -> None:
    transport = start("api")
    asgi = httpx.ASGITransport(app=http_app(), raise_app_exceptions=False)
    ours, parent, foreign = secrets.token_hex(16), secrets.token_hex(8), secrets.token_hex(16)
    async with httpx.AsyncClient(transport=asgi, base_url="http://127.0.0.1") as client:
        # The web server's fetch: same organisation (neither fake DSN names one).
        await client.get(f"/documents/{uuid4()}", headers={"sentry-trace": f"{ours}-{parent}-1"})
        # Another organisation's trace (strict trace continuation): a new trace.
        await client.get(
            f"/documents/{uuid4()}",
            headers={
                "sentry-trace": f"{foreign}-{secrets.token_hex(8)}-1",
                "baggage": f"sentry-trace_id={foreign},sentry-org_id=4242",
            },
        )
    first, second = sorted(segments(transport), key=lambda s: s["start_timestamp"])
    assert (first["trace_id"], first["parent_span_id"]) == (ours, parent)
    assert second["trace_id"] != foreign


async def test_a_stage_job_is_one_trace_with_its_outcome_queries_and_model_call(
    new_doc: Callable[[], Awaitable[UUID]], sessions_for: SessionsFor
) -> None:
    transport = start("worker")
    doc_text = f"TOTAL {uuid4()}"
    bound_value = f"VALUE {uuid4()}"
    seen: list[httpx.Request] = []

    def ollama_reply(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": []})
        message = {"role": "assistant", "content": json.dumps({"total": doc_text})}
        return httpx.Response(200, json={"model": "m:1", "message": message, "done": True})

    model = OllamaProvider(
        ProviderConfig(
            name="ollama-test",
            kind="ollama",
            model="m:1",
            base_url="http://gpu.test:11434",
            allows_human_review=False,
            timeout_s=5.0,
            max_output_tokens=64,
        ),
        transport=httpx.MockTransport(ollama_reply),
    )
    parse_sessions = sessions_for("parse_driver")

    async def work(job: StageJob) -> StageResult:
        async with tenant_session(parse_sessions, TENANT_A) as session:
            await session.execute(select(literal(bound_value)))
        completion = await model.complete(ModelRequest(prompt=doc_text, schema={}))
        assert doc_text in completion.text
        return StageResult("parsed")

    doc_id = await new_doc()
    runner = ReportingStageRunner("parse", work, parse_sessions, NO_WAIT)
    assert await runner.run(JobInfo(11, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    assert seen  # the model was "called" (a mock transport)

    (segment,) = segments(transport)
    attrs = attributes(segment)
    assert segment["name"] == "parse"
    assert {k: attrs[k] for k in ("sentry.op", "stage", "attempt", "outcome", "job_id")} == {
        "sentry.op": "queue.process",
        "stage": "parse",
        "attempt": 1,
        "outcome": "succeeded",
        "job_id": "11",
    }
    assert attrs["document_id"] == str(doc_id) and "run_id" in attrs
    assert "tenant_id" not in attrs

    children = [s for s in transport.spans() if not s["is_segment"]]
    assert {s["trace_id"] for s in children} == {segment["trace_id"]}
    (chat,) = [s for s in children if attributes(s).get("sentry.op") == "gen_ai.chat"]
    assert chat["name"] == "chat m:1"
    assert {
        k: v for k, v in attributes(chat).items() if k.startswith("gen_ai.") or k == "provider"
    } == {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": "ollama",
        "gen_ai.request.model": "m:1",
        "provider": "ollama-test",
    }
    calls = [s for s in children if attributes(s).get("sentry.op") == "http.client"]
    assert {s["name"] for s in calls} == {"POST http://gpu.test:11434", "GET http://gpu.test:11434"}
    assert any(s["parent_span_id"] == chat["span_id"] for s in calls)
    queries = [s for s in children if attributes(s).get("sentry.op") == "db"]
    assert queries and all("db.params" not in attributes(s) for s in queries)

    everything = transport.everything()
    for value in (doc_text, bound_value, str(TENANT_A)):
        assert value not in everything


def _outcomes(transport: Captured) -> list[tuple[int, str]]:
    sent = sorted(segments(transport), key=lambda s: s["start_timestamp"])
    return [(attributes(s)["attempt"], attributes(s)["outcome"]) for s in sent]


async def test_a_failed_stage_job_says_retrying_then_dead(
    new_doc: Callable[[], Awaitable[UUID]], sessions_for: SessionsFor
) -> None:
    """Follow-up 235: the worker's runner names each failure as it recorded it, `retrying` for
    an attempt the queue retries and `dead` for the last, not `failed` for both; then a late job
    for the dead stage says `skipped`. Each span carries its job's and run's IDs."""
    transport = start("worker")

    async def slow(job: StageJob) -> StageResult:
        raise TimeoutError("slow")

    runner = ReportingStageRunner("parse", slow, sessions_for("parse_driver"), NO_WAIT)
    doc_id = await new_doc()
    for attempt in (1, 2, 3):
        with pytest.raises(TimeoutError) as raised:
            await runner.run(JobInfo(20 + attempt, attempt), TENANT_A, doc_id, 1)
        # The queue's decision is unchanged: retried twice, then final (follow-up 52).
        assert is_final(raised.value) is (attempt == 3)
    assert await runner.run(JobInfo(24, 4), TENANT_A, doc_id, 1) is Outcome.SKIPPED
    assert _outcomes(transport) == [(1, "retrying"), (2, "retrying"), (3, "dead"), (4, "skipped")]
    sent = sorted(segments(transport), key=lambda s: s["start_timestamp"])
    assert [s["status"] for s in sent] == ["error", "error", "error", "ok"]
    assert [attributes(s)["job_id"] for s in sent] == ["21", "22", "23", "24"]
    assert all("run_id" in attributes(s) for s in sent[:3])


async def test_a_job_dead_at_once_says_dead_whatever_the_dead_hook_does(
    new_doc: Callable[[], Awaitable[UUID]], sessions_for: SessionsFor
) -> None:
    """The span's `dead` comes from the runner's own decision, not from `capture_dead`: a
    runner given another `on_dead` hook still says `dead`, and the hook is called once."""
    transport = start("worker")
    called: list[str] = []

    async def bad(job: StageJob) -> StageResult:
        raise PermanentError("not a receipt")

    runner = ReportingStageRunner(
        "parse",
        bad,
        sessions_for("parse_driver"),
        NO_WAIT,
        on_dead=lambda exc: called.append(type(exc).__name__),
    )
    with pytest.raises(PermanentError):
        await runner.run(JobInfo(None, 1), TENANT_A, await new_doc(), 1)
    assert called == ["PermanentError"]
    assert _outcomes(transport) == [(1, "dead")]
    assert transport.events() == []  # the replaced hook reported nothing


async def test_a_job_that_raises_before_a_stage_run_says_failed(
    new_doc: Callable[[], Awaitable[UUID]], sessions_for: SessionsFor
) -> None:
    """Negative: a document not visible under the job's tenant raises before any stage run
    exists, so nothing was recorded `retrying` or `dead`: the span says `failed`."""
    transport = start("worker")

    async def work(job: StageJob) -> StageResult:
        raise AssertionError("never called")

    runner = ReportingStageRunner("parse", work, sessions_for("parse_driver"), NO_WAIT)
    with pytest.raises(PermanentError, match="not visible"):
        await runner.run(JobInfo(None, 1), TENANT_B, await new_doc(), 1)
    assert _outcomes(transport) == [(1, "failed")]


async def test_a_failure_that_could_not_be_recorded_says_failed(
    new_doc: Callable[[], Awaitable[UUID]],
    sessions_for: SessionsFor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Negative: the runner decided `retrying`, but recording it raised (here a broken fence
    read): what comes out of the run is not the failure it decided on, so the span does not
    claim `retrying` and says `failed`."""
    transport = start("worker")

    async def slow(job: StageJob) -> StageResult:
        raise TimeoutError("slow")

    async def broken(*args: Any) -> bool:
        raise RuntimeError("fence read failed")

    runner = ReportingStageRunner("parse", slow, sessions_for("parse_driver"), NO_WAIT)
    doc_id = await new_doc()
    monkeypatch.setattr(StageRunner, "_hold_run", broken)
    with pytest.raises(RuntimeError, match="fence read failed"):
        await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1)
    assert _outcomes(transport) == [(1, "failed")]


async def test_concurrent_jobs_keep_their_own_decisions(
    new_doc: Callable[[], Awaitable[UUID]], sessions_for: SessionsFor
) -> None:
    """One runner serves concurrent jobs: one job's failure decision never names another's
    outcome (a context variable per job, not a field on the runner)."""
    transport = start("worker")
    first, second = await new_doc(), await new_doc()
    release = asyncio.Event()

    async def work(job: StageJob) -> StageResult:
        if job.document.id == first:
            await release.wait()
            return StageResult("parsed")
        release.set()
        raise PermanentError("not a receipt")

    runner = ReportingStageRunner("parse", work, sessions_for("parse_driver"), NO_WAIT)
    ok, dead = await asyncio.gather(
        runner.run(JobInfo(31, 1), TENANT_A, first, 1),
        runner.run(JobInfo(32, 1), TENANT_A, second, 1),
        return_exceptions=True,
    )
    assert ok is Outcome.SUCCEEDED and isinstance(dead, PermanentError)
    by_job = {attributes(s)["job_id"]: attributes(s)["outcome"] for s in segments(transport)}
    assert by_job == {"31": "succeeded", "32": "dead"}


def test_the_hourly_cap_applies_to_traces() -> None:
    transport = start("worker", sentry_max_traces_per_hour=1)
    for _ in range(3):
        with observability.stage_span("parse", uuid4(), 1):
            pass
    assert len(segments(transport)) == 1


def test_scrub_span_drops_unknown_fields_and_keeps_no_value() -> None:
    doc_text = f"TOTAL {uuid4()}"
    filename = f"receipt-{uuid4()}.pdf"
    secret = "whsec_" + secrets.token_hex(8)
    document_id = str(uuid4())
    # Never executed: the scrubber's input, a statement with values written into it.
    sql = (
        f"SELECT id FROM documents WHERE filename = '{filename}' AND size_bytes > 4096 "  # noqa: S608
        f"AND note = $q${doc_text}$q$ AND id = %(id)s /* {secret} */ -- {doc_text}\nLIMIT 2"
    )
    query = observability.scrub_span(
        {
            "name": sql,
            "is_segment": False,
            "attributes": {
                "sentry.op": "db",
                "db.query.text": sql,
                "db.params": {"id": document_id},
                "db.system.name": "postgresql",
            },
        }
    )
    expected = (
        "SELECT id FROM documents WHERE filename = '?' AND size_bytes > ? "
        "AND note = $?$ AND id = %(id)s" + " " * 4 + "\nLIMIT ?"
    )
    assert query["name"] == expected
    assert query["attributes"] == {
        "sentry.op": "db",
        "db.query.text": expected,
        "db.system.name": "postgresql",
    }

    other = observability.scrub_span(
        {
            "name": f"GET /documents/{document_id}?q={filename}",
            "is_segment": False,
            "attributes": {
                "sentry.op": "gen_ai.chat",
                "gen_ai.request.model": "m:1",
                "gen_ai.request.messages": doc_text,
                "gen_ai.response.text": doc_text,
                "gen_ai.input.messages": doc_text,
                "db.query.text": doc_text,
                "tenant_id": str(TENANT_A),
                "url.query": f"q={filename}",
                "http.request.header.cookie": secret,
                "user_agent.original": filename,
                "client.address": "203.0.113.7",
                "custom.field": doc_text,
                "sentry.segment.name": f"/documents/{document_id}?q={filename}",
            },
        }
    )
    assert other["name"] == "GET /documents/{id}"
    assert other["attributes"] == {
        "sentry.op": "gen_ai.chat",
        "gen_ai.request.model": "m:1",
        "sentry.segment.name": "/documents/{id}",
    }

    unrouted = observability.scrub_span(
        {
            "name": f"/receipts/{filename}",
            "is_segment": True,
            "attributes": {"sentry.op": "http.server", "sentry.segment.name.source": "url"},
        }
    )
    assert unrouted["name"] == observability.UNROUTED

    update_sql = f"UPDATE documents SET filename = '{filename}'"  # noqa: S608 (never run)
    crumb = observability.scrub_breadcrumb({"category": "query", "message": update_sql})
    assert crumb == {"category": "query", "message": "UPDATE documents SET filename = '?'"}
    for value in (doc_text, filename, secret, str(TENANT_A), "203.0.113.7"):
        assert value not in json.dumps([query, other, unrouted, crumb])


def test_an_ollama_http_span_keeps_no_tailnet_or_lan_address() -> None:
    """The extract worker's httpx span for Ollama is named after the GPU machine's URL: its
    tailnet address (or a LAN one) is replaced in the name, `server.address` and `url.full`, as
    the probe and the eval never record it. Loopback and public addresses are kept."""
    tailnet, lan = "100.101.102.103", "192.168.1.5"
    span = observability.scrub_span(
        {
            "name": f"POST http://{tailnet}:11434",
            "is_segment": False,
            "attributes": {
                "sentry.op": "http.client",
                "server.address": tailnet,
                "server.port": 11434,
                "url.full": f"http://{tailnet}:11434/api/chat",
                "http.request.method": "POST",
            },
        }
    )
    assert span["name"] == "POST http://[address]:11434"
    assert span["attributes"] == {
        "sentry.op": "http.client",
        "server.address": "[address]",
        "server.port": 11434,
        "url.full": "http://[address]:11434",
        "http.request.method": "POST",
    }
    text = observability.clean_text(
        f"GET http://{lan}:11434 via [fd7a:115c:a1e0::1234] and 10.1.2.3, not"
        " http://127.0.0.1:8000 or 203.0.113.7 or docling-2.159.2"
    )
    assert text == (
        "GET http://[address]:11434 via [address] and [address], not"
        " http://127.0.0.1:8000 or 203.0.113.7 or docling-2.159.2"
    )


def test_an_event_that_is_not_an_error_is_never_sent() -> None:
    observability._budget.reset(5)
    transaction = {"type": "transaction", "transaction": "/documents/{document_id}", "spans": []}
    assert observability._before_send(transaction, {}) is None  # type: ignore[arg-type]
    assert observability._before_send({"level": "error"}, {}) is not None


async def test_a_gemini_call_span_carries_neither_its_key_nor_its_prompt() -> None:
    transport = start("worker")
    key = "AIza" + secrets.token_hex(18)[:35]
    doc_text = f"TOTAL {uuid4()}"

    def reply(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-goog-api-key"] == key  # the call itself is made with it
        part = {"text": json.dumps({"total": doc_text})}
        body = {
            "candidates": [{"content": {"parts": [part]}, "finishReason": "STOP"}],
            "modelVersion": "gemini-test-001",
        }
        return httpx.Response(200, json=body)

    model = GeminiProvider(
        ProviderConfig(
            name="gemini-test",
            kind="gemini",
            model="gemini-test-001",
            base_url="https://gemini.test",
            allows_human_review=True,
            timeout_s=5.0,
            max_output_tokens=64,
        ),
        SecretStr(key),
        transport=httpx.MockTransport(reply),
    )
    with observability.stage_span("extract", uuid4(), 1):
        await model.complete(ModelRequest(prompt=doc_text, schema={}))

    names = {s["name"] for s in transport.spans()}
    assert names == {"extract", "chat gemini-test-001", "POST https://gemini.test"}
    everything = transport.everything()
    for value in (key, doc_text, "generateContent", "x-goog-api-key"):
        assert value not in everything


async def test_object_store_calls_are_spans_named_after_bucket_never_key(
    store_for: Callable[[str], Any],
) -> None:
    """Follow-up 234: each store call is a child span of its job, named after the operation and
    bucket; the key (tenant ID and hash) is on no span."""
    from intake_api.blobstore import ARTEFACTS, BlobNotFoundError, blob_key, sha256_hex

    transport = start("worker")
    store, reader = store_for("parse_driver"), store_for("extract")
    tenant = uuid4()
    data = b"span " + uuid4().bytes
    digest = sha256_hex(data)
    key = blob_key(tenant, digest)
    missing = blob_key(tenant, sha256_hex(b"never stored " + uuid4().bytes))
    with observability.stage_span("parse", uuid4(), 1):
        await store.put(ARTEFACTS, key, data, "application/octet-stream")
        assert await reader.get(ARTEFACTS, key) == data
        assert await reader.exists(ARTEFACTS, key)
        assert b"".join([c async for c in reader.stream(ARTEFACTS, key, max_bytes=1024)]) == data
        with pytest.raises(BlobNotFoundError):
            await reader.get(ARTEFACTS, missing)

    spans = transport.spans()
    job = next(s for s in spans if s["is_segment"])
    children = [s for s in spans if not s["is_segment"]]
    assert sorted(s["name"] for s in children) == [
        "get artefacts",
        "get artefacts",
        "head artefacts",
        "put artefacts",
        "stream artefacts",
    ]
    for span in children:
        attrs = attributes(span)
        assert attrs["sentry.op"] == "http.client"
        assert attrs["store.bucket"] == ARTEFACTS
        assert span["trace_id"] == job["trace_id"]
    everything = transport.everything()
    for value in (str(tenant), digest, key, missing.rsplit("/", 1)[-1]):
        assert value not in everything


def test_a_store_span_refuses_an_operation_outside_its_list() -> None:
    """Refused with Sentry off too, so a wrong name fails in every test run, not only in a
    process with a DSN."""
    for on in (False, True):
        if on:
            start("worker")
        with (
            pytest.raises(ValueError, match="unknown object-store operation"),
            observability.store_span("delete everything", "uploads"),
        ):
            pass
    observability.reset_for_tests()
    with observability.store_span("get", "uploads"):  # off: a listed operation is a no-op
        pass


def traced_app() -> FastAPI:
    """`http_app`'s routes on the API's own app class, whose trace-header gate runs outside
    Sentry's ASGI wrapper (follow-up 236)."""
    from intake_api.app import IntakeApp

    app = IntakeApp()
    app.add_middleware(observability.SentryContext)
    app.add_middleware(logs.RequestContext)

    @app.get("/documents/{document_id}")
    async def read(document_id: UUID) -> dict[str, str]:
        return {"ok": "yes"}

    return app


def forged_headers(trace_id: str) -> dict[str, str]:
    """A trace that asks to be sampled whatever the rate: a sample draw below any rate."""
    return {
        "sentry-trace": f"{trace_id}-{secrets.token_hex(8)}-1",
        "baggage": f"sentry-trace_id={trace_id},sentry-sampled=true,sentry-sample_rand=0.000001",
        "traceparent": f"00-{trace_id}-{secrets.token_hex(8)}-01",
    }


async def test_only_a_trusted_peer_continues_a_trace_or_picks_its_sample_draw() -> None:
    """Follow-up 236: at a rate where nothing should be sampled, a client's forged baggage
    draw no longer gets its requests traced; the web server's address (loopback by default)
    still continues its own trace."""
    transport = start("api", sentry_traces_sample_rate=0.00001)
    web, foreign = secrets.token_hex(16), secrets.token_hex(16)
    trusted = httpx.ASGITransport(app=traced_app(), client=("127.0.0.1", 50000))
    outside = httpx.ASGITransport(app=traced_app(), client=("203.0.113.7", 50000))
    async with httpx.AsyncClient(transport=outside, base_url="http://127.0.0.1") as client:
        for _ in range(5):
            response = await client.get(f"/documents/{uuid4()}", headers=forged_headers(foreign))
            assert response.status_code == 200
    assert segments(transport) == []
    async with httpx.AsyncClient(transport=trusted, base_url="http://127.0.0.1") as client:
        await client.get(f"/documents/{uuid4()}", headers=forged_headers(web))
    [continued] = segments(transport)
    assert continued["trace_id"] == web


async def test_with_no_trusted_peers_no_caller_continues_a_trace() -> None:
    transport = start("api", sentry_trace_peers=[])
    incoming = secrets.token_hex(16)
    asgi = httpx.ASGITransport(app=traced_app(), client=("127.0.0.1", 50000))
    async with httpx.AsyncClient(transport=asgi, base_url="http://127.0.0.1") as client:
        await client.get(f"/documents/{uuid4()}", headers=forged_headers(incoming))
    [segment] = segments(transport)  # rate 1: traced, but as a trace of its own
    assert segment["trace_id"] != incoming


def test_the_trace_gate_keeps_other_headers_and_is_off_without_sentry() -> None:
    scope: dict[str, Any] = {
        "type": "http",
        "client": ("198.51.100.2", 1),
        "headers": [(b"sentry-trace", b"x"), (b"BAGGAGE", b"y"), (b"accept", b"*/*")],
    }
    assert observability.gate_trace_headers(scope) is scope  # Sentry is off
    start("api")
    assert observability.gate_trace_headers(scope)["headers"] == [(b"accept", b"*/*")]
    mapped = {**scope, "client": ("::ffff:127.0.0.1", 1)}  # loopback over a dual-stack socket
    assert observability.gate_trace_headers(mapped) is mapped
    for odd in (None, ("/run/intake.sock", None)):
        assert observability.gate_trace_headers({**scope, "client": odd})["headers"] == [
            (b"accept", b"*/*")
        ]
    with pytest.raises(ValidationError):
        SentrySettings(sentry_trace_peers=["web.example"])
    # A configured IPv4-mapped peer is its IPv4 address, as requests are compared.
    mapped_peer = SentrySettings(sentry_trace_peers=["::ffff:192.0.2.5"])
    assert [str(p) for p in mapped_peer.sentry_trace_peers] == ["192.0.2.5"]
    start("api", sentry_trace_peers=["::ffff:192.0.2.5"])
    from_web = {**scope, "client": ("192.0.2.5", 1)}
    assert observability.gate_trace_headers(from_web) is from_web


def test_the_api_app_gates_trace_headers() -> None:
    from intake_api.app import IntakeApp

    assert isinstance(create_app(api_settings()), IntakeApp)
