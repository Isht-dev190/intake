"""A tiny local page server for the harness's own tests: fixture HTML with known failures.

It serves only tests/fixtures on a free loopback port. The routes the interactions use are
mapped to fixture files (/documents is the inbox stand-in, /runs a clean page), /boom answers
500 and /private redirects to /sign-in, so the harness is tested without the real web app.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import pytest
from playwright.sync_api import Browser, sync_playwright

FIXTURES = Path(__file__).parent / "fixtures"
ROUTES = {
    "/": "good.html",
    "/documents": "documents.html",
    "/runs": "good.html",
    "/review": "good.html",
    "/sign-in": "good.html",
    "/documents/r1": "result.html",
}


# Every POST that reached the server (path only): the no-write checks must leave this empty.
POSTS: list[str] = []


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        POSTS.append(urlparse(self.path).path)
        self._send(405, b"fixture: no POST", "text/plain")

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/boom":
            self._send(500, b"fixture 500", "text/plain")
            return
        if path == "/private":
            self.send_response(302)
            self.send_header("Location", "/sign-in")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        name = ROUTES.get(path, path.lstrip("/"))
        target = (FIXTURES / name).resolve()
        if target.parent != FIXTURES.resolve() or not target.is_file():
            self._send(404, b"not found", "text/plain")
            return
        self._send(200, target.read_bytes(), "text/html; charset=utf-8")

    def _send(self, status: int, body: bytes, kind: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture(scope="session")
def base_url() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with sync_playwright() as p:
        b = p.chromium.launch(channel="chrome", headless=True)  # the local Chrome; no download
        try:
            yield b
        finally:
            b.close()
