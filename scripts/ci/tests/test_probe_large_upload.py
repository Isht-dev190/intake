"""scripts/probe_large_upload.py (follow-up 367): a fake sender for main, and the real sender
against a stdlib server on 127.0.0.1 (no other network)."""

import hashlib
import http.server
import importlib.util
import json
import socket
import struct
import sys
import threading
import uuid
import zlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, ClassVar

import pytest

_PATH = Path(__file__).resolve().parents[2] / "probe_large_upload.py"
_SPEC = importlib.util.spec_from_file_location("probe_large_upload", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
probe = importlib.util.module_from_spec(_SPEC)
sys.modules["probe_large_upload"] = probe
_SPEC.loader.exec_module(probe)

DOC = "0b6f1d3e-2c4a-4f7e-9a1b-5c6d7e8f9a0b"


def _chunks(png: bytes) -> list[tuple[bytes, bytes]]:
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    out, i = [], 8
    while i < len(png):
        (length,) = struct.unpack(">I", png[i : i + 4])
        kind, data = png[i + 4 : i + 8], png[i + 8 : i + 8 + length]
        (crc,) = struct.unpack(">I", png[i + 8 + length : i + 12 + length])
        assert crc == zlib.crc32(kind + data)
        out.append((kind, data))
        i += 12 + length
    return out


def test_the_png_is_valid_incompressible_and_near_its_target() -> None:
    target = 2 * 1024 * 1024
    png = probe.make_png(target, width=256)
    chunks = _chunks(png)
    assert [k for k, _ in chunks] == [b"IHDR", b"IDAT", b"IEND"]
    width, height, depth, colour, *_ = struct.unpack(">IIBBBBB", chunks[0][1])
    assert (width, depth, colour) == (256, 8, 2)
    raw = zlib.decompress(chunks[1][1])
    assert len(raw) == height * (1 + 3 * width)
    assert all(raw[r * (1 + 3 * width)] == 0 for r in range(height))  # filter 0 on every row
    # Noise doesn't compress: the file is the raw size, give or take the framing.
    assert target * 0.99 <= len(png) <= target * 1.01


def test_the_default_size_is_about_15_mib() -> None:
    png = probe.make_png(int(probe.DEFAULT_MIB * 1024 * 1024))
    assert 14.9 * 1024 * 1024 <= len(png) <= 15.1 * 1024 * 1024


def test_the_form_holds_one_file_field() -> None:
    body, content_type = probe.multipart(b"\x89PNGdata", "probe.png", "image/png")
    boundary = content_type.split("boundary=", 1)[1]
    assert body.count(f"--{boundary}".encode()) == 2
    assert b'name="file"; filename="probe.png"' in body
    assert b"\r\n\r\n\x89PNGdata\r\n" in body


class FakeServers:
    """The web route and the API: records each request."""

    def __init__(
        self,
        *,
        web_status: int | None = 201,
        web_reply: dict[str, Any] | None = None,
        stored: dict[str, Any] | None = None,
        api_status: int | None = 200,
    ) -> None:
        self.requests: list[tuple[str, str, dict[str, str], bytes | None]] = []
        self.web_status = web_status
        self.web_reply = web_reply
        self.stored = stored
        self.api_status = api_status
        self.file: bytes = b""

    def __call__(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> Any:
        self.requests.append((method, url, dict(headers), body))
        if method == "POST":
            if self.web_status is None:
                return probe.Answer(None, b"", 0.1, "ConnectionRefusedError")
            assert body is not None
            boundary = headers["Content-Type"].split("boundary=", 1)[1].encode()
            self.file = body.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n--" + boundary, 1)[0]
            reply = self.web_reply or {"ok": True, "documentId": DOC, "replayed": False}
            return probe.Answer(self.web_status, json.dumps(reply).encode(), 1.5)
        if self.api_status is None:
            return probe.Answer(None, b"", 0.1, "TimeoutError")
        stored = self.stored or {
            "id": DOC,
            "size_bytes": len(self.file),
            "sha256": hashlib.sha256(self.file).hexdigest(),
            "content_type": "image/png",
            "filename": "probe-large-upload.png",
        }
        return probe.Answer(self.api_status, json.dumps(stored).encode(), 0.05)


def _git() -> tuple[str, bool, dict[str, Any]]:
    return "abc1234", False, probe.tree_state.unknown()


def _main(tmp_path: Path, send: FakeServers, *args: str) -> tuple[int, dict[str, Any] | None]:
    argv = ["--out-dir", str(tmp_path), "--mib", "1", *args]
    code = probe.main(argv, send=send, git=_git)
    found = list(tmp_path.glob("large-upload-*.json"))
    return code, json.loads(found[0].read_text("utf-8")) if found else None


def test_main_uploads_as_the_browser_does_and_checks_the_stored_size(tmp_path: Path) -> None:
    send = FakeServers()
    code, record = _main(tmp_path, send, "--web-url", "http://127.0.0.1:3010")
    assert code == 0 and record is not None and record["overall"] == "pass"
    (post, get) = send.requests
    method, url, headers, _ = post
    assert (method, url) == ("POST", "http://127.0.0.1:3010/documents/upload")
    assert headers["Origin"] == "http://127.0.0.1:3010"
    assert headers["Sec-Fetch-Site"] == "same-origin"
    assert str(uuid.UUID(headers["Idempotency-Key"])) == headers["Idempotency-Key"]
    assert "Cookie" not in headers and "Authorization" not in headers
    assert get[:2] == ("GET", f"http://127.0.0.1:8000/documents/{DOC}")
    assert record["file"]["bytes"] == len(send.file) == record["api"]["size_bytes"]
    assert record["idempotency_key"] == headers["Idempotency-Key"]
    # No file bytes in the record.
    assert len(json.dumps(record)) < 10_000


def test_a_stored_size_that_differs_fails(tmp_path: Path) -> None:
    send = FakeServers(stored={"size_bytes": 1024, "sha256": "0" * 64})
    code, record = _main(tmp_path, send)
    assert code == 1 and record is not None
    failed = {c["name"] for c in record["checks"] if c["result"] == "fail"}
    assert any("size_bytes" in n for n in failed) and any("sha256" in n for n in failed)


def test_a_refusal_from_the_web_route_is_a_fail_with_its_message(tmp_path: Path) -> None:
    reply = {"ok": False, "message": "Uploads are accepted only from this site's own pages."}
    send = FakeServers(web_status=403, web_reply=reply)
    code, record = _main(tmp_path, send)
    assert code == 1 and record is not None
    assert record["web"]["status"] == 403 and record["web"]["message"].startswith("Uploads")
    assert len(send.requests) == 1  # no document, so no read


def test_a_replay_is_not_a_pass(tmp_path: Path) -> None:
    send = FakeServers(web_status=200, web_reply={"ok": True, "documentId": DOC, "replayed": True})
    code, record = _main(tmp_path, send)
    assert code == 1 and record is not None
    assert record["checks"][0]["result"] == "fail"


@pytest.mark.parametrize(("web", "api"), [(None, 200), (201, None)])
def test_a_server_that_does_not_answer_is_incomplete(
    tmp_path: Path, web: int | None, api: int | None
) -> None:
    code, record = _main(tmp_path, FakeServers(web_status=web, api_status=api))
    assert code == 3 and record is not None and record["overall"] == "incomplete"


def test_a_document_id_that_is_not_a_uuid_is_never_put_in_a_url(tmp_path: Path) -> None:
    reply = {"ok": True, "documentId": "../whoami", "replayed": False}
    send = FakeServers(web_reply=reply)
    code, record = _main(tmp_path, send)
    assert code == 1 and record is not None
    assert len(send.requests) == 1 and record["web"]["documentId"] == "not a UUID"


@pytest.mark.parametrize(
    "args",
    [
        ["--web-url", "http://192.168.1.5:3000"],
        ["--api-url", "http://100.101.2.3:8000"],
        ["--web-url", "http://intake.example:3000"],
        ["--mib", "25"],
    ],
)
def test_non_loopback_urls_and_oversized_files_are_refused_and_nothing_is_sent(
    tmp_path: Path, args: list[str]
) -> None:
    send = FakeServers()
    code = probe.main(["--out-dir", str(tmp_path), *args], send=send, git=_git)
    assert code == 2 and send.requests == [] and list(tmp_path.iterdir()) == []


def test_an_unknown_commit_is_refused_with_nothing_sent_or_recorded(tmp_path: Path) -> None:
    send = FakeServers()
    code = probe.main(
        ["--out-dir", str(tmp_path), "--mib", "1"],
        send=send,
        git=lambda: ("unknown", True, probe.tree_state.unknown()),
    )
    assert code == 2 and send.requests == [] and list(tmp_path.iterdir()) == []


def test_the_run_and_document_ids_are_printed_before_the_record_is_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    code = probe.main(["--out-dir", str(blocker), "--mib", "1"], send=FakeServers(), git=_git)
    assert code == probe.common.EXIT_NOT_RECORDED
    out = capsys.readouterr()
    assert "large-upload-" in out.out and DOC in out.out
    assert "record not written" in out.err


# -- the real sender, against a stdlib server on 127.0.0.1 --------------------------------------


class _Handler(http.server.BaseHTTPRequestHandler):
    hits: ClassVar[list[str]] = []

    def log_message(self, *_: Any) -> None:
        pass

    def _answer(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self.hits.append(self.path)
        if self.path == "/ok":
            self._answer(200, b'{"size_bytes": 3}')
        elif self.path == "/missing":
            self._answer(404, b'{"detail": "document not found"}')
        elif self.path == "/big":
            self._answer(200, b"x" * (probe.MAX_BODY_BYTES + 10))
        elif self.path == "/moved":
            self._answer(302, b"", {"Location": "/target"})
        else:
            self._answer(200, b'{"followed": true}')

    def do_POST(self) -> None:
        length = int(self.headers["Content-Length"])
        self.hits.append(f"POST {self.path} {len(self.rfile.read(length))}")
        self._answer(201, b'{"ok": true}')


@pytest.fixture
def server() -> Any:
    _Handler.hits = []
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_the_real_sender_reads_answers_and_error_bodies(server: str) -> None:
    ok = probe.http("GET", f"{server}/ok", {}, None)
    assert ok.status == 200 and json.loads(ok.body) == {"size_bytes": 3}
    missing = probe.http("GET", f"{server}/missing", {}, None)
    assert missing.status == 404 and b"not found" in missing.body
    posted = probe.http("POST", f"{server}/up", {"Content-Type": "x/y"}, b"12345")
    assert posted.status == 201 and _Handler.hits[-1] == "POST /up 5"


def test_the_real_sender_caps_the_body_it_reads(server: str) -> None:
    big = probe.http("GET", f"{server}/big", {}, None)
    assert big.status == 200 and len(big.body) == probe.MAX_BODY_BYTES + 1
    assert probe._json(big.body) is None


def test_the_real_sender_never_follows_a_redirect(server: str) -> None:
    moved = probe.http("GET", f"{server}/moved", {}, None)
    assert moved.status == 302
    assert "/target" not in _Handler.hits


def test_the_real_sender_records_no_answer_as_none() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    gone = probe.http("GET", f"http://127.0.0.1:{port}/", {}, None)
    assert gone.status is None and gone.error
