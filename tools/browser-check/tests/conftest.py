"""A tiny local page server for the harness's own tests: fixture HTML with known failures.

It serves only tests/fixtures on a free loopback port. The routes the interactions use are
mapped to fixture files (/documents is the inbox stand-in, /runs a clean page), /boom answers
500 and /private redirects to /sign-in, so the harness is tested without the real web app.
/documents/poll answers the inbox stand-in's polls, and /api-<variant>/healthz/ready stands in
for the API's readiness probe (READY below) for the provider check.
"""

from __future__ import annotations

import json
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
    # The showcase's trailing-slash paths (trailingSlash: true) and the inbox's row links.
    "/documents/": "documents.html",
    "/runs/": "good.html",
    "/review/": "good.html",
    "/sign-in/": "good.html",
    "/documents/a1": "result.html",
    "/documents/a2": "result.html",
    "/documents/a3": "result.html",
    "/documents/s1": "reprocess.html",  # the superseded-task stand-in's result page
}

_PAUSED = {
    "provider": "gemini",
    "state": "paused",
    "paused_until": "2026-12-30T12:00:00Z",
    "reason": "QuotaExceeded 429",
}
# /api-<variant>/healthz/ready: the API's readiness body (intake_api.health.Ready).
READY = {
    "none": {"status": "ok", "providers": []},
    "paused": {"status": "degraded", "providers": [_PAUSED]},
    "probing": {
        "status": "degraded",
        "providers": [dict(_PAUSED, provider="ollama", state="probing")],
    },
    "ended": {"status": "ok", "providers": [dict(_PAUSED, state="pause_ended")]},
    # Wrong: a paused provider that leaves readiness ok.
    "paused-ok": {"status": "ok", "providers": [_PAUSED]},
    "null": {"status": "ok", "providers": None},
}


# Every POST that reached the server (path only): the no-write checks must leave this empty.
POSTS: list[str] = []


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        POSTS.append(urlparse(self.path).path)
        self._send(405, b"fixture: no POST", "text/plain")

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/documents/poll":
            self._send(200, b'{"fingerprint":"fixture"}', "application/json")
            return
        if path == "/api-redirect/healthz/ready":  # must not be followed
            self.send_response(302)
            self.send_header("Location", "/api-none/healthz/ready")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/api-nested/healthz/ready":  # JSON deeper than the parser's recursion
            self._send(200, b"[" * 60_000, "application/json")
            return
        if path.startswith("/api-") and path.endswith("/healthz/ready"):
            variant = path.removeprefix("/api-").removesuffix("/healthz/ready")
            body = READY.get(variant)
            if body is None:
                self._send(404, b"no such variant", "text/plain")
                return
            ready = {"database": "ok", "object_store": "ok", **body}
            self._send(200, json.dumps(ready).encode(), "application/json")
            return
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
