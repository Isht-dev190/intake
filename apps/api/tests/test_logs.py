"""Structured logs (S7.2): the JSON line, the correlation context across await, tasks and
threads, the API's request id and route document id, the stage job's fields, and the redaction
backstop."""

import asyncio
import importlib.util
import io
import json
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from fastapi import FastAPI
from sqlalchemy import insert

from intake_api import logs
from intake_api.queue import JobInfo, RetryPolicy, enqueue
from intake_api.schema import documents
from intake_api.stages import NewArtefact, Outcome, StageJob, StageResult, StageRunner
from intake_api.tenancy import tenant_session
from tests.conftest import TENANT_A, SessionsFor

DOC = UUID("0d0c0000-0000-4000-8000-000000000001")
NO_WAIT = RetryPolicy(max_attempts=3, base_s=0, cap_s=0)
probe = logging.getLogger("tests.logs")


@contextmanager
def captured(fmt: logs.LogFormat = "json") -> Iterator[io.StringIO]:
    """What the process handler would write, for records at INFO and above from any logger."""
    stream = io.StringIO()
    handler = logs.handler(fmt, stream)
    root = logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    try:
        yield stream
    finally:
        root.removeHandler(handler)
        root.setLevel(level)


def lines(stream: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


# -- the line -------------------------------------------------------------------------------


def test_a_json_line_has_the_fixed_fields_and_extras() -> None:
    with captured() as out:
        probe.info("parsed %d pages", 2, extra={"queue": "parse", "attempt": 3})
    [line] = lines(out)
    assert list(line)[:4] == ["ts", "level", "logger", "message"]
    assert line["level"] == "INFO" and line["logger"] == "tests.logs"
    assert line["message"] == "parsed 2 pages"
    assert line["ts"].endswith("Z") and datetime.fromisoformat(line["ts"]).utcoffset() is not None
    assert line["queue"] == "parse" and line["attempt"] == 3
    # Negative: nothing bound, so no context field is invented.
    assert not set(logs.CONTEXT_FIELDS) & set(line)


def test_an_exception_is_one_line_with_its_traceback() -> None:
    with captured() as out:
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            probe.exception("stage failed")
    assert len(out.getvalue().splitlines()) == 1
    [line] = lines(out)
    assert "RuntimeError: boom" in line["exc"] and "Traceback" in line["exc"]


def test_text_format_appends_the_context() -> None:
    with captured("text") as out, logs.bound(document_id=DOC, stage="parse"):
        probe.info("hello")
    text = out.getvalue()
    assert " INFO tests.logs hello [document_id=" in text
    assert f"document_id={DOC} stage=parse]" in text


# -- the context ----------------------------------------------------------------------------


async def _log_soon(message: str) -> None:
    await asyncio.sleep(0)
    probe.info(message)


async def test_context_follows_await_tasks_and_to_thread() -> None:
    with captured() as out:
        with logs.bound(document_id=DOC, stage="extract"):
            await asyncio.sleep(0)
            probe.info("after await")
            await asyncio.create_task(_log_soon("in a task"))
            await asyncio.to_thread(probe.info, "in a thread")
            logs.bind(run_id="r-1")
            probe.info("after bind")
        probe.info("after the block")
    got = {line["message"]: line for line in lines(out)}
    for message in ("after await", "in a task", "in a thread", "after bind"):
        assert got[message]["document_id"] == str(DOC), message
        assert got[message]["stage"] == "extract", message
    assert got["after bind"]["run_id"] == "r-1"
    # Negative: the block's fields, `bind`'s included, end with it.
    assert "document_id" not in got["after the block"] and "run_id" not in got["after the block"]
    assert logs.current() == {}


def test_an_extra_field_wins_over_the_context() -> None:
    with captured() as out, logs.bound(stage="parse"):
        probe.info("x", extra={"stage": "extract"})
    assert lines(out)[0]["stage"] == "extract"


def test_only_known_context_fields_can_be_bound() -> None:
    with pytest.raises(ValueError, match="filename"), logs.bound(filename="r.png"):
        pass
    with pytest.raises(ValueError, match="filename"):
        logs.bind(filename="r.png")


# -- redaction ------------------------------------------------------------------------------

SECRETS = {
    # Fake values, assembled at run time so no secret-shaped literal sits in the source.
    "whsec_" + "c2VjcmV0LXNpZ25pbmcta2V5LWJ5dGVzLTMy/+=": "whsec_[redacted]",
    "intk_" + "a" * 26 + "_" + "b" * 52: "intk_[redacted]",
    "ises_abcDEF123-_xyz": "ises_[redacted]",
    "Bearer eyJhbGciOi.JIUzI1N-iJ9~": "Bearer [redacted]",
    "AIza" + "x" * 35: "[redacted]",
    "postgresql+psycopg://api:" + "hunter2pass@127.0.0.1:5432/intake": (
        "postgresql+psycopg://api:[redacted]@127.0.0.1:5432/intake"
    ),
    "https://hooks.example/in?token=t0ps3cret&x=1": "https://hooks.example/in?token=[redacted]&x=1",
    # Google OAuth tokens and the `AQ.` key form (review of 2026-12-26), and an authorization
    # code and state in a callback URL.
    "ya29." + "a0AfB_synthetic-access.token": "ya29.[redacted]",
    "1//" + "0gSyntheticRefresh-token_value": "1//[redacted]",
    "AQ." + "Zq4WsyntheticKeyValue_0123456789": "AQ.[redacted]",
    "/cb?state=" + "aa.bb&code=" + "4/0Asynthcode&scope=x": (
        "/cb?state=[redacted]&code=[redacted]&scope=x"
    ),
}
SECRET_PARTS = (
    "c2VjcmV0",
    "b" * 52,
    "abcDEF123",
    "eyJhbGciOi",
    "x" * 35,
    "hunter2pass",
    "t0ps3cret",
)


@pytest.mark.parametrize(("secret", "redacted"), SECRETS.items())
def test_redact_replaces_each_secret_shape(secret: str, redacted: str) -> None:
    assert logs.redact(f"value {secret} end") == f"value {redacted} end"
    assert logs.redact(redacted) == redacted  # a second pass changes nothing


# Follow-up 158: the one case list both redaction copies run (apps/web/scripts/sentry.test.mjs
# reads it too), so the API's patterns and the web's are checked against each other.
REDACTION_CASES = Path(__file__).parent / "data" / "redaction-cases.json"
_REPEAT = re.compile(r"<(.)\*(\d+)>")


def _expand(text: str) -> str:
    """`<c*n>` in the case file is the character c repeated n times."""
    return _REPEAT.sub(lambda m: m[1] * int(m[2]), text)


def _redaction_cases() -> list[Any]:
    cases = json.loads(REDACTION_CASES.read_text(encoding="utf-8"))["cases"]
    return [pytest.param(_expand(c["input"]), _expand(c["expected"]), id=c["why"]) for c in cases]


@pytest.mark.parametrize(("text", "expected"), _redaction_cases())
def test_redact_matches_the_shared_cases(text: str, expected: str) -> None:
    assert logs.redact(text) == expected
    assert logs.redact(expected) == expected  # a second pass changes nothing


def test_shared_cases_cover_both_sides_of_each_google_shape() -> None:
    # Each Google shape has a case it redacts and a near miss it leaves alone.
    cases = json.loads(REDACTION_CASES.read_text(encoding="utf-8"))["cases"]
    for prefix in ("AIza", "1//", "AQ."):
        hits = [c for c in cases if prefix in c["input"] and c["input"] != c["expected"]]
        misses = [c for c in cases if prefix in c["input"] and c["input"] == c["expected"]]
        assert hits and misses, prefix


def test_redact_leaves_ordinary_values_alone() -> None:
    ordinary = "https://hooks.example:8443/in?id=5 doc 0d0c0000 intk prefix abcd1234 whsec_"
    assert logs.redact(ordinary) == ordinary


def _module_logging_its_stack(tmp_path: Path, secret: str) -> Any:
    """A module whose logging line carries `secret` in its source text, so the stack a record
    takes with `stack_info=True` holds it. Written at run time: no secret literal in the repo."""
    path = tmp_path / "stack_probe.py"
    path.write_text(
        f"def go(log):\n    log.warning('in the stack', stack_info=True)  # {secret}\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("stack_probe", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("fmt", ["json", "text"])
def test_no_secret_reaches_the_output_wherever_it_is_put(
    fmt: logs.LogFormat, tmp_path: Path
) -> None:
    secrets = list(SECRETS)
    stack_probe = _module_logging_its_stack(tmp_path, secrets[2])
    with captured(fmt) as out:
        probe.warning("key %s in the message " + secrets[1], secrets[0])
        probe.warning(
            "in an extra",
            extra={"endpoint_url": secrets[6], "auth": secrets[3], "google": secrets[4]},
        )
        # Not a string: only the pass over the finished line sees inside it.
        probe.warning("in a dict extra", extra={"target": {"dsn": secrets[5], "n": 1}})
        try:
            raise ValueError(f"connect failed: {secrets[5]}")
        except ValueError:
            probe.exception("in a traceback")
        stack_probe.go(probe)
    text = out.getvalue()
    if fmt == "json":
        assert "stack_probe.py" in lines(out)[-1]["stack"]  # the stack was written, redacted
    else:
        assert "stack_probe.py" in text
    for part in SECRET_PARTS:
        assert part not in text, part
    assert "[redacted]" in text
    if fmt == "json":
        assert len(lines(out)) == 5  # still one valid JSON object per record


class _Unprintable:
    def __str__(self) -> str:
        raise RuntimeError("no str")


@contextmanager
def alone(fmt: logs.LogFormat = "json") -> Iterator[tuple[logging.Logger, io.StringIO]]:
    """A logger with only the process handler: pytest's own capture handler re-raises logging
    errors, so it is kept out of the tests about them."""
    stream = io.StringIO()
    log = logging.getLogger("tests.logs.alone")
    log.handlers, log.propagate = [logs.handler(fmt, stream)], False
    log.setLevel(logging.INFO)
    try:
        yield log, stream
    finally:
        log.handlers, log.propagate = [], True
        log.setLevel(logging.NOTSET)


@pytest.mark.parametrize("fmt", ["json", "text"])
def test_a_bad_log_call_never_raises_at_the_call_site(fmt: logs.LogFormat) -> None:
    # A handler runs its filters outside the try that sends emit errors to handleError, so an
    # error in the redaction filter would raise here, in the code that logs.
    with alone(fmt) as (log, out), logs.bound(stage="parse"):
        log.info("two %s %s", "one")  # noqa: PLE1206 (too few arguments, on purpose)
        log.info("obj %s", _Unprintable())  # an argument whose __str__ fails
        log.info("fine")
    text = out.getvalue().splitlines()
    assert len(text) == 3
    assert "unformattable log record (TypeError) from tests.logs.alone:" in text[0]
    assert "unformattable log record (RuntimeError) from tests.logs.alone:" in text[1]
    if fmt == "json":
        first, second, fine = lines(out)
        assert first["stage"] == "parse" and first["level"] == "INFO"  # context kept
        assert second["stage"] == "parse" and fine["message"] == "fine"
    # Negative: the original record, which other handlers see, is untouched.
    record = logging.LogRecord("x", logging.INFO, __file__, 7, "a %s %s", ("b",), None)
    clean = logs.RedactFilter().filter(record)
    assert isinstance(clean, logging.LogRecord) and clean.args is None
    assert record.args == ("b",) and record.msg == "a %s %s"


def test_an_unformattable_traceback_never_raises() -> None:
    class Odd(Exception):
        def __str__(self) -> str:
            raise RuntimeError("no str")

    with alone() as (log, out):
        try:
            raise Odd
        except Odd:
            log.exception("failed")
    [line] = lines(out)
    assert line["message"] == "failed" or line["message"].startswith("unformattable log record")


def test_redaction_does_not_change_the_record_other_handlers_see() -> None:
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "token %s", ("ises_abc",), None)
    clean = logs.RedactFilter().filter(record)
    assert isinstance(clean, logging.LogRecord) and clean.getMessage() == "token ises_[redacted]"
    assert record.getMessage() == "token ises_abc"


# -- setup ----------------------------------------------------------------------------------


def test_configure_installs_one_handler_only_on_a_bare_root() -> None:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    try:
        logs.configure(logging.INFO, "json")  # pytest's handlers are there: left alone
        assert root.handlers == handlers
        root.handlers = []
        logs.configure(logging.WARNING, "text")
        [installed] = root.handlers
        assert isinstance(installed.formatter, logs.TextFormatter)
        assert root.level == logging.WARNING
        assert logging.getLogger("httpx").level == logging.WARNING
    finally:
        root.handlers = handlers
        root.setLevel(level)


def test_log_format_is_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import ValidationError

    from intake_api.settings import Settings

    assert Settings().log_format == "json"
    monkeypatch.setenv("INTAKE_LOG_FORMAT", "text")
    assert Settings().log_format == "text"
    monkeypatch.setenv("INTAKE_LOG_FORMAT", "yaml")
    with pytest.raises(ValidationError):
        Settings()


# -- the API --------------------------------------------------------------------------------


def _probe_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(logs.RequestContext)

    @app.get("/documents/{document_id}")
    async def doc(document_id: str) -> dict[str, str]:
        probe.info("route ran")
        await asyncio.to_thread(probe.info, "route thread")
        return {}

    @app.get("/plain")
    def plain() -> dict[str, str]:  # a sync route runs in the threadpool
        probe.info("plain ran")
        return {}

    return app


def _http(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1")


async def test_a_request_binds_its_id_and_the_route_document_id() -> None:
    with captured() as out:
        async with _http(_probe_app()) as http:
            first = await http.get(f"/documents/{DOC}")
            second = await http.get("/plain")
    first_id, second_id = first.headers["x-request-id"], second.headers["x-request-id"]
    assert len(first_id) == 32 and first_id != second_id
    got = {line["message"]: line for line in lines(out)}
    for message in ("route ran", "route thread"):
        assert got[message]["request_id"] == first_id and got[message]["document_id"] == str(DOC)
    # Negative: nothing carries over to the next request.
    assert got["plain ran"]["request_id"] == second_id and "document_id" not in got["plain ran"]
    assert logs.current() == {}


async def test_a_path_that_is_not_a_uuid_gives_no_document_id() -> None:
    with captured() as out:
        async with _http(_probe_app()) as http:
            await http.get("/documents/not-a-uuid")
    [ran, _thread] = lines(out)
    assert "document_id" not in ran and "request_id" in ran


async def test_an_upstream_request_id_is_echoed_only_if_well_formed() -> None:
    async with _http(_probe_app()) as http:
        kept = await http.get("/plain", headers={"X-Request-ID": "edge-01.abc_DEF"})
        assert kept.headers["x-request-id"] == "edge-01.abc_DEF"
        for bad in ("has spaces in it", "x" * 65, 'quote"d', "tab\tvalue"):
            replaced = await http.get("/plain", headers={"X-Request-ID": bad})
            echoed = replaced.headers["x-request-id"]
            assert echoed != bad and len(echoed) == 32, bad
        assert len(replaced.headers.get_list("x-request-id")) == 1


async def test_the_app_echoes_a_request_id_even_for_a_refused_host(
    client: httpx.AsyncClient,
) -> None:
    live = await client.get("/healthz/live", headers={"X-Request-ID": "probe-1"})
    assert live.headers["x-request-id"] == "probe-1"
    refused = await client.get("/healthz/live", headers={"Host": "evil.example"})
    assert refused.status_code == 400 and len(refused.headers["x-request-id"]) == 32


# -- a stage job ----------------------------------------------------------------------------


async def _new_doc(sessions_for: SessionsFor) -> UUID:
    digest = uuid4().hex * 2
    async with tenant_session(sessions_for("api"), TENANT_A) as session, session.begin():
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


async def test_a_stage_job_logs_carry_the_document_and_run(
    sessions_for: SessionsFor, admin_sql: psycopg.Connection
) -> None:
    doc_id = await _new_doc(sessions_for)

    async def work(job: StageJob) -> StageResult:
        await asyncio.to_thread(probe.info, "parsing")  # as a model or parser call would log
        digest = uuid4().hex * 2
        key = f"{job.document.tenant_id}/{digest}"
        return StageResult("parsed", [NewArtefact("parsed_text", "test-parser", key, digest, 5)])

    runner = StageRunner("parse", work, sessions_for("parse_driver"), NO_WAIT)
    with captured() as out:
        assert await runner.run(JobInfo(41, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
        probe.info("after the job")
    got = {line["message"]: line for line in lines(out)}
    row = admin_sql.execute(
        "SELECT id FROM stage_runs WHERE document_id = %s", (doc_id,)
    ).fetchone()
    assert row is not None
    run_id = row[0]
    for message in ("parsing", "stage job succeeded"):
        line = got[message]
        assert line["document_id"] == str(doc_id) and line["tenant_id"] == str(TENANT_A)
        assert line["stage"] == "parse" and line["job_id"] == "41", message
        assert line["run_id"] == str(run_id), message
    # Negative: the job's fields end with it.
    assert not set(logs.CONTEXT_FIELDS) & set(got["after the job"])


# -- uvicorn's access line (review of 2026-12-26) ---------------------------------------------


def _access_line(path: str, query: bytes) -> None:
    """The record uvicorn's HTTP protocol logs for a request, with its own arguments."""
    from uvicorn.protocols.utils import get_client_addr, get_path_with_query_string

    client = ("127.0.0.1", 50000)
    scope: Any = {"raw_path": path.encode(), "query_string": query, "client": client}
    logging.getLogger(logs.ACCESS_LOGGER).info(
        '%s - "%s %s HTTP/%s" %d',
        get_client_addr(scope),
        "GET",
        get_path_with_query_string(scope),
        "1.1",
        200,
    )


@pytest.mark.parametrize("fmt", ["json", "text"])
def test_the_access_line_never_carries_a_query_string(fmt: logs.LogFormat) -> None:
    """The Drive callback's query carries the authorization code and the state (which names the
    tenant); `GET /documents?q=` carries search text. The path and status stay."""
    code, state = "4/0Asynthetic-auth-code", "0d0c" + "0" * 28 + ".synthetic-state-value"
    logs.quiet_third_party()
    with captured(fmt) as out:
        _access_line(
            "/integrations/google-drive/callback",
            f"state={state}&code={code}&scope=drive".encode(),
        )
        _access_line("/documents", b"q=a+person%27s+search")
    text = out.getvalue()
    for part in (code, "synthetic-auth-code", state, "synthetic-state", "search", "?"):
        assert part not in text, part
    assert "GET /integrations/google-drive/callback HTTP/1.1" in text
    assert "GET /documents HTTP/1.1" in text


def test_the_access_filter_leaves_other_records_alone() -> None:
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "a %s?b", ("c?d",), None)
    assert logs.AccessQueryFilter().filter(record) and record.args == ("c?d",)
    logs.quiet_third_party()
    logs.quiet_third_party()  # once only, however often it is called
    access = logging.getLogger(logs.ACCESS_LOGGER)
    assert sum(isinstance(f, logs.AccessQueryFilter) for f in access.filters) == 1
