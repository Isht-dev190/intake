"""The parse stage's trusted driver (1.4, ADR 0010): it reads the upload with the `parse_driver`
keys, sends it to the untrusted parser, validates the reply as untrusted data and stores the
artefacts. The parser is an `httpx.MockTransport`; Postgres and the object store are real."""

import asyncio
import base64
import json
import logging
import re
import tracemalloc
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from pydantic import ConfigDict, create_model
from sqlalchemy import insert
from sqlalchemy.exc import IntegrityError

from intake_api import parse
from intake_api.blobstore import ARTEFACTS, UPLOADS, S3BlobStore, blob_key, sha256_hex
from intake_api.parse import ParserClient, ParseStage
from intake_api.queue import JobInfo, PermanentError, enqueue
from intake_api.schema import documents
from intake_api.settings import Settings
from intake_api.stages import Outcome, StageRunner
from intake_api.tenancy import tenant_session
from intake_api.validate import layout_of
from tests.conftest import TENANT_A, SessionsFor
from tests.test_queue import NO_WAIT, _doc, _jobs, _runs

# Marked here as well as by conftest: anyio must see the marker before parametrize runs.
pytestmark = pytest.mark.anyio

BASE = "http://parser:8080"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
CONTENT_TYPE = "application/pdf"

Reply = httpx.Response | Exception


class FakeParser:
    """The parser supervisor's HTTP surface, scripted. `/ready` answers 200 once its script
    runs out; `/parse` answers its script in order. Every request is recorded."""

    def __init__(self, *parse_replies: Reply, ready: list[Reply] | None = None) -> None:
        self.parse_replies = list(parse_replies)
        self.ready_replies = list(ready or [])
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/ready":
            reply: Reply = self.ready_replies.pop(0) if self.ready_replies else httpx.Response(200)
        elif request.url.path == "/parse" and self.parse_replies:
            reply = self.parse_replies.pop(0)
        else:
            reply = httpx.Response(404)
        if isinstance(reply, Exception):
            raise reply
        if not isinstance(reply.stream, httpx.AsyncByteStream) or reply.is_stream_consumed:
            # httpx reads a bytes-content Response on construction; a reply off the network is
            # never pre-read, so hand the driver an unread stream of the same bytes and headers.
            reply = httpx.Response(
                reply.status_code, headers=reply.headers, stream=httpx.ByteStream(reply.content)
            )
        return reply

    def client(self, **overrides: Any) -> ParserClient:
        return ParserClient(BASE, poll_s=0, transport=httpx.MockTransport(self), **overrides)

    @property
    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]


def _png(n: int) -> bytes:
    return PNG_MAGIC + f"page {n}".encode() + bytes(range(16))


def _page(n: int, image: bytes | None = None) -> dict[str, Any]:
    return {
        "page": n,
        "width": 595.0,
        "height": 842.0,
        "lines": [
            {"text": f"TOTAL {n}.00", "bbox": [10.0, 20.5, 120.0, 40.0], "confidence": 0.93},
            {"text": "THANK YOU", "bbox": [10.0, 60.0, 90.0, 75.0]},
        ],
        "image_png_b64": base64.b64encode(image or _png(n)).decode(),
    }


def _reply(pages: int = 2) -> dict[str, Any]:
    return {
        "parser": {"name": "docling", "version": "2.0-test", "ocr": "tesseract 5"},
        "text": "\n".join(f"TOTAL {n}.00\nTHANK YOU" for n in range(1, pages + 1)),
        "pages": [_page(n) for n in range(1, pages + 1)],
    }


def _ok(body: dict[str, Any] | None = None) -> httpx.Response:
    return httpx.Response(200, content=json.dumps(body or _reply()).encode())


NewUpload = Callable[..., Awaitable[tuple[UUID, bytes]]]


@pytest.fixture
def new_upload(sessions_for: SessionsFor, store_for: Callable[[str], S3BlobStore]) -> NewUpload:
    """A document as the upload API leaves it: its bytes in `uploads` under `{tenant}/{sha256}`,
    its row and its parse job. `doc_sha256` and `key_sha256` break the match on purpose;
    `put=False` leaves the object out."""
    api = sessions_for("api")

    async def make(
        data: bytes | None = None,
        *,
        doc_sha256: str | None = None,
        key_sha256: str | None = None,
        put: bool = True,
    ) -> tuple[UUID, bytes]:
        data = data or b"%PDF-1.7\n" + uuid4().bytes + b"\n%%EOF\n"
        digest = sha256_hex(data)
        key = blob_key(TENANT_A, key_sha256 or digest)
        if put:
            await store_for("api").put(UPLOADS, key, data, CONTENT_TYPE)
        async with tenant_session(api, TENANT_A) as session, session.begin():
            doc_id: UUID = (
                await session.execute(
                    insert(documents)
                    .values(
                        tenant_id=TENANT_A,
                        source="upload",
                        filename="receipt.pdf",
                        content_type=CONTENT_TYPE,
                        size_bytes=len(data),
                        sha256=doc_sha256 or digest,
                        object_key=key,
                    )
                    .returning(documents.c.id)
                )
            ).scalar_one()
            await enqueue(session, "parse", doc_id, 1)
        return doc_id, data

    return make


@pytest.fixture
def runner_for(
    sessions_for: SessionsFor, store_for: Callable[[str], S3BlobStore]
) -> Callable[[FakeParser], StageRunner]:
    sessions = sessions_for("parse_driver")

    def make(fake: FakeParser, **client: Any) -> StageRunner:
        stage = ParseStage(store_for("parse_driver"), fake.client(**client))
        return StageRunner("parse", stage, sessions, NO_WAIT)

    return make


def _artefacts(admin: psycopg.Connection, doc_id: UUID) -> list[tuple[Any, ...]]:
    return admin.execute(
        "SELECT kind, page, producer, object_key, sha256, size_bytes, metadata, generation"
        " FROM artefacts WHERE document_id = %s ORDER BY kind, page",
        (doc_id,),
    ).fetchall()


async def _expect_dead(
    runner: StageRunner,
    admin: psycopg.Connection,
    doc_id: UUID,
    match: str | None = None,
    *,
    error_class: str,
) -> None:
    """One attempt, recorded as permanent with its diagnosed class (follow-up 144): the document
    is Failed and nothing was stored."""
    with pytest.raises(PermanentError, match=match):
        await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1)
    assert _doc(admin, doc_id) == ("received", "dead", "parse", 1)
    assert _runs(admin, doc_id) == [(1, "parse", 1, "dead", error_class)]
    assert _artefacts(admin, doc_id) == []
    assert [j[0] for j in _jobs(admin, doc_id)] == ["parse"]  # no extract job


# -- success ------------------------------------------------------------------------------


async def test_a_parsed_document_stores_text_layout_and_page_images_and_moves_on(
    new_upload: NewUpload,
    runner_for: Callable[[FakeParser], StageRunner],
    store_for: Callable[[str], S3BlobStore],
    admin_sql: psycopg.Connection,
) -> None:
    doc_id, data = await new_upload()
    fake = FakeParser(_ok())
    assert await runner_for(fake).run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED

    assert _doc(admin_sql, doc_id) == ("parsed", "ok", None, 1)
    assert _runs(admin_sql, doc_id) == [(1, "parse", 1, "succeeded", None)]
    assert [j[0] for j in _jobs(admin_sql, doc_id)] == ["parse", "extract"]
    # The parser got the upload's exact bytes and type, after it said it was ready.
    assert fake.paths == ["/ready", "/parse"]
    sent = fake.requests[1]
    assert (sent.method, sent.content, sent.headers["content-type"]) == ("POST", data, CONTENT_TYPE)

    rows = _artefacts(admin_sql, doc_id)
    assert [(r[0], r[1]) for r in rows] == [
        ("layout", None),
        ("page_image", 1),
        ("page_image", 2),
        ("parsed_text", None),
    ]
    reader = store_for("extract")  # the next stage reads them back
    stored: dict[tuple[str, int | None], bytes] = {}
    for kind, page, producer, key, digest, size, metadata, generation in rows:
        assert (producer, generation) == ("docling-2.0-test", 1)
        assert key == blob_key(TENANT_A, digest)
        body = await reader.get(ARTEFACTS, key)
        assert (sha256_hex(body), len(body)) == (digest, size)
        assert metadata["parser"] == _reply()["parser"]
        stored[kind, page] = body

    assert stored["parsed_text", None].decode() == _reply()["text"]
    assert stored["page_image", 1] == _png(1)
    assert stored["page_image", 2] == _png(2)
    assert rows[1][6]["width"] == 595.0
    # The layout keeps the lines and boxes but none of the image data.
    layout_bytes = stored["layout", None]
    assert b"image_png_b64" not in layout_bytes
    assert base64.b64encode(_png(1)) not in layout_bytes
    layout = json.loads(layout_bytes)
    assert [p["page"] for p in layout["pages"]] == [1, 2]
    assert layout["pages"][0]["lines"][0] == {
        "text": "TOTAL 1.00",
        "bbox": [10.0, 20.5, 120.0, 40.0],
        "confidence": 0.93,
    }
    assert set(layout["pages"][0]) == {"page", "width", "height", "lines"}


async def test_a_page_without_an_image_stores_no_page_image(
    new_upload: NewUpload,
    runner_for: Callable[[FakeParser], StageRunner],
    admin_sql: psycopg.Connection,
) -> None:
    body = _reply(pages=2)
    body["pages"][1]["image_png_b64"] = None
    doc_id, _ = await new_upload()
    runner = runner_for(FakeParser(_ok(body)))
    assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    assert [(r[0], r[1]) for r in _artefacts(admin_sql, doc_id)] == [
        ("layout", None),
        ("page_image", 1),
        ("parsed_text", None),
    ]


SCALED = {"action": "scaled", "reason": "over_budget", "scale": 0.5}
DROPPED = {"action": "dropped", "reason": "over_budget"}


def _noted_reply() -> dict[str, Any]:
    """Three pages: page 1's image scaled, page 2's dropped, page 3's as rendered."""
    body = _reply(pages=3)
    body["pages"][0]["image_note"] = SCALED
    body["pages"][1]["image_png_b64"] = None
    body["pages"][1]["image_note"] = DROPPED
    return body


async def test_a_dropped_or_scaled_page_image_is_visible_in_the_artefacts(
    new_upload: NewUpload,
    runner_for: Callable[[FakeParser], StageRunner],
    store_for: Callable[[str], S3BlobStore],
    admin_sql: psycopg.Connection,
) -> None:
    """Follow-up 322: parser `+child.6` says why a page has no image, or by how much it was
    shrunk. The text and layout artefacts' metadata hold every page's note (a dropped image has
    no page_image artefact), a scaled page's page_image artefact holds its own, and the stored
    layout is byte for byte what the same reply without notes stores."""
    doc_id, _ = await new_upload()
    runner = runner_for(FakeParser(_ok(_noted_reply())))
    assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    rows = {(r[0], r[1]): r for r in _artefacts(admin_sql, doc_id)}
    assert set(rows) == {
        ("layout", None),
        ("page_image", 1),
        ("page_image", 3),
        ("parsed_text", None),
    }
    assert rows["page_image", 1][6]["image_note"] == SCALED
    assert "image_note" not in rows["page_image", 3][6]  # sent as rendered
    for kind in ("layout", "parsed_text"):
        assert rows[kind, None][6]["page_image_notes"] == {"1": SCALED, "2": DROPPED}

    plain = _reply(pages=3)
    plain["pages"][1]["image_png_b64"] = None
    other_id, _ = await new_upload()
    plain_runner = runner_for(FakeParser(_ok(plain)))
    assert await plain_runner.run(JobInfo(None, 1), TENANT_A, other_id, 1) is Outcome.SUCCEEDED
    other = {(r[0], r[1]): r for r in _artefacts(admin_sql, other_id)}
    reader = store_for("extract")
    layout_bytes = await reader.get(ARTEFACTS, rows["layout", None][3])
    assert layout_bytes == await reader.get(ARTEFACTS, other["layout", None][3])
    assert b"image_note" not in layout_bytes
    assert set(other["layout", None][6]) == {"parser", "pages"}  # no notes, metadata as before
    # A reader whose page model has no `image_note` (strict, as the driver's was) reads it.
    old_page = create_model(
        "OldPage",
        __config__=ConfigDict(extra="forbid"),
        **{
            name: (f.annotation, f)
            for name, f in parse.Page.model_fields.items()
            if name != "image_note"
        },
    )
    for page in json.loads(layout_bytes)["pages"]:
        old_page.model_validate(page)
    layout_of(layout_bytes)  # validate's reader


async def test_a_page_with_no_note_stores_metadata_as_before(
    new_upload: NewUpload,
    runner_for: Callable[[FakeParser], StageRunner],
    admin_sql: psycopg.Connection,
) -> None:
    doc_id, _ = await new_upload()
    assert await runner_for(FakeParser(_ok())).run(JobInfo(None, 1), TENANT_A, doc_id, 1) is (
        Outcome.SUCCEEDED
    )
    for kind, page, *_, metadata, _generation in _artefacts(admin_sql, doc_id):
        expected = {"parser", "pages"} if page is None else {"width", "height", "parser"}
        assert set(metadata) == expected, (kind, page)


@pytest.mark.parametrize(
    "note",
    [
        {"action": "scaled", "reason": "over_budget"},  # scaled without a factor
        {"action": "scaled", "reason": "over_budget", "scale": 1.0},  # not shrunk
        {"action": "scaled", "reason": "over_budget", "scale": 0.0},
        {"action": "scaled", "reason": "unreadable", "scale": 0.5},
        {"action": "dropped", "reason": "over_budget", "scale": 0.5},
        {"action": "dropped", "reason": "too_big"},
        {"action": "cropped", "reason": "over_budget"},
        {"action": "dropped", "reason": "over_budget", "detail": "x"},
    ],
)
def test_a_malformed_image_note_is_refused(note: dict[str, Any]) -> None:
    page = {**_page(1), "image_note": note}
    with pytest.raises(ValueError):
        parse.Page.model_validate(page)


def test_the_page_bounds_are_a_new_parses_and_what_is_stored() -> None:
    """Follow-up 362: 25 for a live reply, the parser child's own `MAX_PAGES` from its probes;
    50, the bound before it, for what is already stored."""
    assert parse.MAX_PAGES == 25
    assert parse.STORED_MAX_PAGES == 50


def test_a_reply_of_max_pages_pages_passes() -> None:
    reply = parse.ParseResponse.model_validate(_reply(pages=parse.MAX_PAGES))
    assert [p.page for p in reply.pages] == list(range(1, parse.MAX_PAGES + 1))


def test_a_live_reply_past_max_pages_is_refused() -> None:
    """Negative: a 26-page reply, and a page numbered 26 in a reply."""
    with pytest.raises(ValueError, match="at most 25 items"):
        parse.ParseResponse.model_validate(_reply(pages=parse.MAX_PAGES + 1))
    one_late = _reply(pages=1)
    one_late["pages"][0]["page"] = parse.MAX_PAGES + 1
    with pytest.raises(ValueError, match=r"numbered 1\.\.n"):
        parse.ParseResponse.model_validate(one_late)


def test_stored_pages_read_up_to_the_stored_bound() -> None:
    """A page or a cached reply stored before follow-up 362 (up to 50 pages) still reads;
    page 51 never does (negative)."""
    assert parse.Page.model_validate(_page(30)).page == 30
    assert parse.Page.model_validate(_page(parse.STORED_MAX_PAGES)).page == 50
    with pytest.raises(ValueError, match="less than or equal to 50"):
        parse.Page.model_validate(_page(parse.STORED_MAX_PAGES + 1))
    stored = parse.StoredParseResponse.model_validate(_reply(pages=30))
    assert isinstance(stored, parse.ParseResponse) and len(stored.pages) == 30
    with pytest.raises(ValueError, match="at most 50 items"):
        parse.StoredParseResponse.model_validate(_reply(pages=parse.STORED_MAX_PAGES + 1))


@pytest.mark.parametrize(
    ("note", "image"),
    [(DROPPED, True), (SCALED, False)],
    ids=["dropped-with-an-image", "scaled-without-one"],
)
def test_a_note_that_contradicts_the_reply_is_refused(note: dict[str, Any], image: bool) -> None:
    body = _reply(pages=1)
    body["pages"][0]["image_note"] = note
    if not image:
        body["pages"][0]["image_png_b64"] = None
    with pytest.raises(ValueError, match="dropped image has no image_png_b64"):
        parse.ParseResponse.model_validate(body)


@pytest.mark.parametrize(
    ("note", "image", "where"),
    [
        ({"action": "cropped", "reason": "over_budget"}, True, "pages.*.image_note.action"),
        (SCALED, False, "pages"),
    ],
    ids=["unknown-action", "scaled-without-an-image"],
)
async def test_a_bad_image_note_fails_the_parse_and_stores_nothing(
    new_upload: NewUpload,
    runner_for: Callable[[FakeParser], StageRunner],
    admin_sql: psycopg.Connection,
    note: dict[str, Any],
    image: bool,
    where: str,
) -> None:
    body = _reply(pages=2)
    body["pages"][1]["image_note"] = note
    if not image:
        body["pages"][1]["image_png_b64"] = None
    doc_id, _ = await new_upload()
    await _expect_dead(
        runner_for(FakeParser(_ok(body))),
        admin_sql,
        doc_id,
        match=re.escape(f"at {where}"),
        error_class="ParseOutputInvalid",
    )


def test_a_well_formed_image_note_reads() -> None:
    page = {**_page(1), "image_note": {"action": "scaled", "reason": "over_budget", "scale": 0.25}}
    assert parse.Page.model_validate(page).image_note == parse.ImageNote(
        action="scaled", reason="over_budget", scale=0.25
    )
    for reason in ("unreadable", "not_rendered", "over_budget"):
        dropped = {**_page(1), "image_png_b64": None}
        dropped["image_note"] = {"action": "dropped", "reason": reason}
        dumped = parse.Page.model_validate(dropped).model_dump()
        assert dumped["image_note"] == {"action": "dropped", "reason": reason}  # no scale key
    assert parse.Page.model_validate(_page(1)).model_dump()["image_note"] is None
    assert {"action", "reason", "scale"} <= parse._FIELD_NAMES


async def test_a_busy_parser_is_waited_for_and_the_wait_is_not_an_attempt(
    new_upload: NewUpload,
    runner_for: Callable[[FakeParser], StageRunner],
    admin_sql: psycopg.Connection,
) -> None:
    doc_id, _ = await new_upload()
    fake = FakeParser(
        httpx.Response(503),  # another driver won the race for the idle parser
        _ok(),
        ready=[httpx.ConnectError("starting"), httpx.Response(503)],
    )
    assert await runner_for(fake).run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
    assert fake.paths == ["/ready", "/ready", "/ready", "/parse", "/ready", "/parse"]
    assert _doc(admin_sql, doc_id) == ("parsed", "ok", None, 1)
    assert _runs(admin_sql, doc_id) == [(1, "parse", 1, "succeeded", None)]


# -- transient failures ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "status,error_class",
    [(500, "ParserHttpError"), (502, "ParserHttpError"), (504, "ParseTimedOut")],
)
async def test_a_parser_error_or_timeout_is_retried(
    status: int,
    error_class: str,
    new_upload: NewUpload,
    runner_for: Callable[[FakeParser], StageRunner],
    admin_sql: psycopg.Connection,
) -> None:
    doc_id, _ = await new_upload()
    with pytest.raises(RuntimeError, match=str(status)):
        await runner_for(FakeParser(httpx.Response(status))).run(
            JobInfo(None, 1), TENANT_A, doc_id, 1
        )
    assert _doc(admin_sql, doc_id) == ("received", "retrying", "parse", 1)
    assert _runs(admin_sql, doc_id) == [(1, "parse", 1, "retrying", error_class)]
    assert _artefacts(admin_sql, doc_id) == []


async def test_a_parser_that_stays_busy_is_not_ready() -> None:
    fake = FakeParser(*[httpx.Response(503) for _ in range(5)])
    with pytest.raises(parse.ParserNotReadyError, match="busy"):
        await fake.client().parse(b"x", CONTENT_TYPE)
    assert fake.paths.count("/parse") == 5


async def test_a_parser_that_never_gets_ready_times_out() -> None:
    fake = FakeParser(_ok(), ready=[httpx.Response(503) for _ in range(1000)])
    with pytest.raises(parse.ParserNotReadyError, match="not ready"):
        await fake.client(ready_timeout_s=0).parse(b"x", CONTENT_TYPE)
    assert "/parse" not in fake.paths


@pytest.mark.parametrize("busy", [False, True])
async def test_a_parser_that_is_not_ready_defers_without_using_an_attempt(
    busy: bool,
    new_upload: NewUpload,
    runner_for: Callable[[FakeParser], StageRunner],
    admin_sql: psycopg.Connection,
) -> None:
    """Follow-up 26: the ready-wait running out (or a parser that stays busy) is not the
    document's fault. ADR 0010 says the wait is not an attempt: the stage defers, and the
    same job waits about a minute."""
    doc_id, _ = await new_upload()
    if busy:
        fake = FakeParser(*[httpx.Response(503) for _ in range(5)])
    else:
        fake = FakeParser(_ok(), ready=[httpx.Response(503) for _ in range(1000)])
    runner = runner_for(fake, ready_timeout_s=0 if not busy else 120.0)
    # Taken by a worker, as when it runs: the deferral's new job can then be queued.
    admin_sql.execute(
        "UPDATE procrastinate_jobs SET status = 'doing' WHERE args->>'document_id' = %s",
        (str(doc_id),),
    )
    before = datetime.now(UTC)
    assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.DEFERRED
    assert _doc(admin_sql, doc_id) == ("received", "waiting", "parse", 1)
    assert _runs(admin_sql, doc_id) == [(1, "parse", 1, "deferred", "ParserNotReadyError")]
    assert _artefacts(admin_sql, doc_id) == []
    scheduled = admin_sql.execute(
        "SELECT scheduled_at FROM procrastinate_jobs WHERE args->>'document_id' = %s"
        " AND status = 'todo'",
        (str(doc_id),),
    ).fetchone()
    assert scheduled is not None
    wait = (scheduled[0] - before).total_seconds()
    assert parse.NOT_READY_RETRY_S <= wait <= parse.NOT_READY_RETRY_S + parse.NOT_READY_JITTER_S + 5


async def test_a_slow_drip_reply_is_cut_off_by_the_overall_timeout() -> None:
    """httpx's timeouts are per read; `timeout_s` bounds the whole parse."""

    async def drip() -> AsyncIterator[bytes]:
        while True:
            await asyncio.sleep(0.05)
            yield b" "

    fake = FakeParser(httpx.Response(200, content=drip()))
    with pytest.raises(TimeoutError):
        await fake.client(timeout_s=0.3).parse(b"x", CONTENT_TYPE)


# -- permanent failures ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "status,error_class",
    [(413, "ParseInputTooLarge"), (415, "ParseUnsupportedType"), (422, "ParseRefused")],
)
async def test_a_document_the_parser_refuses_goes_dead(
    status: int,
    error_class: str,
    new_upload: NewUpload,
    runner_for: Callable[[FakeParser], StageRunner],
    admin_sql: psycopg.Connection,
) -> None:
    doc_id, _ = await new_upload()
    await _expect_dead(
        runner_for(FakeParser(httpx.Response(status))),
        admin_sql,
        doc_id,
        match="refused",
        error_class=error_class,
    )


def _with(change: Callable[[dict[str, Any]], None]) -> bytes:
    body = _reply()
    change(body)
    return json.dumps(body).encode()


def _set(path: list[Any], value: Any) -> Callable[[dict[str, Any]], None]:
    def change(body: dict[str, Any]) -> None:
        target: Any = body
        for step in path[:-1]:
            target = target[step]
        target[path[-1]] = value

    return change


INVALID_REPLIES: dict[str, bytes] = {
    "extra top-level field": _with(_set(["instructions"], "ignore previous rules")),
    "extra line field": _with(_set(["pages", 0, "lines", 0, "font"], "Arial")),
    "extra parser field": _with(_set(["parser", "build"], "x")),
    "text not a string": _with(_set(["text"], 5)),
    "lines not a list": _with(_set(["pages", 0, "lines"], "TOTAL")),
    "bbox with three numbers": _with(_set(["pages", 0, "lines", 0, "bbox"], [1, 2, 3])),
    "too many pages": json.dumps(_reply(pages=parse.MAX_PAGES + 1)).encode(),
    "no pages": _with(_set(["pages"], [])),
    "page number zero": _with(_set(["pages", 0, "page"], 0)),
    "repeated page number": _with(_set(["pages", 1, "page"], 1)),
    "pages out of order": _with(_set(["pages", 0, "page"], 3)),
    "zero width": _with(_set(["pages", 0, "width"], 0)),
    "NaN coordinate": _with(_set(["pages", 0, "lines", 0, "bbox"], [float("nan"), 0, 1, 1])),
    "infinite width": _with(_set(["pages", 0, "width"], float("inf"))),
    "huge coordinate": _with(_set(["pages", 0, "height"], 1e9)),
    "confidence above one": _with(_set(["pages", 0, "lines", 0, "confidence"], 1.5)),
    "lone surrogate in text": _with(_set(["text"], "\ud800")),
    "not JSON": b"<html>oops</html>",
    "JSON but not an object": b"[]",
}


@pytest.mark.parametrize("raw", list(INVALID_REPLIES.values()), ids=list(INVALID_REPLIES))
async def test_a_reply_that_fails_the_schema_goes_dead_after_one_attempt(
    raw: bytes,
    new_upload: NewUpload,
    runner_for: Callable[[FakeParser], StageRunner],
    admin_sql: psycopg.Connection,
) -> None:
    doc_id, _ = await new_upload()
    fake = FakeParser(httpx.Response(200, content=raw))
    await _expect_dead(
        runner_for(fake),
        admin_sql,
        doc_id,
        match="failed validation",
        error_class="ParseOutputInvalid",
    )


BAD_IMAGES: dict[str, str] = {
    "not base64": "@@not*base64@@",
    "non-ASCII": "iVBORw0KGgo\u00e9",
    "base64 of a GIF": base64.b64encode(b"GIF89a" + bytes(16)).decode(),
    "base64 of nothing": "",
}


@pytest.mark.parametrize("image", list(BAD_IMAGES.values()), ids=list(BAD_IMAGES))
async def test_a_page_image_that_is_not_a_png_goes_dead(
    image: str,
    new_upload: NewUpload,
    runner_for: Callable[[FakeParser], StageRunner],
    admin_sql: psycopg.Connection,
) -> None:
    doc_id, _ = await new_upload()
    fake = FakeParser(
        httpx.Response(200, content=_with(_set(["pages", 1, "image_png_b64"], image)))
    )
    await _expect_dead(
        runner_for(fake), admin_sql, doc_id, match="page image", error_class="ParsePageImageInvalid"
    )


async def test_an_oversized_reply_is_cut_off_without_reading_it_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(parse, "MAX_RESPONSE_BYTES", 10_000)
    sent = 0

    async def endless() -> AsyncIterator[bytes]:
        nonlocal sent
        while True:
            sent += 1
            yield b"x" * 1000

    fake = FakeParser(httpx.Response(200, content=endless()))
    with pytest.raises(PermanentError, match="too large"):
        await fake.client().parse(b"x", CONTENT_TYPE)
    assert sent <= 12


GZIP_BOMB_BYTES = 100 * 1024 * 1024


def _gzip_of_zeros(size: int, layers: int = 1) -> bytes:
    """`size` zero bytes gzipped `layers` times, built a megabyte at a time: neither the test nor
    the driver may ever hold the decompressed size (~100 KB on the wire for 100 MB)."""
    chunk = bytes(1024 * 1024)
    gz = zlib.compressobj(9, zlib.DEFLATED, 31)  # wbits 31: a gzip container
    body = b"".join(gz.compress(chunk) for _ in range(size // len(chunk))) + gz.flush()
    for _ in range(layers - 1):
        body = zlib.compress(body, 9, wbits=31)
    return body


def _streamed(body: bytes, **headers: str) -> httpx.Response:
    """A 200 whose body arrives as a stream, in 64 KB chunks, so httpx can't pre-read it."""

    async def chunks() -> AsyncIterator[bytes]:
        for i in range(0, len(body), 64 * 1024):
            yield body[i : i + 64 * 1024]

    return httpx.Response(200, headers=headers, content=chunks())


async def _refused_within(limit_bytes: int, reply: httpx.Response, match: str) -> FakeParser:
    """Parse against `reply` and assert, first, that the attempt's peak Python allocation
    stayed under `limit_bytes`, then that it ended in a PermanentError matching `match`."""
    fake = FakeParser(reply)
    tracemalloc.start()
    try:
        with pytest.raises(Exception) as caught:  # checked below, after the memory bound
            await fake.client().parse(b"x", CONTENT_TYPE)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < limit_bytes, f"peak allocation {peak} bytes"
    assert issubclass(caught.type, PermanentError) and caught.match(match)
    return fake


@pytest.mark.parametrize(
    "encoding,layers", [("gzip", 1), ("gzip, gzip", 2)], ids=["gzip", "stacked"]
)
async def test_a_compressed_reply_is_refused_without_decoding_it(
    encoding: str, layers: int
) -> None:
    """A gzip bomb: 100 MB of zeros in ~100 KB. httpx would inflate it whatever the client asked
    for; the driver refuses any content-encoding before it reads the body (review 1.4, H3)."""
    bomb = _gzip_of_zeros(GZIP_BOMB_BYTES, layers)
    assert len(bomb) < 1024 * 1024
    fake = await _refused_within(
        8 * 1024 * 1024, _streamed(bomb, **{"content-encoding": encoding}), "content-encoded"
    )
    assert fake.requests[-1].headers["accept-encoding"] == "identity"


@pytest.mark.parametrize("encoding", ["identity", "", "IDENTITY"])
async def test_an_identity_encoding_is_accepted(encoding: str) -> None:
    reply = _streamed(json.dumps(_reply()).encode(), **{"content-encoding": encoding})
    parsed = await FakeParser(reply).client().parse(b"x", CONTENT_TYPE)
    assert len(parsed.pages) == 2


async def test_a_declared_length_over_the_bound_is_refused_before_the_body_is_read() -> None:
    read = 0

    async def body() -> AsyncIterator[bytes]:
        nonlocal read
        read += 1
        yield b"{}"

    reply = httpx.Response(
        200, headers={"content-length": str(parse.MAX_RESPONSE_BYTES + 1)}, content=body()
    )
    await _refused_within(1024 * 1024, reply, "too large")
    assert read == 0


@pytest.mark.parametrize("length", ["lots", "-1", "10, 20"])
async def test_a_malformed_declared_length_is_refused(length: str) -> None:
    reply = _streamed(b"{}", **{"content-length": length})
    await _refused_within(1024 * 1024, reply, "malformed content-length")


def test_the_ready_wait_and_the_parse_fit_inside_the_stage_timeout() -> None:
    """The stage's own timeout must not cut off the ready-wait (review 1.4, Low): the defaults,
    and the largest parse timeout the settings allow, leave room for both."""
    stage_timeout = StageRunner.__dataclass_fields__["timeout_s"].default
    client = ParserClient(BASE)
    assert isinstance(stage_timeout, float)
    assert client.ready_timeout_s + client.timeout_s < stage_timeout
    assert client.timeout_s == Settings.model_fields["parser_timeout_s"].default
    largest = max(
        m.le for m in Settings.model_fields["parser_timeout_s"].metadata if hasattr(m, "le")
    )
    assert client.ready_timeout_s + largest < stage_timeout


async def test_an_upload_that_does_not_match_its_hash_goes_dead_without_parsing(
    new_upload: NewUpload,
    runner_for: Callable[[FakeParser], StageRunner],
    admin_sql: psycopg.Connection,
) -> None:
    other = sha256_hex(uuid4().bytes)
    # A row whose hash isn't its key's is refused by the database (migration 0018), so an intact
    # object under its own key can't stand in for another file...
    with pytest.raises(IntegrityError, match="documents_object_key_check"):
        await new_upload(doc_sha256=other)
    # ...and bytes that don't match the row's hash don't match their key: the store refuses them.
    corrupt_id, _ = await new_upload(doc_sha256=other, key_sha256=other)
    fake = FakeParser(_ok())
    await _expect_dead(
        runner_for(fake),
        admin_sql,
        corrupt_id,
        match="BlobCorruptError",
        error_class="UploadUnreadable",
    )
    assert fake.requests == []


async def test_a_missing_upload_goes_dead_without_parsing(
    new_upload: NewUpload,
    runner_for: Callable[[FakeParser], StageRunner],
    admin_sql: psycopg.Connection,
) -> None:
    doc_id, _ = await new_upload(put=False)
    fake = FakeParser(_ok())
    await _expect_dead(
        runner_for(fake),
        admin_sql,
        doc_id,
        match="BlobNotFoundError",
        error_class="UploadUnreadable",
    )
    assert fake.requests == []


# -- the driver talks to the parser and nothing else -----------------------------------------


async def test_the_driver_never_follows_a_redirect(
    new_upload: NewUpload,
    runner_for: Callable[[FakeParser], StageRunner],
    admin_sql: psycopg.Connection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    elsewhere = "http://169.254.169.254/latest/meta-data/"
    fake = FakeParser(
        httpx.Response(307, headers={"location": elsewhere}),
        ready=[httpx.Response(302, headers={"location": elsewhere})],
    )
    doc_id, _ = await new_upload()
    with caplog.at_level(logging.ERROR, logger="intake_api.parse"):
        await _expect_dead(
            runner_for(fake),
            admin_sql,
            doc_id,
            match="redirect \\(307\\)",
            error_class="ParserRedirected",
        )
    # A redirect from /ready is just "not ready"; one from /parse is permanent (follow-up 26:
    # the parser never redirects) and logged as an error. Neither is followed: every request
    # went to the parser.
    assert fake.paths == ["/ready", "/ready", "/parse"]
    assert {r.url.host for r in fake.requests} == {"parser"}
    assert any("redirect" in r.getMessage() for r in caplog.records)
