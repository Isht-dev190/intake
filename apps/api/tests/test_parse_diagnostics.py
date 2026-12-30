"""Why a parse failed, without the document (follow-up 144): each failure the driver can tell
apart maps to its own class (the stage run's `error_class`), a bounded content-free detail and
one structured log line. The parser's reply text never reaches the message, the traceback, the
stage run or the log. The parser is an `httpx.MockTransport`; Postgres is real for the stage
tests."""

import asyncio
import json
import logging
import traceback
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import psycopg
import pytest

from intake_api import parse
from intake_api.queue import JobInfo, PermanentError, is_transient
from intake_api.stages import StageRunner
from tests.conftest import TENANT_A
from tests.test_parse import (  # noqa: F401 (fixtures)
    CONTENT_TYPE,
    FakeParser,
    NewUpload,
    _ok,
    _reply,
    new_upload,
    runner_for,
)
from tests.test_queue import _runs

pytestmark = pytest.mark.anyio

# Stands in for document text the parser could echo back (a merchant name, a total).
MARKER = "SECRET-MERCHANT-7731"


def _error(status: int, message: str) -> httpx.Response:
    """A supervisor error reply, as `supervisor._error` builds it."""
    return httpx.Response(status, content=json.dumps({"error": message}).encode())


class _Unread(httpx.AsyncByteStream):
    """A body httpx can't pre-read (or decode) before the driver sees it."""

    def __init__(self, body: bytes) -> None:
        self.body = body

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.body


def _printed(exc: BaseException) -> str:
    return "".join(traceback.format_exception(exc))


async def _failure(reply: httpx.Response | Exception, **client: Any) -> parse.ParseFailure:
    with pytest.raises(parse.ParseFailure) as caught:
        await FakeParser(reply).client(**client).parse(b"x", CONTENT_TYPE)
    return caught.value


# (reply, class, detail, permanent)
REPLIES: dict[str, tuple[httpx.Response, type[parse.ParseFailure], str, bool]] = {
    "input too large": (
        _error(413, "bad length"),
        parse.ParseInputTooLarge,
        "the supervisor's length check",
        True,
    ),
    "type refused by the supervisor": (
        _error(415, "unsupported type"),
        parse.ParseUnsupportedType,
        "not a type the supervisor accepts",
        True,
    ),
    "type refused by the child": (
        _error(422, "unsupported content type"),
        parse.ParseUnsupportedType,
        "the child has no reader for this type",
        True,
    ),
    "unreadable": (
        _error(422, "the parser could not read this document"),
        parse.ParseUnreadableDocument,
        "conversion error",
        True,
    ),
    "unreadable after other stderr output": (
        _error(422, "WARNING docling: page 1\nthe parser could not read this document"),
        parse.ParseUnreadableDocument,
        "conversion error",
        True,
    ),
    "no pages": (_error(422, "no pages"), parse.ParseUnreadableDocument, "no pages", True),
    "too many pages": (
        _error(422, "too many pages"),
        parse.ParseTooManyPages,
        "over 25 pages",
        True,
    ),
    "too many pages after other stderr output": (
        _error(422, "Input document /tmp/document.pdf is not valid.\ntoo many pages"),
        parse.ParseTooManyPages,
        "over 25 pages",
        True,
    ),
    "refusal without a reason": (
        _error(422, "unsupported document"),
        parse.ParseUnreadableDocument,
        "no reason given",
        True,
    ),
    "unknown refusal": (
        _error(422, f"TOTAL 41.50 {MARKER}"),
        parse.ParseRefused,
        "reason not recognised",
        True,
    ),
    "supervisor time limit": (
        _error(504, "parse timed out"),
        parse.ParseTimedOut,
        "the supervisor's per-document time limit",
        False,
    ),
    "killed (memory limit)": (
        _error(500, "parser child exited -9"),
        parse.ParseChildKilled,
        "signal 9 (SIGKILL)",
        False,
    ),
    "segfault": (
        _error(500, "parser child exited -11"),
        parse.ParseChildFailed,
        "signal 11 (SIGSEGV)",
        False,
    ),
    "unknown signal": (
        _error(500, "parser child exited -63"),
        parse.ParseChildFailed,
        "signal 63 (unknown)",
        False,
    ),
    "exit code": (
        _error(500, "parser child exited 1"),
        parse.ParseChildFailed,
        "exit code 1",
        False,
    ),
    "child output over the cap": (
        _error(502, "parser output too large"),
        parse.ParseChildOutputTooLarge,
        "over the supervisor's output cap",
        False,
    ),
    "recycling": (
        _error(502, "parser recycling"),
        parse.ParserRecycling,
        "the container restarts after a failed cleanup",
        False,
    ),
    "500 with an unknown body": (_error(500, MARKER), parse.ParserHttpError, "", False),
    "400 short body": (_error(400, "short body"), parse.ParserHttpError, "", False),
    "500 that is not JSON": (
        httpx.Response(500, content=f"<html>{MARKER}</html>".encode()),
        parse.ParserHttpError,
        "",
        False,
    ),
    "500 deeply nested JSON": (
        httpx.Response(500, content=b"[" * 3000 + b"]" * 3000),
        parse.ParserHttpError,
        "",
        False,
    ),
    "500 with an oversized body": (
        _error(500, "parser child exited -9" + " " * parse.MAX_ERROR_BODY_BYTES),
        parse.ParserHttpError,
        "",
        False,
    ),
    "500 with an encoded body": (
        httpx.Response(
            500,
            headers={"content-encoding": "gzip"},
            stream=_Unread(json.dumps({"error": "parser child exited -9"}).encode()),
        ),
        parse.ParserHttpError,
        "",
        False,
    ),
}


@pytest.mark.parametrize("case", list(REPLIES.values()), ids=list(REPLIES))
async def test_each_parser_failure_maps_to_its_reason(
    case: tuple[httpx.Response, type[parse.ParseFailure], str, bool],
) -> None:
    reply, cls, detail, permanent = case
    exc = await _failure(reply)
    assert type(exc) is cls
    assert exc.detail == detail
    assert exc.status == reply.status_code
    assert str(reply.status_code) in str(exc)
    # The class decides retrying, as before: 413, 415 and 422 are permanent, the rest transient.
    assert isinstance(exc, PermanentError) is permanent
    assert is_transient(exc) is not permanent
    assert MARKER not in _printed(exc)


async def test_page_images_over_the_bound_are_named_as_the_cause() -> None:
    """The cause of the three dead documents in `eval-20261226-081234-447-91ec`: the parser
    answered, and the driver refused page images over `MAX_IMAGE_B64_CHARS`."""
    body = _reply()
    body["pages"][0]["image_png_b64"] = "A" * (parse.MAX_IMAGE_B64_CHARS + 4)
    exc = await _failure(_ok(body))
    assert type(exc) is parse.ParsePageImageTooLarge
    assert exc.detail == f"1 page image(s) over {parse.MAX_IMAGE_B64_CHARS} base64 characters"
    assert exc.status is None and not is_transient(exc)
    assert "failed validation" in str(exc)


async def test_a_validation_failure_names_fields_but_not_unknown_keys_or_values() -> None:
    body = _reply()
    body["text"] = 5
    body["pages"][1]["lines"][0][MARKER] = MARKER  # an extra key: its name is the parser's
    exc = await _failure(_ok(body))
    assert type(exc) is parse.ParseOutputInvalid
    assert exc.detail == "2 errors: extra_forbidden at pages.*.lines.*.?, string_type at text"
    assert exc.__cause__ is None and exc.__context__ is None
    assert MARKER not in _printed(exc)


async def test_a_validation_failure_with_many_kinds_is_cut_short() -> None:
    body = _reply()
    body["text"] = 5
    body["parser"] = {"name": 1, "version": 2, "ocr": 3}
    for page in body["pages"]:
        page["width"] = 0
        page["lines"][0]["confidence"] = 2
    exc = await _failure(_ok(body))
    assert type(exc) is parse.ParseOutputInvalid
    assert exc.detail.endswith(", 1 more")
    assert len(exc.detail) <= parse.MAX_DETAIL_CHARS


async def test_a_lost_connection_is_transient_and_names_the_transport_error() -> None:
    exc = await _failure(httpx.RemoteProtocolError("Server disconnected"))
    assert type(exc) is parse.ParserConnectionLost
    assert exc.detail == "RemoteProtocolError"
    assert is_transient(exc)


async def test_the_drivers_own_timeout_is_its_own_reason() -> None:
    async def drip() -> AsyncIterator[bytes]:
        while True:
            await asyncio.sleep(0.05)
            yield b" "

    exc = await _failure(httpx.Response(200, content=drip()), timeout_s=0.3)
    assert type(exc) is parse.ParseDriverTimedOut
    assert isinstance(exc, TimeoutError) and not isinstance(exc, parse.ParserNotReadyError)
    assert exc.detail == "over 0.3 s"
    assert is_transient(exc)


def test_a_detail_is_bounded_and_printable() -> None:
    exc = parse.ParseChildFailed("a\nb\x1b[31m" + "x" * 1000)
    assert "\n" not in exc.detail and "\x1b" not in exc.detail
    assert len(exc.detail) == parse.MAX_DETAIL_CHARS


# -- through the stage: the stage run and the log line -----------------------------------------


def _parse_failed_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage().startswith("parse failed:")]


async def test_a_killed_child_is_recorded_on_the_run_and_logged_with_its_reason(
    new_upload: NewUpload,  # noqa: F811
    runner_for: Callable[[FakeParser], StageRunner],  # noqa: F811
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    doc_id, _ = await new_upload()
    fake = FakeParser(_error(500, "parser child exited -9"))
    with caplog.at_level(logging.INFO), pytest.raises(parse.ParseChildKilled):
        await runner_for(fake).run(JobInfo(None, 1), TENANT_A, doc_id, 1)
    assert _runs(admin_sql, doc_id) == [(1, "parse", 1, "retrying", "ParseChildKilled")]
    (line,) = _parse_failed_lines(caplog)
    assert line.levelno == logging.WARNING
    fields = {k: getattr(line, k) for k in ("document_id", "error_class", "parse_detail")}
    assert fields == {
        "document_id": str(doc_id),
        "error_class": "ParseChildKilled",
        "parse_detail": "signal 9 (SIGKILL)",
    }
    assert getattr(line, "parser_status") == 500  # noqa: B009 (an `extra=` field)
    elapsed = getattr(line, "parse_elapsed_ms")  # noqa: B009
    assert isinstance(elapsed, int) and elapsed >= 0


@pytest.mark.parametrize(
    "reply,error_class",
    [
        (_error(422, f"could not read {MARKER} TOTAL 41.50"), "ParseRefused"),
        (_error(500, f"{MARKER}\n{{'level': 'ERROR'}}"), "ParserHttpError"),
        (_ok({**_reply(), MARKER: MARKER, "text": 7}), "ParseOutputInvalid"),
    ],
    ids=["refusal reason", "error body", "invalid reply"],
)
async def test_no_document_text_reaches_the_run_or_the_log(
    reply: httpx.Response,
    error_class: str,
    new_upload: NewUpload,  # noqa: F811
    runner_for: Callable[[FakeParser], StageRunner],  # noqa: F811
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    doc_id, _ = await new_upload()
    with caplog.at_level(logging.DEBUG), pytest.raises(parse.ParseFailure) as caught:
        await runner_for(FakeParser(reply)).run(JobInfo(None, 1), TENANT_A, doc_id, 1)
    assert type(caught.value).__name__ == error_class
    assert MARKER not in _printed(caught.value)
    (run,) = _runs(admin_sql, doc_id)
    assert run[4] == error_class
    assert _parse_failed_lines(caplog), "no parse failure line"
    for record in caplog.records:
        assert MARKER not in record.getMessage()
        assert all(MARKER not in str(value) for value in vars(record).values())
