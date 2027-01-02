"""Fault-injection drill (ADR 0015, 2.4): real `intake-worker` processes and the API, against a
scratch database, with each fault the ADR names that needs no paid service.

    cd apps/api
    uv run --no-sync python ../../scripts/fault_drill.py

What it does (runbook: docs/runbooks/fault-drill.md):

- Builds a scratch database (default `intake_drill`; never the dev database) with the same
  admin bootstrap and migrations the tests use, and one drill tenant.
- Starts the API on a free loopback port, the extract, validate, deliver and maintenance workers
  as host processes (each as its own database role, from its own credentials folder), and a
  one-off container of the Compose `parse-driver` service pointed at the scratch database, so
  parsing goes through the real sandboxed parser.
- Extract runs in `text` mode against a fake Ollama served by this script on loopback: a fixed
  reply for the drill receipt, no model, no money. Webhooks go to a receiver served here too.
- Faults, one after another, each on its own few synthetic receipts (no real data):
  1. `worker-killed`: the extract worker is hard-killed while its model call is held open; the
     maintenance worker's stalled-job check must retry the job and the document must finish
     once.
  2. `provider-down`: the fake Ollama is stopped (connections refused); extract must retry with
     backoff until the provider pause (ADR 0015 2.3) starts, then defer without calling the
     provider, keep the API answering, and finish on its own once the provider is back, with no
     operator retry.
  3. `peer-unreachable`: the fake Ollama's port is taken over by a tarpit, a listener that
     accepts every connection and never answers (what a stopped peer behind Tailscale can do),
     with the extract worker's Ollama timeout cut to `PEER_TIMEOUT_S`; each call must time out
     (not be refused), the pause must start after the configured failures (the time to pause
     is recorded), and the document must finish on its own once a working fake is back.
  3a. `long-outage` (follow-ups 118, 641): the fake Ollama stopped for longer than a document's
     attempts last, twice. With `INTAKE_EXTRACT_FREE_PROBES` at 0 (ADR 0015 as accepted) each
     failed probe is an attempt, so the probing document goes `dead` after its attempts, and
     stays dead once the provider is back: recorded as the expected behaviour, not a failure.
     Then (the pause's end brought forward and a new document's probe clearing it, so the
     second half starts from no pause) the extract worker restarted with
     `INTAKE_EXTRACT_FREE_PROBES` at `LONG_OUTAGE_FREE_PROBES`: the same outage leaves its
     document waiting (`ProviderProbeFailed`, not attempts), and it is delivered on its own
     once the provider is back.
  4. `quota-429`: the fake answers one per-minute 429 (Retry-After `MINUTE_RETRY_AFTER_S`, no
     pause, the document deferred for the Retry-After), then one per-day quota 429 with
     `INTAKE_EXTRACT_PAUSE_ON_QUOTA` on: the pause must start at once, for the quota wait
     (`containment.quota_pause_s`), the document must defer for the Retry-After and then wait
     on the pause without calling. The pause's end is then brought forward on the scratch
     database (a stand-in for its 15-minute floor) and a new document's probe must clear it
     and wake the waiting one.
  5. `bulkhead-default`: the extract worker with the per-provider bulkhead at its default (one
     Ollama call at a time, `INTAKE_OLLAMA_MAX_CONCURRENCY` unset) and three jobs at once: one
     call in flight at most, the others deferred (`ProviderBusy`, not an attempt), all
     delivered.
  6. `queue-age`: the validate worker stopped, one validate job queued and its queue time set
     back past `containment.QUEUE_AGE_ALERT` on the scratch database: the maintenance worker
     must log the queue-age alert for validate, and no longer once the worker is back.
  7. `webhook-500`: the receiver answers 500 for a fixed outage (`WEBHOOK_OUTAGE_S`, 5 minutes
     from the first delivery attempt), then 200; deliver must retry with its own schedule
     (`queue.retry_policy("deliver")`), never go dead, and deliver the same event once the
     receiver is back, with no operator retry (follow-ups 93, 265).
  8. `held-replies`: every model reply is held for 90 s with five extract jobs in flight (the
     per-provider bulkhead raised to five for the drill); the API must keep answering reads and
     no extract session may sit idle in a transaction.
- Writes a JSON run record and a markdown summary (default `docs/incidents/<run id>.*`), then
  stops every process it started, removes the container, deletes the drill tenant's objects
  from the shared object store (its own fresh tenant prefix only, with the maintenance keys)
  and drops the scratch database.
- The maintenance worker runs with `INTAKE_ORPHAN_SWEEP=off`: the object store is shared with
  the dev database, which this scratch database knows nothing of (review of the e2e slice, H1).
  The record holds no local paths: the log folder and the home folder are replaced (M3).

Needs the Compose `db`, `objects`/`s3` and `parser` services running and the local credentials
(`uv run intake-dev credentials`). Every timing in the record is measured in this run; the
pass thresholds are first values set for the drill, not service levels.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import os
import re
import socket
import socketserver
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import metadata
from pathlib import Path
from typing import IO, Any, Final

REPO: Final = Path(__file__).resolve().parents[1]
API_DIR: Final = REPO / "apps" / "api"
DEFAULT_SCRATCH: Final = "intake_drill"
# Never dropped or recreated by the drill, whatever the arguments say.
PROTECTED_DATABASES: Final = frozenset({"intake", "postgres", "template0", "template1"})
FAKE_MODEL: Final = "drill-fake:0"  # pinned-looking tag: the provider settings refuse `latest`
FAKE_DIGEST: Final = "sha256:fault-drill-fake"
HELD_REPLY_S: Final = 90.0  # ADR 0015 2.4
IN_FLIGHT: Final = 5  # extract jobs held at once in the held-replies fault
# The webhook-500 fault's receiver outage, from the document's first delivery attempt: the
# 5-minute outage follow-up 93 asks the deliver schedule to ride out. A first value.
WEBHOOK_OUTAGE_S: Final = 300.0
# A read is "answered" if it returns 2xx within this. A first value for the drill, not an SLO.
READ_OK_MS: Final = 2000.0
# The extract worker's Ollama timeout (`INTAKE_OLLAMA_TIMEOUT_S`) in the peer-unreachable fault:
# cut from the 120 s default so that the pause's failures take under a minute. A first value.
PEER_TIMEOUT_S: Final = 15.0
# The long-outage fault's INTAKE_EXTRACT_FREE_PROBES in its second half (follow-up 118): more
# than the failed probes its outage gives the document, so none of them uses an attempt. A first
# value for the drill, not a recommendation for N (row 640).
LONG_OUTAGE_FREE_PROBES: Final = 3
FREE_PROBES_ENV: Final = "INTAKE_EXTRACT_FREE_PROBES"
# The quota-429 fault's fake replies (Google-style bodies: the shared provider client reads
# `QuotaFailure` ids and `RetryInfo` from any provider's 429, `providers._quota_details`).
MINUTE_RETRY_AFTER_S: Final = 30
QUOTA_RETRY_AFTER_S: Final = 45
QUOTA_RETRY_DELAY_S: Final = 50
PER_MINUTE_QUOTA_ID: Final = "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"
PER_DAY_QUOTA_ID: Final = "GenerateRequestsPerDayPerProjectPerModel-FreeTier"
# The bulkhead-default fault: jobs started at once, and how long the fake holds each call (over
# `containment.BUSY_WAIT_S`, so the jobs without the slot defer).
BULKHEAD_DOCS: Final = 3
BULKHEAD_HOLD_S: Final = 20.0
# The queue-age fault sets one job's queue time back this far: past `containment.QUEUE_AGE_ALERT`
# (15 min), the shipped threshold (there is no setting for it).
QUEUE_AGE_BACKDATE_S: Final = 16 * 60
QUEUE_AGE_ALERT_TEXT: Final = "queue age alert: oldest due {stage} job"

# The drill receipt: what the fake model returns and what the PDF prints, so the rules ground
# every value and the sums check (D36). Synthetic. No subtotal line (as the runbook drill's):
# the parser's checked layout gives these lines as one visible line, and under receipt-rules-v6
# and v7 a line that also named a subtotal labelled no total (`rules.label_kinds`), so
# `near_label` sent every drill receipt to review and no fault could reach `delivered` (seen
# 2026-12-28 in an unrecorded scratch run on a dirty tree; follow-up 580). v8 fixed that
# (follow-up 610); the receipt stays without a subtotal so every fault keeps the receipt it had,
# and the `subtotal-receipt` check covers the subtotal.
RECEIPT_LINES: Final = ("LATTE 4.50", "MUFFIN 3.25", "TAX 0.62", "TOTAL 8.37")
DRILL_RECEIPT: Final[Mapping[str, Any]] = {
    "line_items": [
        {"name": "LATTE", "quantity": None, "unit_price": None, "price": "4.50", "add_ons": []},
        {"name": "MUFFIN", "quantity": None, "unit_price": None, "price": "3.25", "add_ons": []},
    ],
    "subtotal": None,
    "tax": "0.62",
    "service_charge": None,
    "discount": None,
    "total": "8.37",
    "cash": None,
    "change": None,
}
# The receipt with its subtotal (follow-up 610): the same honest receipt with SUBTOTAL 7.75
# printed. Under `receipt-rules-v6` and v7 it went to `needs_review` when the layout gave
# SUBTOTAL and TOTAL on one visible line; v8 places the total by its own label, so the
# `subtotal-receipt` check expects it accepted and delivered.
SUBTOTAL_RECEIPT_LINES: Final = (
    "LATTE 4.50",
    "MUFFIN 3.25",
    "SUBTOTAL 7.75",
    "TAX 0.62",
    "TOTAL 8.37",
)
SUBTOTAL_RECEIPT: Final[Mapping[str, Any]] = {**DRILL_RECEIPT, "subtotal": "7.75"}


# -- synthetic documents --------------------------------------------------------------------


def _pdf_text(line: str) -> str:
    return line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def receipt_pdf(n: int, body: Sequence[str] = RECEIPT_LINES) -> bytes:
    """A one-page PDF with a text layer: the drill receipt (or `body`) under a numbered header
    (so every document has its own hash). Built by hand, so the drill needs no PDF library."""
    lines = [f"DRILL CAFE #{n:03d}", *body]
    ops = ["BT", "/F1 14 Tf", "18 TL", "72 720 Td"]
    ops += [f"({_pdf_text(line)}) Tj T*" for line in lines]
    ops.append("ET")
    stream = "\n".join(ops).encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792]"
        b" /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


# -- measurements ---------------------------------------------------------------------------


def percentile(values: Sequence[float], q: float) -> float | None:
    """Nearest-rank percentile (q in 0..100); None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, min(len(ordered), math.ceil(q / 100 * len(ordered))))
    return ordered[rank - 1]


@dataclass(frozen=True)
class Sample:
    phase: str
    kind: str
    status: int | None
    ms: float
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status is not None and 200 <= self.status < 300 and self.ms <= READ_OK_MS


def latency_summary(samples: Sequence[Sample]) -> dict[str, Any]:
    """Count, failures (non-2xx, errors, or slower than READ_OK_MS) and latency spread."""
    ms = [s.ms for s in samples if s.status is not None]
    failed = [s for s in samples if not s.ok]
    return {
        "reads": len(samples),
        "not_answered": len(failed),
        "not_answered_examples": [asdict(s) for s in failed[:5]],
        "p50_ms": _round(percentile(ms, 50)),
        "p95_ms": _round(percentile(ms, 95)),
        "max_ms": _round(max(ms) if ms else None),
        "mean_ms": _round(statistics.fmean(ms) if ms else None),
    }


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 1)


# -- fake Ollama ----------------------------------------------------------------------------


class FakeOllama:
    """An Ollama `/api/chat` and `/api/tags` on loopback with a fixed reply. `hold(s)` holds
    every chat for `s` seconds (or until `release()`); `stop()` closes the listener, so calls
    are refused as with a stopped Ollama; `start()` comes back on the same port.
    `fail_next(n, ...)` answers the next `n` chats with an error reply instead (a 429, say);
    `reply_next(receipt)` answers the next successful chat with `receipt` instead of the drill
    receipt."""

    def __init__(self, model: str = FAKE_MODEL, port: int = 0) -> None:
        self.model = model
        self.port = port
        self.hold_s = 0.0
        self._release = threading.Event()
        self._lock = threading.Lock()
        self.in_flight = 0
        self.max_in_flight = 0
        self.chats = 0
        self.clients_gone = 0
        self.arrivals: list[float] = []
        self._errors: list[tuple[int, dict[str, str], bytes]] = []
        self._replies: list[Mapping[str, Any]] = []
        self.errors_sent = 0
        self._server: ThreadingHTTPServer | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def running(self) -> bool:
        return self._server is not None

    def reply_body(self, receipt: Mapping[str, Any] = DRILL_RECEIPT) -> bytes:
        content = json.dumps(receipt)
        reply = {
            "model": self.model,
            "message": {"role": "assistant", "content": content},
            "done": True,
            "done_reason": "stop",
        }
        return json.dumps(reply).encode()

    def tags_body(self) -> bytes:
        tag = {"name": self.model, "model": self.model, "digest": FAKE_DIGEST}
        return json.dumps({"models": [tag]}).encode()

    def hold(self, seconds: float) -> None:
        self._release.clear()
        self.hold_s = seconds
        with self._lock:
            self.max_in_flight = self.in_flight

    def release(self) -> None:
        self.hold_s = 0.0
        self._release.set()

    def fail_next(
        self, n: int, status: int, headers: Mapping[str, str] | None = None, body: bytes = b"{}"
    ) -> None:
        """The next `n` chats get `status` with `headers` and `body`, unheld; then the fixed
        reply again."""
        with self._lock:
            self._errors += [(status, dict(headers or {}), body)] * n

    def reply_next(self, receipt: Mapping[str, Any]) -> None:
        """The next successful chat answers `receipt`; then the drill receipt again."""
        with self._lock:
            self._replies.append(receipt)

    @property
    def errors_pending(self) -> int:
        with self._lock:
            return len(self._errors)

    def _chat(self) -> tuple[int, dict[str, str], bytes]:
        with self._lock:
            self.chats += 1
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.arrivals.append(time.monotonic())
            error = self._errors.pop(0) if self._errors else None
            if error is not None:
                self.errors_sent += 1
        try:
            if error is not None:
                return error
            if self.hold_s > 0:
                self._release.wait(self.hold_s)
            with self._lock:
                receipt = self._replies.pop(0) if self._replies else DRILL_RECEIPT
            return 200, {}, self.reply_body(receipt)
        finally:
            with self._lock:
                self.in_flight -= 1

    def start(self) -> None:
        fake = self

        class Handler(_QuietHandler):
            def do_POST(self) -> None:
                self._drain()
                if self.path != "/api/chat":
                    self._send(404, b"{}")
                    return
                status, headers, body = fake._chat()
                if not self._send(status, body, headers):
                    with fake._lock:
                        fake.clients_gone += 1

            def do_GET(self) -> None:
                if self.path == "/api/tags":
                    self._send(200, fake.tags_body())
                else:
                    self._send(404, b"{}")

        self._server = _serve(Handler, self.port)
        self.port = self._server.server_address[1]

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


def quota_body(quota_id: str, retry_delay_s: int | None = None) -> bytes:
    """A Google-style 429 body: one `QuotaFailure` violation and, given a delay, a `RetryInfo`.
    The shape the provider client reads (`providers._quota_details`); synthetic."""
    details: list[dict[str, Any]] = [
        {
            "@type": "type.googleapis.com/google.rpc.QuotaFailure",
            "violations": [{"quotaId": quota_id}],
        }
    ]
    if retry_delay_s is not None:
        details.append(
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": f"{retry_delay_s}s"}
        )
    error = {"code": 429, "status": "RESOURCE_EXHAUSTED", "details": details}
    return json.dumps({"error": error}).encode()


# -- tarpit -----------------------------------------------------------------------------------


class Tarpit:
    """A loopback listener that accepts every connection and never answers: a call waits until
    the client's own timeout. What a stopped peer behind Tailscale can look like, unlike a closed
    port on loopback, which refuses at once. `start()` binds `port` (0: a free one) as the fake
    Ollama's server does, so it can take over the fake's port; `stop()` closes the listener and
    every held connection."""

    def __init__(self, port: int = 0) -> None:
        self.port = port
        self.accepted = 0
        self.first_at: float | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._server: socketserver.ThreadingTCPServer | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def running(self) -> bool:
        return self._server is not None

    def _arrived(self) -> None:
        with self._lock:
            self.accepted += 1
            if self.first_at is None:
                self.first_at = time.monotonic()

    def start(self) -> None:
        tarpit = self
        self._stop.clear()

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                tarpit._arrived()
                tarpit._stop.wait()  # never reads, never answers

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True  # as http.server's, so the fake's port can be taken over

            def handle_error(self, request: Any, client_address: Any) -> None:
                if not isinstance(sys.exc_info()[1], ConnectionError):
                    super().handle_error(request, client_address)

        self._server = Server(("127.0.0.1", self.port), Handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self._stop.set()  # the held handlers return, and their connections close
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


# -- webhook receiver -----------------------------------------------------------------------


@dataclass(frozen=True)
class Received:
    at: float
    webhook_id: str | None
    document_id: str | None
    answered: int
    signature_ok: bool | None


class WebhookReceiver:
    """A webhook endpoint on loopback that answers `status` and records every request. With
    `secret` set it checks the Standard Webhooks signature (intake_api.deliver.sign)."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.secret: str | None = None
        self.received: list[Received] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self.port = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/hook"

    def _record(self, headers: Mapping[str, str], body: bytes) -> int:
        answered = self.status
        webhook_id = headers.get("webhook-id")
        document_id = None
        with contextlib.suppress(ValueError, AttributeError, TypeError):
            document_id = str(json.loads(body)["data"]["document_id"])
        with self._lock:
            self.received.append(
                Received(
                    time.monotonic(), webhook_id, document_id, answered, self._verify(headers, body)
                )
            )
        return answered

    def _verify(self, headers: Mapping[str, str], body: bytes) -> bool | None:
        if self.secret is None:
            return None
        from intake_api.deliver import sign

        try:
            expected = sign(
                self.secret,
                headers.get("webhook-id", ""),
                int(headers.get("webhook-timestamp", "")),
                body,
            )
        except ValueError:
            return False
        return expected in headers.get("webhook-signature", "").split()

    def for_document(self, document_id: str) -> list[Received]:
        with self._lock:
            return [r for r in self.received if r.document_id == document_id]

    def start(self) -> None:
        receiver = self

        class Handler(_QuietHandler):
            def do_POST(self) -> None:
                body = self._drain()
                headers = {k.lower(): v for k, v in self.headers.items()}
                self._send(receiver._record(headers, body), b"")

        self._server = _serve(Handler, self.port)
        self.port = self._server.server_address[1]

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


class _QuietHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _drain(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _send(self, status: int, body: bytes, headers: Mapping[str, str] | None = None) -> bool:
        """False if the client had gone (a killed worker's held call)."""
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return False
        return True


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        # A killed worker resets its kept-alive connection: expected in a drill, not an error.
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


def _serve(handler: type[BaseHTTPRequestHandler], port: int) -> ThreadingHTTPServer:
    server = _Server(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# -- the drill --------------------------------------------------------------------------------


# -- the shared object store and local paths (review of the e2e slice, H1 and M3) ---------------


async def delete_tenant_objects(
    inventory: Any, tenant_id: uuid.UUID, *, page: int = 1000
) -> dict[str, dict[str, int]]:
    """Deletes every object under `{tenant_id}/` in both buckets, then counts what is left
    there. Lists from the prefix (`start_after`) and stops at the first key outside it, so no
    other tenant's object is ever touched. Refuses the fixed tenants every database has.
    `inventory` is a `maintenance.ObjectInventory` (the maintenance keys' listing and delete)."""
    from intake_api.blobstore import ARTEFACTS, UPLOADS
    from intake_api.tenancy import LOCAL_DEV_TENANT_ID, PUBLIC_SAMPLES_TENANT_ID

    if tenant_id in (LOCAL_DEV_TENANT_ID, PUBLIC_SAMPLES_TENANT_ID):
        raise ValueError("never the fixed tenants: every database shares them")
    prefix = f"{tenant_id}/"
    out: dict[str, dict[str, int]] = {}
    for bucket in (UPLOADS, ARTEFACTS):
        removed, cursor = 0, prefix
        while True:
            listed = await inventory.list_objects(bucket, start_after=cursor, limit=page)
            mine = [o.key for o in listed if o.key.startswith(prefix)]
            for key in mine:
                await inventory.delete(bucket, key)
                removed += 1
            if len(mine) < len(listed) or len(listed) < page:
                break
            cursor = listed[-1].key
        left = await inventory.list_objects(bucket, start_after=prefix, limit=1)
        out[bucket] = {
            "removed": removed,
            "left": sum(1 for o in left if o.key.startswith(prefix)),
        }
    return out


def path_redactor(log_dir: Path, home: Path | None = None) -> Callable[[str], str]:
    """Replaces the log folder with `<log-dir>` and the home folder with `~` in a text, in any
    spelling a message may hold them (either slash, a repr's doubled backslashes, any case)."""
    rules: list[tuple[str, str]] = []
    for path, label in ((log_dir, "<log-dir>"), (home or Path.home(), "~")):
        paths = [path]
        with contextlib.suppress(OSError):
            paths.append(path.resolve())
        for p in paths:
            for form in (str(p), p.as_posix(), str(p).replace("\\", "\\\\")):
                if len(form) > 3:
                    rules.append((form, label))
    rules.sort(key=lambda r: len(r[0]), reverse=True)
    patterns = [(re.compile(re.escape(form), re.IGNORECASE), label) for form, label in rules]

    def fix(text: str) -> str:
        for pattern, label in patterns:
            text = pattern.sub(label.replace("\\", "\\\\"), text)
        return text

    return fix


def scrub(value: Any, fix: Callable[[str], str]) -> Any:
    """`value` with `fix` applied to every string in it (keys too) and every path."""
    if isinstance(value, str):
        return fix(value)
    if isinstance(value, Path):
        return fix(str(value))
    if isinstance(value, Mapping):
        return {scrub(k, fix): scrub(v, fix) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [scrub(v, fix) for v in value]
    return value


@dataclass
class Check:
    name: str
    ok: bool
    detail: Any = None


@dataclass
class Fault:
    name: str
    expectation: str
    injected: str = ""
    observed: dict[str, Any] = field(default_factory=dict)
    checks: list[Check] = field(default_factory=list)
    error: str | None = None
    duration_s: float | None = None

    @property
    def passed(self) -> bool:
        return self.error is None and bool(self.checks) and all(c.ok for c in self.checks)

    def check(self, name: str, ok: bool, detail: Any = None) -> bool:
        self.checks.append(Check(name, bool(ok), detail))
        return bool(ok)

    def as_json(self) -> dict[str, Any]:
        return {
            "fault": self.name,
            "expectation": self.expectation,
            "injected": self.injected,
            "passed": self.passed,
            "duration_s": self.duration_s,
            "checks": [asdict(c) for c in self.checks],
            "observed": self.observed,
            "error": self.error,
        }


def worker_env(base: Mapping[str, str], changes: Mapping[str, str | None] | None) -> dict[str, str]:
    """`base` with `changes` applied: a value replaces the variable, None removes it."""
    env = dict(base)
    for name, value in (changes or {}).items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    return env


# Sets a queued job's queue time back by `secs`, as `containment.queue_ages` reads it: its
# schedule when it has one, else its first `deferred` event (when it was queued). Admin only,
# on the scratch database.
_BACKDATE_EVENT: Final = (
    "UPDATE procrastinate_events SET at = now() - make_interval(secs => %s)"
    " WHERE job_id = %s AND type = 'deferred'"
)
_BACKDATE_SCHEDULE: Final = (
    "UPDATE procrastinate_jobs SET scheduled_at = now() - make_interval(secs => %s)"
    " WHERE id = %s AND status = 'todo' AND scheduled_at IS NOT NULL"
)
_QUEUED_AGE: Final = (
    "SELECT extract(epoch FROM now() - coalesce(j.scheduled_at,"
    " (SELECT min(e.at) FROM procrastinate_events e WHERE e.job_id = j.id AND e.type = 'deferred'),"
    " now())) FROM procrastinate_jobs j WHERE j.id = %s AND j.status = 'todo'"
)


def backdate_queued(conn: Any, job_id: int, secs: float) -> float | None:
    """Sets the todo job `job_id`'s queue time `secs` back (`_BACKDATE_*`; `conn` is an admin
    psycopg connection in autocommit) and returns its queue age in seconds as the queue-age
    alert computes it, or None if the job is no longer todo."""
    conn.execute(_BACKDATE_EVENT, (secs, job_id))
    conn.execute(_BACKDATE_SCHEDULE, (secs, job_id))
    row = conn.execute(_QUEUED_AGE, (job_id,)).fetchone()
    return None if row is None or row[0] is None else float(row[0])


# The pause's end brought forward to now (the quota-429 fault's stand-in for waiting out the
# quota pause's floor): the row is otherwise left as the pause set it, so the next call probes.
_END_PAUSE_NOW: Final = (
    "UPDATE provider_pauses SET paused_until = now() WHERE provider = %s AND paused_until > now()"
)


def end_pause_now(conn: Any, provider: str) -> int:
    """`_END_PAUSE_NOW` on an admin connection; the rows changed (0: no live pause)."""
    return int(conn.execute(_END_PAUSE_NOW, (provider,)).rowcount)


def wait_for(predicate: Callable[[], bool], timeout_s: float, interval_s: float = 0.5) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval_s)


@dataclass
class Proc:
    name: str
    popen: subprocess.Popen[bytes]
    log_path: Path
    log_file: IO[bytes]

    def alive(self) -> bool:
        return self.popen.poll() is None

    def log_has(self, text: str) -> bool:
        return text.encode() in self.log_path.read_bytes()

    def log_size(self) -> int:
        return len(self.log_path.read_bytes())

    def log_lines(self, text: str, start: int = 0) -> list[str]:
        """The log's lines from byte `start` that contain `text`."""
        tail = self.log_path.read_bytes()[start:].decode("utf-8", errors="replace")
        return [line for line in tail.splitlines() if text in line]

    def kill(self) -> None:
        if self.alive():
            self.popen.kill()  # TerminateProcess on Windows, SIGKILL elsewhere: no cleanup runs
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.popen.wait(timeout=30)
        self.log_file.close()


class ReadSampler(threading.Thread):
    """Reads through the API every `interval_s` (readiness, the document list, one document),
    tagged with the current phase."""

    def __init__(self, base_url: str, interval_s: float = 0.25) -> None:
        super().__init__(daemon=True)
        self.base_url = base_url
        self.interval_s = interval_s
        self.phase = "setup"
        self.document_id: str | None = None
        self.samples: list[Sample] = []
        self._stop = threading.Event()

    def run(self) -> None:
        import httpx

        with httpx.Client(base_url=self.base_url, timeout=10) as http:
            while not self._stop.is_set():
                paths = [("ready", "/healthz/ready"), ("list", "/documents?limit=20")]
                if self.document_id:
                    paths.append(("document", f"/documents/{self.document_id}"))
                for kind, path in paths:
                    phase = self.phase
                    t0 = time.perf_counter()
                    status: int | None = None
                    error: str | None = None
                    try:
                        status = http.get(path).status_code
                    except httpx.HTTPError as exc:
                        error = type(exc).__name__
                    ms = (time.perf_counter() - t0) * 1000
                    self.samples.append(Sample(phase, kind, status, ms, error))
                self._stop.wait(self.interval_s)

    def stop(self) -> None:
        self._stop.set()

    def of(self, phase: str) -> list[Sample]:
        return [s for s in list(self.samples) if s.phase == phase]


class TeardownError(RuntimeError):
    """One or more teardown steps failed; every step was still attempted."""


class Drill:
    def __init__(self, scratch: str, log_dir: Path, run_id: str) -> None:
        from intake_api.dbadmin import AdminSettings

        self.scratch = scratch
        self.log_dir = log_dir
        self.run_id = run_id
        self.admin_url = AdminSettings().admin_database_url
        self.tenant_id = uuid.uuid4()
        self.tenant_name = "Fault drill"
        self.tenant_slug = f"drill-{self.tenant_id.hex[:8]}"
        self.fake = FakeOllama()
        self.receiver = WebhookReceiver()
        self.api_port = free_port()
        self.api_url = f"http://127.0.0.1:{self.api_port}"
        self.procs: dict[str, Proc] = {}
        self.container = f"intake-drill-parse-{uuid.uuid4().hex[:8]}"
        self.container_image: str | None = None
        # The image's `org.opencontainers.image.revision` label (follow-up 331).
        self.container_revision: str | None = None
        # The running Compose `parser` service's image and its label (follow-up 366): every
        # parse of the run goes through it, so it is recorded beside the commit too.
        self.parser_image: str | None = None
        self.parser_revision: str | None = None
        self.sampler = ReadSampler(self.api_url)
        self.uploaded = 0
        self.events: list[dict[str, Any]] = []
        # What the teardown removed from the shared object store, and what it left there.
        self.store_cleanup: dict[str, Any] | None = None
        self.database_dropped = False
        self._admin: Any = None
        self._http: Any = None

    # -- setup and teardown -----------------------------------------------------------------

    def note(self, message: str, **extra: Any) -> None:
        self.events.append({"at": datetime.now(UTC).isoformat(), "event": message, **extra})
        print(f"[drill] {message}" + (f" {extra}" if extra else ""), flush=True)

    def setup_database(self) -> None:
        import psycopg
        from pydantic import SecretStr

        from intake_api.dbadmin import (
            bootstrap,
            libpq_dsn,
            local_role_passwords,
            migrate,
            set_role_passwords,
            with_database,
        )
        from intake_api.devsetup import database_password
        from intake_api.settings import with_password

        bootstrap(self.admin_url, self.scratch, recreate=True)
        passwords = local_role_passwords()
        set_role_passwords(self.admin_url, passwords)
        migrator = with_database(self.admin_url, user="migrator", database=self.scratch)
        secret = database_password("migrator")
        migrate(with_password(migrator, SecretStr(secret) if secret else None))
        set_role_passwords(self.admin_url, passwords)
        dsn = libpq_dsn(with_database(self.admin_url, database=self.scratch))
        self._admin = psycopg.connect(dsn, autocommit=True)
        self._admin.execute(
            "INSERT INTO tenants (id, slug, name) VALUES (%s, %s, %s)",
            (self.tenant_id, self.tenant_slug, self.tenant_name),
        )
        self.note("scratch database built", database=self.scratch)

    def sql(self, query: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        return list(self._admin.execute(query, params).fetchall())

    def _env(self, role: str, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        # A clean INTAKE_* environment: nothing from the caller's shell leaks in.
        env = {k: v for k, v in os.environ.items() if not k.startswith(("INTAKE_", "POSTGRES_"))}
        env.update(
            {
                "PYTHONUNBUFFERED": "1",
                "INTAKE_DATABASE_URL": f"postgresql+psycopg://{role}@127.0.0.1:5432/{self.scratch}",
                "INTAKE_PIPELINE_VERSION": "fault-drill",
                # Empty DSNs turn Sentry off (they win over infra/local/sentry.env): the drill's
                # deliberate dead stages are not issues and don't use the monthly error quota.
                "INTAKE_SENTRY_DSN_API": "",
                "INTAKE_SENTRY_DSN_WORKER": "",
            }
        )
        env.update(extra or {})
        return env

    def _loopback_webhooks(self) -> dict[str, str]:
        # Plain http to the drill's receiver only: loopback on, and only its port allowed.
        return {
            "INTAKE_WEBHOOK_ALLOW_LOOPBACK": "true",
            "INTAKE_WEBHOOK_LOOPBACK_PORTS": str(self.receiver.port),
        }

    def _spawn(self, name: str, argv: list[str], env: Mapping[str, str]) -> Proc:
        log_path = self.log_dir / f"{name}-{len(self.procs)}.log"
        log_file = log_path.open("wb")
        popen = subprocess.Popen(
            [sys.executable, *argv], cwd=API_DIR, env=dict(env), stdout=log_file, stderr=log_file
        )
        proc = Proc(name, popen, log_path, log_file)
        self.procs[f"{name}-{len(self.procs)}"] = proc
        return proc

    def start_api(self) -> Proc:
        env = self._env(
            "api",
            {
                "INTAKE_PORT": str(self.api_port),
                "INTAKE_DEV_TENANT_ID": str(self.tenant_id),
                **self._loopback_webhooks(),
            },
        )
        proc = self._spawn("api", ["-m", "intake_api"], env)
        import httpx

        def ready() -> bool:
            if not proc.alive():
                raise RuntimeError(
                    f"the API exited ({proc.popen.returncode}); see {proc.log_path.name}"
                    " in the log folder"
                )
            try:
                return httpx.get(f"{self.api_url}/healthz/ready", timeout=2).status_code == 200
            except httpx.HTTPError:
                return False

        if not wait_for(ready, 60):
            raise RuntimeError("the API did not become ready")
        self._http = httpx.Client(base_url=self.api_url, timeout=30)
        self.note("API ready", port=self.api_port)
        return proc

    def stage_env(self, stage: str, concurrency: int) -> dict[str, str]:
        """The variables one worker gets on top of `_env` (scripts/e2e_slice.py overrides it)."""
        if stage == "extract":
            return {
                "INTAKE_EXTRACT_MODE": "text",
                "INTAKE_OLLAMA_URL": self.fake.url,
                "INTAKE_OLLAMA_MODEL": FAKE_MODEL,
                "INTAKE_EXTRACT_PROVIDER": "ollama",
                # The per-provider bulkhead (ADR 0015 2.3; default 1 call per process) raised to
                # the worker's concurrency, so the held-replies fault can hold that many calls.
                "INTAKE_OLLAMA_MAX_CONCURRENCY": str(concurrency),
                # Empty switches Gemini off even if a key file exists: no paid or remote call.
                "INTAKE_GEMINI_API_KEY": "",
                # The default (maintainer decision A10), set so the quota-429 fault doesn't
                # depend on it: a per-day quota 429 pauses the provider at once.
                "INTAKE_EXTRACT_PAUSE_ON_QUOTA": "true",
            }
        if stage == "deliver":
            return self._loopback_webhooks()
        if stage == "maintenance":
            # Never a delete pass from a scratch database over the shared store (H1); the
            # sweep also refuses any database but INTAKE_ORPHAN_SWEEP_DATABASE.
            return {"INTAKE_ORPHAN_SWEEP": "off"}
        return {}

    def start_worker(
        self, stage: str, concurrency: int = 1, env: Mapping[str, str | None] | None = None
    ) -> Proc:
        """One worker. `env` changes `stage_env` for this process: a value replaces the
        variable, None removes it (so the setting's default applies)."""
        role = {
            "extract": "extract",
            "validate": "validate",
            "deliver": "deliver",
            "maintenance": "maintenance",
        }[stage]
        extra = worker_env(self.stage_env(stage, concurrency), env)
        code = (
            "import sys; sys.argv[0] = 'intake-worker'; from intake_api.worker import main; main()"
        )
        proc = self._spawn(
            stage, ["-c", code, stage, "--concurrency", str(concurrency)], self._env(role, extra)
        )

        def started() -> bool:
            if not proc.alive():
                raise RuntimeError(
                    f"worker {stage} exited; see {proc.log_path.name} in the log folder"
                )
            return proc.log_has("worker starting")

        if not wait_for(started, 60):
            raise RuntimeError(f"worker {stage} did not start")
        self.note(
            "worker started",
            stage=stage,
            pid=proc.popen.pid,
            concurrency=concurrency,
            **({"env_changed": sorted(env)} if env else {}),
        )
        return proc

    def restart_worker(
        self,
        old: Proc,
        stage: str,
        concurrency: int = 1,
        env: Mapping[str, str | None] | None = None,
    ) -> Proc:
        """Hard-kills `old` (call it only while that worker is idle) and starts a new one."""
        old.kill()
        return self.start_worker(stage, concurrency, env)

    def start_parse_driver(self) -> None:
        url = f"postgresql+psycopg://parse_driver@db:5432/{self.scratch}"
        subprocess.run(
            [
                "docker",
                "compose",
                "run",
                "-d",
                "--rm",
                "--no-deps",
                "--name",
                self.container,
                "-e",
                f"INTAKE_DATABASE_URL={url}",
                "parse-driver",
            ],
            cwd=REPO,
            check=True,
            capture_output=True,
        )
        self.container_image = _docker("inspect", "--format", "{{.Image}}", self.container)
        self.container_revision = image_revision(_docker, self.container)
        self.parser_image, self.parser_revision = service_image(_docker, "parser")

        def started() -> bool:
            return "worker starting" in _docker("logs", self.container, stderr=True)

        if not wait_for(started, 90, 1):
            raise RuntimeError("the parse-driver container did not start its worker")
        self.note("parse driver started", container=self.container)

    def teardown(self, keep_db: bool) -> None:
        """Every step on its own (review L2): one that raises never skips the next, so the
        store cleanup and the drop are always attempted. A failed step is noted; after the last
        one, a `TeardownError` names them all. A store cleanup that fails is recorded in
        `store_cleanup` instead (the record's teardown check reads it).

        With `keep_db` the run tenant's objects stay too (review M1): the kept database's rows
        point at them, so deleting them would leave it unreadable. `store_cleanup` says so and
        the tenant ID is printed for a cleanup by hand."""
        failed: list[str] = []

        def step(name: str, action: Callable[[], object]) -> bool:
            try:
                action()
            except Exception as exc:
                failed.append(f"{name}: {type(exc).__name__}: {exc}")
                self.note("teardown step failed", step=name, error=f"{type(exc).__name__}: {exc}")
                return False
            return True

        step("sampler", self.sampler.stop)
        for stage, proc in self.procs.items():
            step(f"stop {stage}", proc.kill)
        if self._http is not None:
            step("http client", self._http.close)
        step("parse-driver log", self.save_parse_driver_log)
        step("remove container", self.remove_container)
        step("fake release", self.fake.release)
        step("fake stop", self.fake.stop)
        step("receiver", self.receiver.stop)
        if self._admin is not None:
            step("admin connection", self._admin.close)
        if keep_db:
            self.store_cleanup = {"skipped": "keep-db"}
            self.note(
                "store objects kept with the database (--keep-db): remove them by hand later",
                tenant_id=str(self.tenant_id),
            )
        else:
            try:
                self.remove_store_objects()
            except Exception as exc:  # recorded; the database is still dropped
                self.store_cleanup = {"error": f"{type(exc).__name__}: {exc}"}
                self.note("store objects not removed", error=self.store_cleanup["error"])
            self.database_dropped = step("drop database", self.drop_database)
        self.note("teardown done", database_dropped=self.database_dropped)
        if failed:
            raise TeardownError("; ".join(failed))

    def save_parse_driver_log(self) -> None:
        with contextlib.suppress(subprocess.CalledProcessError, OSError):
            (self.log_dir / "parse-driver.log").write_text(
                _docker("logs", self.container, stderr=True), encoding="utf-8"
            )

    def remove_container(self) -> None:
        subprocess.run(
            ["docker", "rm", "-f", self.container], cwd=REPO, check=False, capture_output=True
        )

    def drop_database(self) -> None:
        import psycopg
        from psycopg import sql

        from intake_api.dbadmin import libpq_dsn

        with psycopg.connect(libpq_dsn(self.admin_url), autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    sql.Identifier(self.scratch)
                )
            )

    def remove_store_objects(self) -> None:
        """The run tenant's objects out of the shared store, with the maintenance keys (list
        and delete; ADR 0013 amendment of 2026-12-27). A fresh tenant per run, so only this
        run's objects are under its prefix."""
        from intake_api.blobstore import open_inventory
        from intake_api.settings import load_settings

        async def remove() -> dict[str, dict[str, int]]:
            async with open_inventory(load_settings("maintenance")) as inventory:
                return await delete_tenant_objects(inventory, self.tenant_id)

        loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
        self.store_cleanup = asyncio.run(remove(), loop_factory=loop_factory)
        self.note("store objects removed", **self.store_cleanup)

    # -- API calls and observations ----------------------------------------------------------

    def upload(self, body: Sequence[str] = RECEIPT_LINES) -> str:
        self.uploaded += 1
        n = self.uploaded
        r = self._http.post(
            "/documents",
            files={"file": (f"drill-{n:03d}.pdf", receipt_pdf(n, body), "application/pdf")},
        )
        r.raise_for_status()
        return str(r.json()["id"])

    def register_webhook(self) -> None:
        r = self._http.post("/webhooks", json={"url": self.receiver.url})
        r.raise_for_status()
        self.receiver.secret = r.json()["secret"]  # held in memory only, for the signature check
        self.note("webhook endpoint registered")

    def retry(self, document_id: str) -> int:
        generation = self.doc(document_id)["generation"]
        r = self._http.post(f"/documents/{document_id}/retry", json={"generation": generation})
        return int(r.status_code)

    def doc(self, document_id: str) -> dict[str, Any]:
        rows = self.sql(
            "SELECT position, stage_status, failed_stage, generation FROM documents WHERE id = %s",
            (document_id,),
        )
        position, stage_status, failed_stage, generation = rows[0]
        return {
            "position": position,
            "stage_status": stage_status,
            "failed_stage": failed_stage,
            "generation": generation,
        }

    def at(self, document_id: str, position: str, stage_status: str = "ok") -> bool:
        d = self.doc(document_id)
        return bool(d["position"] == position and d["stage_status"] == stage_status)

    def stage_runs(self, document_id: str) -> list[dict[str, Any]]:
        rows = self.sql(
            "SELECT stage, attempt, outcome, error_class,"
            " extract(epoch FROM finished_at - started_at)"
            " FROM stage_runs WHERE document_id = %s ORDER BY started_at, attempt",
            (document_id,),
        )
        return [
            {
                "stage": s,
                "attempt": a,
                "outcome": o,
                "error_class": e,
                "seconds": None if d is None else round(float(d), 2),
            }
            for s, a, o, e, d in rows
        ]

    def jobs(self, document_id: str) -> list[dict[str, Any]]:
        rows = self.sql(
            "SELECT queue_name, status::text, attempts FROM procrastinate_jobs"
            " WHERE args->>'document_id' = %s ORDER BY id",
            (document_id,),
        )
        return [{"queue": q, "status": s, "attempts": a} for q, s, a in rows]

    def extractions(self, document_id: str) -> list[dict[str, Any]]:
        rows = self.sql(
            "SELECT outcome, provider, model_served, latency_ms FROM extraction_runs"
            " WHERE document_id = %s ORDER BY created_at",
            (document_id,),
        )
        return [
            {"outcome": o, "provider": p, "model_served": m, "latency_ms": ms}
            for o, p, m, ms in rows
        ]

    def deliveries(self, document_id: str) -> list[dict[str, Any]]:
        rows = self.sql(
            "SELECT event_id, status, attempts, last_status_code, last_error_class"
            " FROM deliveries WHERE document_id = %s ORDER BY created_at",
            (document_id,),
        )
        return [
            {"event_id": e, "status": s, "attempts": a, "last_status_code": c, "last_error": x}
            for e, s, a, c, x in rows
        ]

    def verdicts(self, document_id: str) -> list[dict[str, Any]]:
        rows = self.sql(
            "SELECT rules_version, decision, verdict->'fields'->>'total'"
            " FROM validation_results WHERE document_id = %s ORDER BY created_at",
            (document_id,),
        )
        return [{"rules_version": v, "decision": d, "total": t} for v, d, t in rows]

    def provider_pause(self, provider: str) -> dict[str, Any] | None:
        """The pause row; `paused` is a live pause (its end ahead), `cleared` no pause at all
        (a success cleared it), `pause_s` the length the pause was set for (from its last
        update), `left_s` what is left of it."""
        rows = self.sql(
            "SELECT consecutive_failures, pauses, paused_until > now(), paused_until IS NULL,"
            " reason, probe_token IS NOT NULL, extract(epoch FROM paused_until - updated_at),"
            " extract(epoch FROM paused_until - now())"
            " FROM provider_pauses WHERE provider = %s",
            (provider,),
        )
        if not rows:
            return None
        failures, pauses, paused, cleared, reason, probing, pause_s, left_s = rows[0]
        return {
            "consecutive_failures": failures,
            "pauses": pauses,
            "paused": bool(paused),
            "cleared": bool(cleared),
            "reason": reason,
            "probing": probing,
            "pause_s": None if pause_s is None else round(float(pause_s), 1),
            "left_s": None if left_s is None else round(float(left_s), 1),
        }

    def db_now(self) -> datetime:
        now: datetime = self.sql("SELECT now()")[0][0]
        return now

    def todo_job(self, document_id: str, queue_name: str) -> dict[str, Any] | None:
        """The document's waiting job on `queue_name`: its id and how far ahead it is scheduled
        (None: no schedule, due now)."""
        rows = self.sql(
            "SELECT id, extract(epoch FROM scheduled_at - now()), scheduled_at"
            " FROM procrastinate_jobs WHERE args->>'document_id' = %s AND queue_name = %s"
            " AND status = 'todo' ORDER BY id DESC LIMIT 1",
            (document_id, queue_name),
        )
        if not rows:
            return None
        job_id, ahead, at = rows[0]
        return {
            "id": int(job_id),
            "ahead_s": None if ahead is None else round(float(ahead), 1),
            "scheduled_at": at,
        }

    def deferral_after_error(self, document_id: str) -> float | None:
        """Seconds from the document's latest failed extract call (its `extraction_runs` row)
        to its extract job's schedule: how long the deferral of that call's error waits."""
        rows = self.sql(
            "SELECT extract(epoch FROM j.scheduled_at - r.created_at)"
            " FROM procrastinate_jobs j, LATERAL (SELECT max(created_at) AS created_at"
            " FROM extraction_runs WHERE document_id = %s AND outcome = 'error') r"
            " WHERE j.args->>'document_id' = %s AND j.queue_name = 'extract'"
            " AND j.status = 'todo' AND j.scheduled_at IS NOT NULL ORDER BY j.id DESC LIMIT 1",
            (document_id, document_id),
        )
        return None if not rows or rows[0][0] is None else round(float(rows[0][0]), 1)

    def deferred_runs(self, document_id: str, reason: str) -> int:
        return sum(
            1
            for r in self.stage_runs(document_id)
            if r["stage"] == "extract" and r["outcome"] == "deferred" and r["error_class"] == reason
        )

    def ticks_since(self, task: str, since: datetime) -> int:
        """The maintenance task's runs that started after `since` and succeeded."""
        rows = self.sql(
            "SELECT count(DISTINCT j.id) FROM procrastinate_jobs j JOIN procrastinate_events e"
            " ON e.job_id = j.id WHERE j.task_name = %s AND j.status = 'succeeded'"
            " AND e.type = 'started' AND e.at > %s",
            (task, since),
        )
        return int(rows[0][0])

    def readiness(self) -> dict[str, Any]:
        """`GET /healthz/ready`: the HTTP status, the overall status and each listed provider's
        provider, state and reason (no times)."""
        r = self._http.get("/healthz/ready")
        body = r.json()
        return {
            "status_code": r.status_code,
            "status": body.get("status"),
            "providers": [
                {k: p.get(k) for k in ("provider", "state", "reason")}
                for p in body.get("providers") or []
            ],
        }

    def extract_sessions(self) -> dict[str, int]:
        rows = self.sql(
            "SELECT coalesce(state, 'unknown'), count(*) FROM pg_stat_activity"
            " WHERE datname = %s AND usename = 'extract' GROUP BY 1",
            (self.scratch,),
        )
        return {state: int(n) for state, n in rows}

    def snapshot(self, document_id: str) -> dict[str, Any]:
        received = self.receiver.for_document(document_id)
        return {
            "document": self.doc(document_id),
            "stage_runs": self.stage_runs(document_id),
            "jobs": self.jobs(document_id),
            "extraction_runs": self.extractions(document_id),
            "deliveries": self.deliveries(document_id),
            "webhooks_received": [
                {"webhook_id": r.webhook_id, "answered": r.answered, "signature_ok": r.signature_ok}
                for r in received
            ],
        }

    def delivered_once(self, fault: Fault, document_id: str, prefix: str = "") -> None:
        """The end state every fault must reach: delivered, one successful extract run, one
        delivered delivery row, and one event ID at the receiver (sent again only on a retry)."""
        runs = self.stage_runs(document_id)
        rows = self.deliveries(document_id)
        received = self.receiver.for_document(document_id)
        accepted = [r for r in received if 200 <= r.answered < 300]
        fault.check(f"{prefix}delivered", self.at(document_id, "delivered"), self.doc(document_id))
        fault.check(
            f"{prefix}one succeeded extract run",
            sum(1 for r in runs if r["stage"] == "extract" and r["outcome"] == "succeeded") == 1,
        )
        fault.check(
            f"{prefix}one valid extraction",
            sum(1 for e in self.extractions(document_id) if e["outcome"] == "valid") == 1,
            [e["outcome"] for e in self.extractions(document_id)],
        )
        fault.check(
            f"{prefix}one delivery row, delivered",
            len(rows) == 1 and rows[0]["status"] == "delivered",
            rows,
        )
        fault.check(
            f"{prefix}one event ID at the receiver, signature valid",
            len({r.webhook_id for r in received}) == 1
            and len(accepted) >= 1
            and all(r.signature_ok for r in received),
            len(received),
        )

    def reads(self, fault: Fault, phase: str) -> dict[str, Any]:
        summary = latency_summary(self.sampler.of(phase))
        fault.check(
            f"API answered every read within {READ_OK_MS:.0f} ms",
            summary["reads"] > 0 and summary["not_answered"] == 0,
            {k: summary[k] for k in ("reads", "not_answered", "p95_ms", "max_ms")},
        )
        return summary


def _docker(*args: str, stderr: bool = False) -> str:
    result = subprocess.run(
        ["docker", *args],
        cwd=REPO,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return (result.stdout + (result.stderr if stderr else "")).strip()


REVISION_LABEL: Final = "org.opencontainers.image.revision"
# The shortest commit prefix taken as naming a commit (git's own default abbreviation).
_MIN_REVISION_CHARS: Final = 7


def image_revision(docker: Callable[..., str], container: str) -> str | None:
    """The commit the container's image says it was built from (`REVISION_LABEL`, set from
    `INTAKE_GIT_REVISION` by compose.yaml; follow-ups 44, 331): None with no label or when
    docker can't say. Never raises: a missing label is recorded, it never stops a run."""
    try:
        label = docker(
            "inspect", "--format", f'{{{{index .Config.Labels "{REVISION_LABEL}"}}}}', container
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    label = label.strip()
    return None if label in ("", "<no value>") else label


def service_image(docker: Callable[..., str], service: str) -> tuple[str | None, str | None]:
    """A running Compose service's image ID and revision label (`image_revision`; follow-up
    366: the `parser` service, which every parse of a run goes through). (None, None) when the
    service has no running container or docker can't say. Never raises."""
    try:
        containers = docker("compose", "ps", "-q", service).split()
    except (OSError, subprocess.CalledProcessError):
        return None, None
    if not containers:
        return None, None
    container = containers[0]
    try:
        image = docker("inspect", "--format", "{{.Image}}", container).strip() or None
    except (OSError, subprocess.CalledProcessError):
        return None, None
    return image, image_revision(docker, container)


def revision_record(
    label: str | None, commit: str | None, *, image: str = "parse-driver"
) -> dict[str, Any]:
    """An image's revision label (the parse-driver's, or the `image` named) beside the recorded
    commit. `matches_commit` is
    true only when both name the same commit (one a prefix of the other, at least 7 hex
    characters); an absent or "unknown" label, or no commit, is not a match. A mismatch marks
    the record; it never fails the run (a stale image runs old parse code under a new commit).

    It checks the label only, not the image's contents. The documented build labels with
    `git describe --always --dirty --abbrev=40 --exclude="*"`, so an image built from a tree
    with uncommitted tracked changes reads `<sha>-dirty` and never matches (untracked files are
    not seen by `--dirty`); a label set by hand is taken at its word (follow-up 810)."""
    commit = None if commit is None else commit.strip() or None
    a, b = (label or "").lower(), (commit or "").lower()
    named = (
        len(a) >= _MIN_REVISION_CHARS
        and len(b) >= _MIN_REVISION_CHARS
        and re.fullmatch(r"[0-9a-f]+", a) is not None
        and re.fullmatch(r"[0-9a-f]+", b) is not None
    )
    matches = named and (a.startswith(b) or b.startswith(a))
    note: str | None = None
    if not matches:
        if label is None:
            note = f"the {image} image has no revision label: rebuild it from this commit"
        elif label == "unknown":
            note = (
                f"the {image} image was built without INTAKE_GIT_REVISION: whether it is"
                " this commit's code is not known"
            )
        elif commit is None:
            note = f"no commit recorded to compare the {image} image's revision with"
        elif label.lower().endswith("-dirty"):
            note = (
                f"the {image} image was built from {label}: uncommitted changes on top of"
                " that commit, so it may run parse code no commit holds; rebuild from a clean tree"
            )
        else:
            note = (
                f"the {image} image was built from {label}, not the recorded commit"
                f" {commit}: it may run other parse code"
            )
    return {"label": label, "commit": commit, "matches_commit": matches, "note": note}


# -- the faults -------------------------------------------------------------------------------


@contextlib.contextmanager
def phase(drill: Drill, fault: Fault, document_id: str | None = None) -> Iterator[None]:
    drill.sampler.phase = fault.name
    drill.sampler.document_id = document_id
    drill.note("fault starts", fault=fault.name)
    t0 = time.monotonic()
    try:
        yield
    except Exception as exc:  # recorded; the next fault still runs
        fault.error = f"{type(exc).__name__}: {exc}"
        drill.note("fault errored", fault=fault.name, error=fault.error)
    finally:
        fault.duration_s = round(time.monotonic() - t0, 1)
        drill.note("fault ends", fault=fault.name, passed=fault.passed)


def baseline(drill: Drill) -> Fault:
    fault = Fault(
        "baseline",
        "No fault: one receipt goes from upload to a signed, delivered webhook. The control for "
        "the others, and the API read latency to compare with.",
        injected="nothing",
    )
    with phase(drill, fault):
        doc = drill.upload()
        drill.sampler.document_id = doc
        t0 = time.monotonic()
        wait_for(lambda: drill.at(doc, "delivered"), 180)
        fault.observed["upload_to_delivered_s"] = round(time.monotonic() - t0, 1)
        drill.delivered_once(fault, doc)
        fault.observed["api_reads"] = drill.reads(fault, fault.name)
        fault.observed["document"] = drill.snapshot(doc)
    return fault


def subtotal_receipt(drill: Drill) -> Fault:
    """Not a fault: the honest receipt with a subtotal, delivered (follow-up 610)."""
    fault = Fault(
        "subtotal-receipt",
        "No fault: the drill receipt with SUBTOTAL 7.75 printed (an honest receipt) is accepted "
        "with its total trusted and delivered once, though the parser's layout gives SUBTOTAL "
        "and TOTAL on one visible line: `receipt-rules-v8` places the total by its own label "
        "there. Under v6 and v7 it went to needs_review (follow-up 610).",
        injected="nothing (a receipt with a subtotal)",
    )
    with phase(drill, fault):
        drill.fake.reply_next(SUBTOTAL_RECEIPT)
        doc = drill.upload(SUBTOTAL_RECEIPT_LINES)
        drill.sampler.document_id = doc
        reached = wait_for(lambda: drill.at(doc, "delivered"), 180)
        fault.check("reached delivered (follow-up 610)", reached, drill.doc(doc))
        verdicts = drill.verdicts(doc)
        fault.check(
            "one verdict, accepted, total trusted",
            len(verdicts) == 1
            and verdicts[0]["decision"] == "accepted"
            and verdicts[0]["total"] == "trusted",
            verdicts,
        )
        drill.delivered_once(fault, doc)
        fault.observed["document"] = drill.snapshot(doc)
    return fault


def worker_killed(drill: Drill, extract: Proc) -> tuple[Fault, Proc]:
    from intake_api import queue

    fault = Fault(
        "worker-killed",
        "ADR 0011 acceptance and ADR 0015 2.4: a worker killed mid-job is retried by the "
        "maintenance worker's stalled-job check (no heartbeat for "
        f"{queue.STALLED_AFTER_S:.0f} s, checked every minute) and the document finishes "
        "exactly once in effect.",
        injected="the real `intake-worker extract` process hard-killed (TerminateProcess / "
        "SIGKILL) while its model call was held open by the fake Ollama",
    )
    new = extract
    with phase(drill, fault):
        drill.fake.hold(300)
        doc = drill.upload()
        drill.sampler.document_id = doc
        in_call = wait_for(lambda: drill.fake.in_flight >= 1, 120)
        fault.check("the model call was in flight when the worker was killed", in_call)
        extract.kill()
        killed_at = time.monotonic()
        drill.note("extract worker killed", pid=extract.popen.pid)
        drill.fake.release()
        fault.observed["right_after_kill"] = {
            "jobs": drill.jobs(doc),
            "runs": drill.stage_runs(doc),
        }
        fault.check(
            "the killed job was left `doing`",
            any(j["queue"] == "extract" and j["status"] == "doing" for j in drill.jobs(doc)),
        )
        new = drill.start_worker("extract", concurrency=IN_FLIGHT)
        limit = queue.STALLED_AFTER_S + 60 + 90
        done = wait_for(lambda: drill.at(doc, "delivered"), limit, 1)
        recovered = round(time.monotonic() - killed_at, 1)
        fault.observed["kill_to_delivered_s"] = recovered if done else None
        fault.check(f"recovered within {limit:.0f} s of the kill", done, recovered)
        runs = drill.stage_runs(doc)
        fault.check(
            "the lost attempt's stage run was closed as WorkerLost",
            any(r["stage"] == "extract" and r["error_class"] == "WorkerLost" for r in runs),
        )
        drill.delivered_once(fault, doc)
        fault.observed["api_reads"] = drill.reads(fault, fault.name)
        fault.observed["fake_ollama_clients_gone"] = drill.fake.clients_gone
        fault.observed["document"] = drill.snapshot(doc)
    return fault, new


def waits_on_pause(deferred: Sequence[Mapping[str, Any]]) -> bool:
    """True when there are deferred extract runs and each waits on the provider pause: a plain
    `ProviderPaused` deferral or, with `INTAKE_EXTRACT_FREE_PROBES` above 0, a free probe's
    `ProviderProbeFailed` (follow-up 671), the set `containment.WAITING_ON_PAUSE`."""
    from intake_api import containment

    return bool(deferred) and all(
        r["error_class"] in containment.WAITING_ON_PAUSE for r in deferred
    )


def provider_down(drill: Drill) -> Fault:
    from intake_api import containment, queue

    attempts = queue.retry_policy("extract").max_attempts
    trip = containment.PAUSE_AFTER_FAILURES
    fault = Fault(
        "provider-down",
        "ADR 0015 2.1/2.3: connection refused is transient; the queue retries with exponential "
        f"backoff and full jitter, and after {trip} failures in a row the provider pause stops "
        "the calls: the document defers (`waiting`, `ProviderPaused`, not an attempt) instead "
        "of going `dead`. Once the provider is back, the pause's probe succeeds and the "
        f"document finishes on its own, within {attempts} attempts and with no operator retry. "
        "The API keeps answering.",
        injected="the fake Ollama's listener closed (every connection refused) until the "
        "provider pause had started and the document was waiting, then restored on the same "
        "port; no operator action",
    )
    with phase(drill, fault):
        drill.fake.stop()
        doc = drill.upload()
        drill.sampler.document_id = doc
        t0 = time.monotonic()

        def paused() -> bool:
            state = drill.provider_pause("ollama")
            return bool(state and state["paused"])

        started = wait_for(paused, 240, 0.5)
        fault.observed["upload_to_pause_s"] = round(time.monotonic() - t0, 1) if started else None
        pause = drill.provider_pause("ollama")
        fault.observed["pause_when_started"] = pause
        fault.check(
            f"the provider pause started after {trip} failures in a row",
            started and pause is not None and pause["consecutive_failures"] == trip,
            pause,
        )
        waiting = wait_for(lambda: drill.at(doc, "parsed", "waiting"), 60, 0.5)
        fault.check("the document waits at `parsed`, not dead", waiting, drill.doc(doc))
        runs = [r for r in drill.stage_runs(doc) if r["stage"] == "extract"]
        fault.observed["extract_runs_while_down"] = runs
        calls = [r for r in runs if r["outcome"] not in ("deferred", "running")]
        deferred = [r for r in runs if r["outcome"] == "deferred"]
        fault.check(
            f"{trip} attempts called the provider, all ProviderUnavailableError (transient)",
            len(calls) == trip
            and all(r["error_class"] == "ProviderUnavailableError" for r in calls),
            [(r["outcome"], r["error_class"]) for r in calls],
        )
        fault.check(
            "the deferred runs wait on the pause (ProviderPaused, or ProviderProbeFailed)",
            waits_on_pause(deferred),
            [r["error_class"] for r in deferred],
        )
        fault.observed["api_reads_while_down"] = drill.reads(fault, fault.name)
        drill.sampler.phase = f"{fault.name}/recovery"
        drill.fake.start()
        t1 = time.monotonic()
        went_dead: list[bool] = []

        def delivered() -> bool:
            d = drill.doc(doc)
            if d["stage_status"] == "dead":
                went_dead.append(True)
            return bool(d["position"] == "delivered")

        # The pause's end, then up to the resume jitter, then the probe and the pipeline.
        limit = containment.PAUSE_BASE_S + containment.RESUME_JITTER_S + 90
        done = wait_for(delivered, limit, 1)
        fault.observed["restore_to_delivered_s"] = round(time.monotonic() - t1, 1) if done else None
        fault.check(
            f"delivered within {limit:.0f} s of the restore, with no operator retry",
            done,
            drill.doc(doc),
        )
        fault.check("never `dead` while recovering", not went_dead)
        runs = [r for r in drill.stage_runs(doc) if r["stage"] == "extract"]
        used = [r for r in runs if r["outcome"] not in ("deferred", "running")]
        fault.check(
            f"at most {attempts} attempts called the provider", len(used) <= attempts, len(used)
        )
        pause = drill.provider_pause("ollama")
        fault.observed["pause_after_recovery"] = pause
        fault.check(
            "the probe's success cleared the pause",
            pause is not None and pause["cleared"] and pause["consecutive_failures"] == 0,
            pause,
        )
        drill.delivered_once(fault, doc)
        fault.observed["document"] = drill.snapshot(doc)
    return fault


def peer_unreachable(drill: Drill, extract: Proc) -> tuple[Fault, Proc]:
    from intake_api import containment, queue

    attempts = queue.retry_policy("extract").max_attempts
    trip = containment.PAUSE_AFTER_FAILURES
    fault = Fault(
        "peer-unreachable",
        "ADR 0015 2.1/2.3 (follow-up 84): a peer that accepts the connection and never answers "
        "(a stopped Ollama behind Tailscale can) is a timeout, transient like a refusal: each "
        f"call waits the Ollama timeout ({PEER_TIMEOUT_S:.0f} s here), and after {trip} "
        "failures in a row the provider pause starts and the document defers (`waiting`, "
        "`ProviderPaused`) instead of going `dead`. Once a working provider answers on the "
        "same address the pause's probe succeeds and the document finishes on its own, within "
        f"{attempts} attempts and with no operator retry. The API keeps answering.",
        injected="the fake Ollama's port taken over by a tarpit (a loopback listener that "
        "accepts every connection and never answers), the extract worker restarted with "
        f"INTAKE_OLLAMA_TIMEOUT_S={PEER_TIMEOUT_S:g} (default 120); after the pause had started "
        "and the document was waiting, the tarpit replaced by the working fake on the same "
        "port; no operator action",
    )
    new = extract
    tarpit = Tarpit()
    with phase(drill, fault):
        try:
            new = drill.restart_worker(
                extract,
                "extract",
                IN_FLIGHT,
                {"INTAKE_OLLAMA_TIMEOUT_S": f"{PEER_TIMEOUT_S:g}"},
            )
            drill.fake.stop()
            tarpit.port = drill.fake.port
            tarpit.start()
            doc = drill.upload()
            drill.sampler.document_id = doc
            t0 = time.monotonic()

            def paused() -> bool:
                state = drill.provider_pause("ollama")
                return bool(state and state["paused"])

            # Parsing, then `trip` calls of one timeout each with the queue's backoff between.
            limit = 120 + trip * (PEER_TIMEOUT_S + 20)
            started = wait_for(paused, limit, 0.5)
            at_pause = time.monotonic()
            pause = drill.provider_pause("ollama")
            fault.observed["pause_when_started"] = pause
            fault.observed["upload_to_pause_s"] = round(at_pause - t0, 1) if started else None
            fault.observed["first_connection_to_pause_s"] = (
                round(at_pause - tarpit.first_at, 1)
                if started and tarpit.first_at is not None
                else None
            )
            fault.observed["tarpit_connections"] = tarpit.accepted
            fault.check(
                f"the provider pause started after {trip} failures in a row",
                started and pause is not None and pause["consecutive_failures"] == trip,
                pause,
            )
            waiting = wait_for(lambda: drill.at(doc, "parsed", "waiting"), 60, 0.5)
            fault.check("the document waits at `parsed`, not dead", waiting, drill.doc(doc))
            runs = [r for r in drill.stage_runs(doc) if r["stage"] == "extract"]
            fault.observed["extract_runs_while_unreachable"] = runs
            calls = [r for r in runs if r["outcome"] not in ("deferred", "running")]
            fault.check(
                f"{trip} attempts called the provider, all ProviderUnavailableError (transient)",
                len(calls) == trip
                and all(r["error_class"] == "ProviderUnavailableError" for r in calls),
                [(r["outcome"], r["error_class"]) for r in calls],
            )
            fault.check(
                f"each failed attempt waited the {PEER_TIMEOUT_S:g} s timeout (a hang, not a"
                " refusal)",
                bool(calls)
                and all(
                    r["seconds"] is not None and r["seconds"] >= PEER_TIMEOUT_S - 1 for r in calls
                ),
                [r["seconds"] for r in calls],
            )
            fault.check(
                f"the tarpit took at least {trip} connections and answered none",
                tarpit.accepted >= trip,
                tarpit.accepted,
            )
            deferred = [r for r in runs if r["outcome"] == "deferred"]
            fault.check(
                "the deferred runs are ProviderPaused",
                bool(deferred) and all(r["error_class"] == "ProviderPaused" for r in deferred),
                [r["error_class"] for r in deferred],
            )
            fault.observed["api_reads_while_unreachable"] = drill.reads(fault, fault.name)
            drill.sampler.phase = f"{fault.name}/recovery"
            tarpit.stop()
            drill.fake.start()
            t1 = time.monotonic()
            went_dead: list[bool] = []

            def delivered() -> bool:
                d = drill.doc(doc)
                if d["stage_status"] == "dead":
                    went_dead.append(True)
                return bool(d["position"] == "delivered")

            limit = containment.PAUSE_BASE_S + containment.RESUME_JITTER_S + 90
            done = wait_for(delivered, limit, 1)
            fault.observed["restore_to_delivered_s"] = (
                round(time.monotonic() - t1, 1) if done else None
            )
            fault.check(
                f"delivered within {limit:.0f} s of the restore, with no operator retry",
                done,
                drill.doc(doc),
            )
            fault.check("never `dead` while recovering", not went_dead)
            runs = [r for r in drill.stage_runs(doc) if r["stage"] == "extract"]
            used = [r for r in runs if r["outcome"] not in ("deferred", "running")]
            fault.check(
                f"at most {attempts} attempts called the provider", len(used) <= attempts, len(used)
            )
            pause = drill.provider_pause("ollama")
            fault.observed["pause_after_recovery"] = pause
            fault.check(
                "the probe's success cleared the pause",
                pause is not None and pause["cleared"] and pause["consecutive_failures"] == 0,
                pause,
            )
            drill.delivered_once(fault, doc)
            fault.observed["document"] = drill.snapshot(doc)
        finally:
            tarpit.stop()
            if not drill.fake.running:
                drill.fake.start()
            # Back to the default timeout: the held-replies fault holds calls for 90 s.
            new = drill.restart_worker(new, "extract", IN_FLIGHT)
    return fault, new


def attempts_used(runs: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The extract runs that used an attempt: every run but a deferral or one still running."""
    return [r for r in runs if r["outcome"] not in ("deferred", "running")]


def failed_free_probes(runs: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The deferrals of a failed free probe (`ProviderProbeFailed`): a call made, no attempt."""
    from intake_api import containment

    return [
        r
        for r in runs
        if r["outcome"] == "deferred" and r["error_class"] == containment.PROBE_FAILED
    ]


def dead_of_the_outage(runs: Sequence[Mapping[str, Any]], attempts: int) -> bool:
    """Free probes off (ADR 0015 as accepted): `attempts` runs called the provider, each a
    transient `ProviderUnavailableError`, the last one `dead`; its waits were plain pause
    deferrals (`ProviderPaused`), never a free probe."""
    used = attempts_used(runs)
    deferred = [r for r in runs if r["outcome"] == "deferred"]
    return (
        len(used) == attempts
        and all(r["error_class"] == "ProviderUnavailableError" for r in used)
        and used[-1]["outcome"] == "dead"
        and all(r["outcome"] == "retrying" for r in used[:-1])
        and bool(deferred)
        and all(r["error_class"] == "ProviderPaused" for r in deferred)
    )


def outlived_the_attempts(runs: Sequence[Mapping[str, Any]], attempts: int, trip: int) -> bool:
    """Free probes on: as many failed calls as a document has attempts (or more), yet only the
    `trip` failures before the pause used an attempt (`retrying`, none `dead`); every failed
    probe after them was a free one (`ProviderProbeFailed`)."""
    used = attempts_used(runs)
    return (
        len(used) == trip
        and all(
            r["outcome"] == "retrying" and r["error_class"] == "ProviderUnavailableError"
            for r in used
        )
        and len(used) + len(failed_free_probes(runs)) >= attempts
    )


def long_outage_limit_s(probes: int) -> float:
    """How long the long-outage fault waits for a document to make `probes` failed probes:
    parsing and the failures before the pause, then each pause in a row (`containment.backoff_s`)
    with its resume and probe jitter, and a margin. Bounds of the shipped values, not a
    measurement."""
    from intake_api import containment

    waits = sum(
        containment.backoff_s(k) + containment.RESUME_JITTER_S + containment.PROBE_JITTER_S
        for k in range(1, probes + 1)
    )
    return 120 + waits + 60


def long_outage(drill: Drill, extract: Proc) -> tuple[Fault, Proc]:
    from intake_api import containment, queue

    attempts = queue.retry_policy("extract").max_attempts
    trip = containment.PAUSE_AFTER_FAILURES
    probes = attempts - trip  # failed probes after which, by default, a document is dead
    fault = Fault(
        "long-outage",
        "ADR 0015 2.3, follow-up 118: an outage longer than a document's attempts last. With "
        f"{FREE_PROBES_ENV}=0 (ADR 0015 as accepted) each failed probe is an attempt: after "
        f"{trip} failures and {probes} failed probes the probing document is `dead` at extract, "
        "and it stays dead once the provider is back (an operator retry, row 93): this is the "
        "expected behaviour, recorded, not a failure. With "
        f"{FREE_PROBES_ENV}={LONG_OUTAGE_FREE_PROBES} (the proposed ADR 0015 amendment) the same "
        f"outage leaves its document waiting: its {probes} failed probes defer it "
        "(`ProviderProbeFailed`, not attempts), and it is delivered on its own, within "
        f"{attempts} attempts, once the provider is back. The API keeps answering.",
        injected=f"the extract worker restarted with {FREE_PROBES_ENV}=0, the fake Ollama "
        f"stopped until the document was dead; the fake restored, the pause's end set to now "
        "on the scratch database and a new document probing (a fresh pause for the second "
        f"half); the worker restarted with {FREE_PROBES_ENV}={LONG_OUTAGE_FREE_PROBES}, the "
        f"fake stopped until the document had made {probes} failed probes, then restored; no "
        "operator action",
    )
    new = extract
    limit = long_outage_limit_s(probes)
    with phase(drill, fault):
        try:
            # 1. Free probes off: the probing document runs out of attempts.
            new = drill.restart_worker(new, "extract", IN_FLIGHT, {FREE_PROBES_ENV: "0"})
            drill.sampler.phase = f"{fault.name}/off"
            drill.fake.stop()
            off = drill.upload()
            drill.sampler.document_id = off
            t0 = time.monotonic()
            dead = wait_for(lambda: drill.doc(off)["stage_status"] == "dead", limit, 1)
            fault.observed["off_upload_to_dead_s"] = (
                round(time.monotonic() - t0, 1) if dead else None
            )
            runs = [r for r in drill.stage_runs(off) if r["stage"] == "extract"]
            fault.observed["off_extract_runs"] = runs
            fault.check(
                f"free probes off: the document went dead at extract (expected, ADR 0015 as"
                f" accepted; follow-up 118) within {limit:.0f} s",
                dead and drill.doc(off)["failed_stage"] == "extract",
                drill.doc(off),
            )
            fault.check(
                f"free probes off: {attempts} attempts called the provider ({trip} failures,"
                f" then {probes} failed probes), all ProviderUnavailableError, the waits"
                " ProviderPaused only",
                dead_of_the_outage(runs, attempts),
                [(r["outcome"], r["error_class"]) for r in runs],
            )
            fault.observed["api_reads_free_probes_off"] = drill.reads(fault, f"{fault.name}/off")

            # The provider back; a new document's probe clears the pause for the second half.
            drill.sampler.phase = f"{fault.name}/between"
            drill.fake.start()
            ended = end_pause_now(drill._admin, "ollama")
            fault.observed["pause_ended_now"] = ended
            bridge = drill.upload()
            drill.sampler.document_id = bridge
            back = wait_for(lambda: drill.at(bridge, "delivered"), 180, 1)
            pause = drill.provider_pause("ollama")
            fault.check(
                "between: with the provider back, a new document's probe cleared the pause",
                back and pause is not None and pause["cleared"],
                pause,
            )
            fault.check(
                "free probes off: the dead document stays dead once the provider is back (it"
                " needs an operator retry)",
                drill.doc(off)["stage_status"] == "dead",
                drill.doc(off),
            )

            # 2. Free probes on: the same outage, and the document outlives it.
            new = drill.restart_worker(
                new, "extract", IN_FLIGHT, {FREE_PROBES_ENV: str(LONG_OUTAGE_FREE_PROBES)}
            )
            drill.sampler.phase = f"{fault.name}/on"
            drill.fake.stop()
            on = drill.upload()
            drill.sampler.document_id = on
            went_dead: list[bool] = []

            def probed_enough() -> bool:
                if drill.doc(on)["stage_status"] == "dead":
                    went_dead.append(True)
                    return True
                extract_runs = [r for r in drill.stage_runs(on) if r["stage"] == "extract"]
                return len(failed_free_probes(extract_runs)) >= probes

            t1 = time.monotonic()
            survived = wait_for(probed_enough, limit, 1) and not went_dead
            fault.observed["on_upload_to_last_probe_s"] = (
                round(time.monotonic() - t1, 1) if survived else None
            )
            waiting = survived and wait_for(lambda: drill.at(on, "parsed", "waiting"), 30, 0.5)
            runs = [r for r in drill.stage_runs(on) if r["stage"] == "extract"]
            fault.observed["on_extract_runs_while_down"] = runs
            fault.check(
                f"free probes on: after {trip} failures and {probes} failed probes (what sent the"
                " first document dead) the document waits at `parsed`, not dead",
                waiting,
                drill.doc(on),
            )
            fault.check(
                f"free probes on: only the {trip} failures before the pause used attempts; the"
                " failed probes deferred as ProviderProbeFailed",
                outlived_the_attempts(runs, attempts, trip),
                [(r["outcome"], r["error_class"]) for r in runs],
            )
            fault.observed["api_reads_free_probes_on"] = drill.reads(fault, f"{fault.name}/on")

            drill.sampler.phase = f"{fault.name}/recovery"
            pause = drill.provider_pause("ollama")
            fault.observed["pause_at_restore"] = pause
            left = max(float((pause or {}).get("left_s") or 0.0), 0.0)
            drill.fake.start()
            t2 = time.monotonic()

            def delivered() -> bool:
                d = drill.doc(on)
                if d["stage_status"] == "dead":
                    went_dead.append(True)
                return bool(d["position"] == "delivered")

            # What is left of the pause, then up to the resume jitter, then the pipeline.
            recover = left + containment.RESUME_JITTER_S + 90
            done = wait_for(delivered, recover, 1)
            fault.observed["restore_to_delivered_s"] = (
                round(time.monotonic() - t2, 1) if done else None
            )
            fault.check(
                f"free probes on: delivered within {recover:.0f} s of the restore, with no"
                " operator retry",
                done,
                drill.doc(on),
            )
            fault.check("free probes on: never `dead`", not went_dead)
            runs = [r for r in drill.stage_runs(on) if r["stage"] == "extract"]
            used = attempts_used(runs)
            fault.check(
                f"free probes on: at most {attempts} attempts used",
                len(used) <= attempts,
                len(used),
            )
            pause = drill.provider_pause("ollama")
            fault.observed["pause_after_recovery"] = pause
            fault.check(
                "free probes on: the probe's success cleared the pause",
                pause is not None and pause["cleared"] and pause["consecutive_failures"] == 0,
                pause,
            )
            drill.delivered_once(fault, on, prefix="free probes on: ")
            fault.observed["documents"] = [drill.snapshot(d) for d in (off, bridge, on)]
        finally:
            if not drill.fake.running:
                drill.fake.start()
            # Back to the drill's own settings (free probes at the default) for the next faults.
            new = drill.restart_worker(new, "extract", IN_FLIGHT)
    return fault, new


def quota_429(drill: Drill) -> Fault:
    from intake_api import containment

    minute_wait = containment.quota_wait_s(MINUTE_RETRY_AFTER_S)
    day_wait = containment.quota_wait_s(QUOTA_RETRY_AFTER_S)
    day_pause = max(
        containment.quota_wait_s(max(QUOTA_RETRY_AFTER_S, QUOTA_RETRY_DELAY_S)),
        containment.QUOTA_WAIT_DEFAULT_S,
    )
    fault = Fault(
        "quota-429",
        "ADR 0015 2.3 and its amendment (maintainer decision A10), follow-up 84: a 429 defers "
        "the document for the provider's Retry-After (bounded to "
        f"{containment.QUOTA_WAIT_MIN_S:.0f} s to {containment.QUOTA_WAIT_MAX_S:.0f} s), never an "
        "attempt. A per-minute rate limit "
        "counts as one failure and does not pause the provider; a per-day quota (a `PerDay` "
        "quota id) with INTAKE_EXTRACT_PAUSE_ON_QUOTA on pauses it at once, for the longer of "
        f"Retry-After and RetryInfo and at least {containment.QUOTA_WAIT_DEFAULT_S:.0f} s "
        f"({day_pause:.0f} s here); readiness is `degraded` with the provider `paused`; the "
        "document's retry waits on the pause without calling. When the pause has ended, the next "
        "call probes; its success clears the pause and wakes the waiting document.",
        injected=f"the fake Ollama answering one chat 429 with Retry-After {MINUTE_RETRY_AFTER_S}"
        f" and quota id {PER_MINUTE_QUOTA_ID}, then (a second document) one chat 429 with "
        f"Retry-After {QUOTA_RETRY_AFTER_S}, quota id {PER_DAY_QUOTA_ID} and RetryInfo "
        f"{QUOTA_RETRY_DELAY_S}s; after the checks, the pause's end set to now on the scratch "
        f"database (`end_pause_now`: a stand-in for waiting {day_pause:.0f} s) and a third "
        "document uploaded",
    )
    with phase(drill, fault):
        # 1. A per-minute rate limit: one failure, no pause, the document deferred.
        drill.fake.fail_next(
            1,
            429,
            {"Retry-After": str(MINUTE_RETRY_AFTER_S)},
            quota_body(PER_MINUTE_QUOTA_ID),
        )
        doc1 = drill.upload()
        drill.sampler.document_id = doc1
        deferred = wait_for(
            lambda: drill.deferred_runs(doc1, "ProviderUnavailableError") >= 1, 180, 0.5
        )
        fault.check(
            "rate limit: the 429 deferred the document (not an attempt)",
            deferred and drill.fake.errors_sent >= 1,
            drill.stage_runs(doc1),
        )
        wait = drill.deferral_after_error(doc1)
        fault.observed["rate_limit_deferral_s"] = wait
        fault.check(
            f"rate limit: the deferral waits the Retry-After ({minute_wait:.0f} s)",
            wait is not None and minute_wait - 1 <= wait <= minute_wait + 5,
            wait,
        )
        pause = drill.provider_pause("ollama")
        fault.observed["pause_after_rate_limit"] = pause
        fault.check(
            "rate limit: counted as one failure, no pause",
            pause is not None and not pause["paused"] and pause["consecutive_failures"] == 1,
            pause,
        )
        done = wait_for(lambda: drill.at(doc1, "delivered"), minute_wait + 120, 1)
        fault.check("rate limit: delivered after the wait, no operator retry", done)
        pause = drill.provider_pause("ollama")
        fault.check(
            "rate limit: the next success reset the failure count",
            pause is not None and pause["consecutive_failures"] == 0,
            pause,
        )
        drill.delivered_once(fault, doc1, prefix="rate limit: ")

        # 2. A per-day quota: the pause starts at once.
        drill.sampler.phase = f"{fault.name}/quota"
        drill.fake.fail_next(
            1,
            429,
            {"Retry-After": str(QUOTA_RETRY_AFTER_S)},
            quota_body(PER_DAY_QUOTA_ID, QUOTA_RETRY_DELAY_S),
        )
        doc2 = drill.upload()
        drill.sampler.document_id = doc2
        t0 = time.monotonic()

        def paused() -> bool:
            state = drill.provider_pause("ollama")
            return bool(state and state["paused"])

        started = wait_for(paused, 180, 0.5)
        fault.observed["upload_to_pause_s"] = round(time.monotonic() - t0, 1) if started else None
        pause = drill.provider_pause("ollama")
        fault.observed["pause_when_started"] = pause
        fault.check(
            "quota: one 429 started the pause (no failures in a row needed)",
            started and pause is not None and pause["consecutive_failures"] == 1,
            pause,
        )
        fault.check(
            f"quota: the pause was set for {day_pause:.0f} s, with reason"
            " `ProviderUnavailableError 429`",
            pause is not None
            and pause["pause_s"] is not None
            and abs(pause["pause_s"] - day_pause) <= 1
            and pause["reason"] == "ProviderUnavailableError 429",
            pause,
        )
        deferred = wait_for(
            lambda: drill.deferred_runs(doc2, "ProviderUnavailableError") >= 1, 30, 0.5
        )
        wait = drill.deferral_after_error(doc2)
        fault.observed["quota_deferral_s"] = wait
        fault.check(
            f"quota: the document's own deferral waits the Retry-After ({day_wait:.0f} s), not"
            " the pause",
            deferred and wait is not None and day_wait - 1 <= wait <= day_wait + 5,
            wait,
        )
        ready = drill.readiness()
        fault.observed["ready_while_paused"] = ready
        fault.check(
            "quota: readiness is `degraded` (HTTP 200) with the provider `paused`",
            ready["status_code"] == 200
            and ready["status"] == "degraded"
            and [(p["provider"], p["state"]) for p in ready["providers"]] == [("ollama", "paused")],
            ready,
        )
        chats = drill.fake.chats
        waited = wait_for(
            lambda: drill.deferred_runs(doc2, "ProviderPaused") >= 1, day_wait + 60, 1
        )
        job = drill.todo_job(doc2, "extract")
        fault.observed["waiting_job"] = job and {"ahead_s": job["ahead_s"]}
        fault.check(
            "quota: the document's retry deferred on the pause (`ProviderPaused`) without a call",
            waited and drill.fake.chats == chats,
            {"chats_during_wait": drill.fake.chats - chats},
        )
        fault.observed["api_reads_while_paused"] = drill.reads(fault, f"{fault.name}/quota")

        # 3. The pause's end brought forward; a new document probes and wakes the waiting one.
        drill.sampler.phase = f"{fault.name}/recovery"
        ended = end_pause_now(drill._admin, "ollama")
        fault.check("quota: the pause's end was brought forward to now", ended == 1, ended)
        t1 = time.monotonic()
        doc3 = drill.upload()
        drill.sampler.document_id = doc3
        both = wait_for(lambda: drill.at(doc3, "delivered") and drill.at(doc2, "delivered"), 180, 1)
        fault.observed["end_to_both_delivered_s"] = (
            round(time.monotonic() - t1, 1) if both else None
        )
        fault.check(
            "quota: the probe's success woke the waiting document (delivered well before its"
            " schedule)",
            both and job is not None and (job["ahead_s"] or 0) > 180,
            {"schedule_ahead_s_before": job and job["ahead_s"]},
        )
        pause = drill.provider_pause("ollama")
        fault.observed["pause_after_recovery"] = pause
        fault.check(
            "quota: the probe's success cleared the pause",
            pause is not None and pause["cleared"] and pause["consecutive_failures"] == 0,
            pause,
        )
        drill.delivered_once(fault, doc2, prefix="quota doc: ")
        drill.delivered_once(fault, doc3, prefix="probe doc: ")
        fault.observed["documents"] = [drill.snapshot(d) for d in (doc1, doc2, doc3)]
    return fault


def bulkhead_default(drill: Drill, extract: Proc) -> tuple[Fault, Proc]:
    from intake_api import containment

    fault = Fault(
        "bulkhead-default",
        "ADR 0015 2.3 (follow-up 84): with the per-provider bulkhead at its default (one Ollama "
        f"call in flight) and {BULKHEAD_DOCS} extract jobs at once, one call runs; each other "
        f"job waits up to {containment.BUSY_WAIT_S:.0f} s for the slot, then defers "
        "(`ProviderBusy`, not an attempt) and comes back; every document is delivered once.",
        injected=f"the extract worker restarted with --concurrency {BULKHEAD_DOCS} and "
        f"INTAKE_OLLAMA_MAX_CONCURRENCY unset (default 1) once {BULKHEAD_DOCS} documents were "
        f"parsed; the fake Ollama holding each chat {BULKHEAD_HOLD_S:.0f} s until the other jobs "
        "had deferred, then answering at once",
    )
    new = extract
    with phase(drill, fault):
        try:
            extract.kill()  # idle: nothing in flight
            drill.sampler.phase = f"{fault.name}/parse"
            docs = [drill.upload() for _ in range(BULKHEAD_DOCS)]
            drill.sampler.document_id = docs[0]
            parsed = wait_for(lambda: all(drill.at(d, "parsed") for d in docs), 240, 1)
            fault.check(f"{BULKHEAD_DOCS} documents parsed and waiting for extract", parsed)
            drill.fake.hold(BULKHEAD_HOLD_S)
            drill.sampler.phase = fault.name
            new = drill.start_worker(
                "extract", BULKHEAD_DOCS, {"INTAKE_OLLAMA_MAX_CONCURRENCY": None}
            )
            busy = wait_for(
                lambda: (
                    sum(drill.deferred_runs(d, "ProviderBusy") for d in docs) >= BULKHEAD_DOCS - 1
                ),
                BULKHEAD_HOLD_S + 30,
                0.5,
            )
            fault.check(
                f"the other {BULKHEAD_DOCS - 1} jobs deferred as ProviderBusy while one call held"
                " the slot",
                busy,
                {d[:8]: drill.deferred_runs(d, "ProviderBusy") for d in docs},
            )
            fault.observed["max_in_flight_while_held"] = drill.fake.max_in_flight
            drill.fake.release()
            limit = 2 * containment.BUSY_RETRY_S + 120
            done = wait_for(lambda: all(drill.at(d, "delivered") for d in docs), limit, 1)
            fault.check(f"all {BULKHEAD_DOCS} delivered within {limit:.0f} s", done)
            fault.check(
                "never more than one call in flight",
                drill.fake.max_in_flight == 1,
                drill.fake.max_in_flight,
            )
            calls = {
                d[:8]: [
                    r
                    for r in drill.stage_runs(d)
                    if r["stage"] == "extract" and r["outcome"] not in ("deferred", "running")
                ]
                for d in docs
            }
            fault.check(
                "each document called the provider once (the deferrals used no attempt)",
                all(len(c) == 1 for c in calls.values()),
                {k: len(c) for k, c in calls.items()},
            )
            fault.observed["provider_busy_deferrals"] = {
                d[:8]: drill.deferred_runs(d, "ProviderBusy") for d in docs
            }
            fault.observed["api_reads"] = drill.reads(fault, fault.name)
            for i, d in enumerate(docs, start=1):
                drill.delivered_once(fault, d, prefix=f"doc {i}: ")
            fault.observed["documents"] = [drill.snapshot(d) for d in docs]
        finally:
            drill.fake.release()
            new = drill.restart_worker(new, "extract", IN_FLIGHT)
    return fault, new


def queue_age(drill: Drill, validate: Proc, maintenance: Proc) -> tuple[Fault, Proc]:
    from intake_api import containment

    threshold = containment.QUEUE_AGE_ALERT.total_seconds()
    alert = QUEUE_AGE_ALERT_TEXT.format(stage="validate")
    fault = Fault(
        "queue-age",
        f"ADR 0015 2.3 (follow-up 84): a stage whose oldest due job has waited past {threshold:.0f}"
        " s gets a warning from the maintenance worker's queue-age check (every minute); once "
        "the stage's worker is back and the job has run, the next check logs none for it.",
        injected="the validate worker stopped, one document's validate job queued, and that "
        f"job's queue time set back {QUEUE_AGE_BACKDATE_S} s on the scratch database "
        "(`backdate_queued`; the threshold is the shipped one, there is no setting for it), "
        "then the validate worker restarted",
    )
    new = validate
    with phase(drill, fault):
        try:
            fault.check(
                "no validate queue-age alert in the maintenance log before the fault",
                not maintenance.log_lines(alert),
                len(maintenance.log_lines(alert)),
            )
            validate.kill()  # idle
            doc = drill.upload()
            drill.sampler.document_id = doc
            queued = wait_for(lambda: drill.todo_job(doc, "validate") is not None, 240, 1)
            job = drill.todo_job(doc, "validate")
            fault.check("the document's validate job is queued", queued and job is not None)
            if job is None:
                return fault, new
            age = backdate_queued(drill._admin, job["id"], QUEUE_AGE_BACKDATE_S)
            fault.observed["queue_age_after_backdate_s"] = None if age is None else round(age, 1)
            fault.check(
                f"the job's queue age is past the {threshold:.0f} s threshold",
                age is not None and age > threshold,
                age,
            )
            t0 = time.monotonic()
            alerted = wait_for(lambda: bool(maintenance.log_lines(alert)), 90, 1)
            fault.observed["backdate_to_alert_s"] = (
                round(time.monotonic() - t0, 1) if alerted else None
            )
            lines = maintenance.log_lines(alert)
            fault.observed["alert_line"] = alert_summary(lines[0]) if lines else None
            fault.check(
                "the maintenance worker logged the validate queue-age alert within 90 s, as a"
                " warning",
                alerted and bool(lines) and alert_summary(lines[0]).get("level") == "WARNING",
                fault.observed["alert_line"],
            )
            new = drill.start_worker("validate")
            done = wait_for(lambda: drill.at(doc, "delivered"), 120, 1)
            fault.check("delivered once the validate worker was back", done, drill.doc(doc))
            time.sleep(2)  # a check already running when the job left the queue logs first
            since, offset = drill.db_now(), maintenance.log_size()
            task = "intake.maintenance.queue_age"
            ticked = wait_for(lambda: drill.ticks_since(task, since) >= 1, 90, 1)
            after = maintenance.log_lines(alert, offset)
            fault.check(
                "the next queue-age check logged no validate alert",
                ticked and not after,
                {"checks_since": drill.ticks_since(task, since), "alert_lines": len(after)},
            )
            fault.observed["api_reads"] = drill.reads(fault, fault.name)
            drill.delivered_once(fault, doc)
            fault.observed["document"] = drill.snapshot(doc)
        finally:
            if not new.alive():
                new = drill.start_worker("validate")
    return fault, new


def alert_summary(line: str) -> dict[str, Any]:
    """A log line's level and message only (a JSON line from `intake_api.logs`; a text line is
    kept as its message)."""
    try:
        parsed = json.loads(line)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        return {"level": parsed.get("level"), "message": str(parsed.get("message", ""))[:300]}
    # `INTAKE_LOG_FORMAT=text`: "<time> <LEVEL> <logger> <message>".
    level = next((w for w in line.split()[:4] if w in ("INFO", "WARNING", "ERROR")), None)
    return {"level": level, "message": line[:300]}


def webhook_500(drill: Drill) -> Fault:
    from intake_api import queue

    policy = queue.retry_policy("deliver")
    fault = Fault(
        "webhook-500",
        "ADR 0015 2.1 (amendment 2026-12-27) and ADR 0018: a 5xx is transient; deliver retries "
        f"with backoff and full jitter, up to {policy.max_attempts} attempts (at most "
        f"{policy.longest_wait_s():.0f} s of waits). A receiver down for {WEBHOOK_OUTAGE_S:.0f} s "
        "is ridden out: the stage never goes `dead`, and the same event (same webhook-id) is "
        "delivered once the receiver is back, with no operator retry.",
        injected=f"the webhook receiver answering 500 for {WEBHOOK_OUTAGE_S:.0f} s from the "
        "document's first delivery attempt, then 200; no operator action",
    )
    with phase(drill, fault):
        drill.receiver.status = 500
        doc = drill.upload()
        drill.sampler.document_id = doc
        first = wait_for(lambda: bool(drill.receiver.for_document(doc)), 300, 0.5)
        fault.check("the first delivery attempt reached the receiver", first, drill.doc(doc))
        went_dead = False
        if first:
            outage_ends = drill.receiver.for_document(doc)[0].at + WEBHOOK_OUTAGE_S
            went_dead = wait_for(
                lambda: drill.at(doc, "accepted", "dead"),
                max(0.0, outage_ends - time.monotonic()),
                1,
            )
        fault.check("the stage never went dead during the outage", not went_dead, drill.doc(doc))
        fault.observed["deliveries_while_failing"] = drill.deliveries(doc)
        failing = drill.receiver.for_document(doc)
        fault.observed["receiver_requests_while_failing"] = len(failing)
        fault.check(
            "deliver retried during the outage (at least 2 attempts, one event ID)",
            len(failing) >= 2 and len({r.webhook_id for r in failing}) == 1,
            len(failing),
        )
        fault.observed["api_reads_while_failing"] = drill.reads(fault, fault.name)
        drill.sampler.phase = f"{fault.name}/recovery"
        drill.receiver.status = 200
        restored = time.monotonic()
        delivered = not went_dead and wait_for(
            lambda: drill.at(doc, "delivered"), policy.longest_wait_s() + 120, 1
        )
        fault.observed["delivered_after_restore_s"] = (
            round(time.monotonic() - restored, 1) if delivered else None
        )
        fault.check("delivered with no operator retry", delivered, drill.doc(doc))
        rows = drill.deliveries(doc)
        fault.check(
            "the delivery row took more than one attempt",
            len(rows) == 1 and rows[0]["attempts"] >= 2,
            rows,
        )
        drill.delivered_once(fault, doc)
        fault.observed["document"] = drill.snapshot(doc)
    return fault


def held_replies(drill: Drill, extract: Proc) -> tuple[Fault, Proc]:
    fault = Fault(
        "held-replies",
        f"ADR 0015 2.3/2.4: with every model reply held {HELD_REPLY_S:.0f} s and "
        f"{IN_FLIGHT} extract jobs in flight, slow calls hold worker slots, not database "
        "connections or transactions; the API keeps answering reads; the calls finish (under "
        "the 120 s Ollama timeout) and every document is delivered.",
        injected=f"the fake Ollama holding every /api/chat for {HELD_REPLY_S:.0f} s; the extract "
        f"worker restarted with --concurrency {IN_FLIGHT} once {IN_FLIGHT} documents were parsed",
    )
    new = extract
    with phase(drill, fault):
        extract.kill()  # idle: nothing in flight, so no job is lost
        drill.sampler.phase = f"{fault.name}/parse"  # reads before the hold, kept apart
        docs = [drill.upload() for _ in range(IN_FLIGHT)]
        drill.sampler.document_id = docs[0]
        parsed = wait_for(lambda: all(drill.at(d, "parsed") for d in docs), 240, 1)
        fault.check(f"{IN_FLIGHT} documents parsed and waiting for extract", parsed)
        drill.fake.hold(HELD_REPLY_S)
        drill.sampler.phase = fault.name
        new = drill.start_worker("extract", concurrency=IN_FLIGHT)
        all_in = wait_for(lambda: drill.fake.in_flight >= IN_FLIGHT, 60)
        fault.check(f"{IN_FLIGHT} model calls held at once", all_in, drill.fake.max_in_flight)
        sessions: list[dict[str, int]] = []
        held_until = time.monotonic() + HELD_REPLY_S + 30
        while drill.fake.in_flight > 0 and time.monotonic() < held_until:
            sessions.append(drill.extract_sessions())
            time.sleep(2)
        fault.observed["extract_db_sessions_while_held"] = sessions
        fault.check(
            "no extract session idle in a transaction while calls were held",
            bool(sessions) and all(s.get("idle in transaction", 0) == 0 for s in sessions),
            max((s.get("idle in transaction", 0) for s in sessions), default=None),
        )
        fault.observed["api_reads_while_held"] = drill.reads(fault, fault.name)
        drill.sampler.phase = f"{fault.name}/after"
        drill.fake.release()
        wait_for(lambda: all(drill.at(d, "delivered") for d in docs), 180, 1)
        latencies = [e["latency_ms"] for d in docs for e in drill.extractions(d)]
        fault.observed["extraction_latency_ms"] = latencies
        for i, d in enumerate(docs, start=1):
            drill.delivered_once(fault, d, prefix=f"doc {i}: ")
        fault.observed["documents"] = [drill.snapshot(d) for d in docs]
    return fault, new


# -- record ---------------------------------------------------------------------------------


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=REPO, check=True, capture_output=True, text=True
    ).stdout.strip()


def _git_out(*args: str) -> str | None:
    """git's output unstripped, or None when git is missing or fails."""
    try:
        return subprocess.run(
            ["git", "--no-optional-locks", *args],
            cwd=REPO,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None


def tree_fields(porcelain_z: str | None) -> dict[str, Any]:
    """The record's working-tree fields (follow-up 523), from `git status --porcelain=v1 -z
    --untracked-files=all` (None: git failed): `working_tree`, the shared block
    (`intake_evals.tree_state`: tracked changes and untracked paths apart, only run records under
    docs/runs/ and docs/incidents/ named, unknown when git failed), and `tree_dirty`, the old flag
    with its old meaning (any change, untracked files included; dirty when git failed), as the
    other recorders keep it."""
    from intake_evals.tree_state import legacy_dirty, tree_state

    block = tree_state(porcelain_z)
    return {"tree_dirty": legacy_dirty(block), "working_tree": block}


def _tree_words(record: Mapping[str, Any]) -> str:
    block = record.get("working_tree")
    if block is None:  # a record from before follow-up 523
        return " (tree dirty)" if record["tree_dirty"] else " (clean tree)"
    if not block.get("verified"):
        return " (tree state unknown: git failed)"
    if block.get("dirty"):
        return " (tree dirty)"
    others = "; untracked run records only" if block.get("untracked_count") else ""
    return f" (clean tree{others})"


def render_markdown(record: Mapping[str, Any]) -> str:
    lines = [
        f"# Fault drill {record['run_id']}",
        "",
        f"- Date: {record['started_at'][:10]}; commit {record['commit']}" + _tree_words(record),
        f"- Result: {record['passed_count']} of {len(record['faults'])} faults passed",
        f"- Record: `{record['run_id']}.json` (written by `scripts/fault_drill.py`)",
        *(
            [f"- Teardown failed: {record['teardown_error']}"]
            if record.get("teardown_error")
            else []
        ),
        *(
            ["- Store objects kept with the database (`--keep-db`)"]
            if (record.get("store_cleanup") or {}).get("skipped") == "keep-db"
            else []
        ),
        *(
            [f"- Parse-driver image: {revision['note']}"]
            if isinstance(revision := record.get("parse_driver_image_revision"), Mapping)
            and not revision.get("matches_commit")
            else []
        ),
        *(
            [f"- Parser image: {parser['note']}"]
            if isinstance(parser := record.get("parser_image_revision"), Mapping)
            and not parser.get("matches_commit")
            else []
        ),
        "",
        "| Fault | Result | Injected | Failed checks |",
        "|---|---|---|---|",
    ]
    for f in record["faults"]:
        failed = [c["name"] for c in f["checks"] if not c["ok"]]
        if f["error"]:
            failed.append(f"error: {f['error']}")
        result = "pass" if f["passed"] else "**fail**"
        lines.append(f"| {f['fault']} | {result} | {f['injected']} | {'; '.join(failed) or '-'} |")
    lines += [
        "",
        "## API reads per phase",
        "",
        "| Phase | Reads | Not answered | p50 ms | p95 ms | max ms |",
    ]
    lines.append("|---|---|---|---|---|---|")
    for name, s in record["api_reads"].items():
        lines.append(
            f"| {name} | {s['reads']} | {s['not_answered']} | {s['p50_ms']} | {s['p95_ms']} |"
            f" {s['max_ms']} |"
        )
    if record["not_covered"]:
        lines += ["", "## Not covered", ""]
        lines += [f"- {item}" for item in record["not_covered"]]
    return "\n".join(lines) + "\n"


NOT_COVERED: Final = (
    "Stopping a real Ollama over Tailscale: the drill uses fakes only. A closed loopback port "
    "(provider-down) and a loopback tarpit that accepts and never answers (peer-unreachable) "
    "stand in for a stopped peer; packets dropped on the tailnet (no SYN-ACK at all, a connect "
    "timeout) are not injected.",
    "The peer-unreachable fault runs with the Ollama timeout cut to "
    f"{PEER_TIMEOUT_S:g} s; with the 120 s default the pause's failures (3 by default) take "
    "about 3 x 120 s plus the backoff (an estimate from the bounds, not run).",
    "A real 429: the quota-429 fault's 429s come from the fake Ollama with Google-style bodies "
    "(a real Ollama sends no quota 429); Gemini is switched off and no remote model call is "
    "made. The quota pause's floor is not waited out: its end is set to now on the scratch "
    "database, then a new document probes.",
    "The long-outage fault (follow-up 118) waits out the pauses in a row but not a long "
    "one: it restores the provider after the failed probes that send a document dead by "
    "default, not at the backoff cap; with free probes on, using them all up (a failed probe "
    "becoming an attempt again) is covered by `tests/test_free_probes.py`, not by the drill. "
    "Between its halves the pause's end is set to now on the scratch database.",
    "The queue-age alert is drilled by setting one job's queue time back on the scratch "
    "database, not by a stage waiting 15 minutes; Sentry receiving the warning is not drilled "
    "(Sentry is off in the drill).",
    "The bulkhead at its default is drilled in one extract process; the slot leases shared "
    "across processes (follow-up 104) are covered by tests, not by the drill. The other faults "
    "keep the bulkhead raised to the worker's concurrency (held-replies holds 5 calls).",
    "Readiness `degraded` is checked through `/healthz/ready` in the quota-429 fault only; the "
    "`/runs` screen's provider line is not looked at (follow-up 105).",
    "The deliver dead letter (a receiver answering 500 until deliver's attempts are used up, "
    "then an operator retry): with deliver's 10 attempts it can take up to about 43 minutes, so "
    "the webhook-500 fault is a fixed outage that recovers instead; burying and resending dead "
    "delivery rows is covered by the deliver tests (`tests/test_deliver.py`).",
    "Killing the parse driver mid-parse: only the extract worker is killed. The parse stage's "
    "crash recovery is covered by `tests/test_crash_recovery.py` with a test worker.",
)


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--database", default=DEFAULT_SCRATCH, help="scratch database name")
    parser.add_argument("--out-dir", type=Path, default=REPO / "docs" / "incidents")
    parser.add_argument("--log-dir", type=Path, default=None, help="worker logs (not committed)")
    parser.add_argument("--keep-db", action="store_true", help="leave the scratch database")
    args = parser.parse_args()
    if args.database in PROTECTED_DATABASES or not args.database.startswith("intake_drill"):
        parser.error("the scratch database must be named intake_drill...; never the dev database")

    started = datetime.now(UTC)
    run_id = f"fault-drill-{started:%Y%m%d-%H%M%S}"
    log_dir = args.log_dir or Path(tempfile.mkdtemp(prefix=f"{run_id}-"))
    log_dir.mkdir(parents=True, exist_ok=True)
    drill = Drill(args.database, log_dir, run_id)
    faults: list[Fault] = []
    setup_error: str | None = None
    try:
        drill.setup_database()
        drill.fake.start()
        drill.receiver.start()
        drill.start_api()
        drill.register_webhook()
        drill.start_parse_driver()
        extract = drill.start_worker("extract", concurrency=IN_FLIGHT)
        workers = {stage: drill.start_worker(stage) for stage in ("validate", "deliver")}
        maintenance = drill.start_worker("maintenance")
        drill.sampler.start()
        faults.append(baseline(drill))
        faults.append(subtotal_receipt(drill))
        killed, extract = worker_killed(drill, extract)
        faults.append(killed)
        faults.append(provider_down(drill))
        unreachable, extract = peer_unreachable(drill, extract)
        faults.append(unreachable)
        outage, extract = long_outage(drill, extract)
        faults.append(outage)
        faults.append(quota_429(drill))
        bulkhead, extract = bulkhead_default(drill, extract)
        faults.append(bulkhead)
        aged, workers["validate"] = queue_age(drill, workers["validate"], maintenance)
        faults.append(aged)
        faults.append(webhook_500(drill))
        held, extract = held_replies(drill, extract)
        faults.append(held)
    except Exception as exc:
        setup_error = f"{type(exc).__name__}: {exc}"
        drill.note("drill stopped", error=setup_error)
    finally:
        teardown_error: str | None = None
        try:
            drill.teardown(args.keep_db)
        except Exception as exc:  # every step was attempted; the record is still written
            teardown_error = f"{type(exc).__name__}: {exc}"

    from intake_api import containment, queue

    phases = sorted({s.phase for s in drill.sampler.samples})
    from intake_evals.tree_state import git_status_z

    tree = tree_fields(git_status_z(REPO))
    commit = _git_out("rev-parse", "--short", "HEAD")
    record: dict[str, Any] = {
        "run_id": run_id,
        "kind": "fault drill (ADR 0015 2.4); not an eval, no model calls",
        "started_at": started.isoformat(),
        "finished_at": datetime.now(UTC).isoformat(),
        "commit": None if commit is None else commit.strip(),
        **tree,  # `tree_dirty` (old meaning) and `working_tree` (follow-up 523)
        "python": sys.version.split()[0],
        "procrastinate": metadata.version("procrastinate"),
        "parse_driver_image": drill.container_image,
        # Its revision label beside the commit (follow-up 331): a mismatch is marked, not failed.
        "parse_driver_image_revision": (
            None
            if drill.container_image is None
            else revision_record(drill.container_revision, commit)
        ),
        # The Compose `parser` service's (follow-up 366), the same way.
        "parser_image": drill.parser_image,
        "parser_image_revision": (
            None
            if drill.parser_image is None
            else revision_record(drill.parser_revision, commit, image="parser")
        ),
        "scratch_database": args.database,
        "database_dropped": drill.database_dropped,
        "tenant_id": str(drill.tenant_id),
        "config": {
            # Each stage's own (`queue.retry_policy`, follow-up 265).
            "retry_policy": {
                stage: {
                    "max_attempts": policy.max_attempts,
                    "base_s": policy.base_s,
                    "cap_s": policy.cap_s,
                    "jitter": "full",
                }
                for stage in queue.STAGES
                for policy in (queue.retry_policy(stage),)
            },
            "webhook_outage_s": WEBHOOK_OUTAGE_S,
            "stalled_after_s": queue.STALLED_AFTER_S,
            "maintenance_schedule": "sweep and stalled check every minute (worker.py)",
            "fake_model": FAKE_MODEL,
            "held_reply_s": HELD_REPLY_S,
            "in_flight": IN_FLIGHT,
            "read_ok_ms": READ_OK_MS,
            "read_sample_interval_s": drill.sampler.interval_s,
            "documents_uploaded": drill.uploaded,
            "peer_timeout_s": PEER_TIMEOUT_S,
            "pause_after_failures": containment.PAUSE_AFTER_FAILURES,
            "pause_base_s": containment.PAUSE_BASE_S,
            "long_outage_free_probes": LONG_OUTAGE_FREE_PROBES,
            "pause_on_quota": True,
            "quota_wait_default_s": containment.QUOTA_WAIT_DEFAULT_S,
            "quota_replies": {
                "per_minute": {
                    "retry_after_s": MINUTE_RETRY_AFTER_S,
                    "quota_id": PER_MINUTE_QUOTA_ID,
                },
                "per_day": {
                    "retry_after_s": QUOTA_RETRY_AFTER_S,
                    "retry_delay_s": QUOTA_RETRY_DELAY_S,
                    "quota_id": PER_DAY_QUOTA_ID,
                },
            },
            "bulkhead_default": {
                "docs": BULKHEAD_DOCS,
                "hold_s": BULKHEAD_HOLD_S,
                "busy_wait_s": containment.BUSY_WAIT_S,
                "busy_retry_s": containment.BUSY_RETRY_S,
            },
            "queue_age_alert_s": containment.QUEUE_AGE_ALERT.total_seconds(),
            "queue_age_backdate_s": QUEUE_AGE_BACKDATE_S,
        },
        "setup_error": setup_error,
        "teardown_error": teardown_error,
        "store_cleanup": drill.store_cleanup,
        "passed_count": sum(1 for f in faults if f.passed),
        "faults": [f.as_json() for f in faults],
        "api_reads": {p: latency_summary(drill.sampler.of(p)) for p in phases},
        "not_covered": list(NOT_COVERED),
        "events": drill.events,
        "log_dir": "(local, not recorded)",
    }
    record = scrub(record, path_redactor(log_dir))  # no local paths in a committed record (M3)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    json_path = args.out_dir / f"{run_id}.json"
    json_path.write_text(
        json.dumps(record, indent=2, default=str) + "\n", encoding="utf-8", newline="\n"
    )
    md = render_markdown(record)
    (args.out_dir / f"{run_id}.md").write_text(md, encoding="utf-8", newline="\n")
    print(md)
    print(f"record: {json_path}\nlogs: {log_dir}")
    if args.keep_db:
        print(
            f"kept: database {args.database} and the store objects of tenant {drill.tenant_id}"
            " (remove both by hand; runbook fault-drill.md)"
        )
    ok = setup_error is None and teardown_error is None and all(f.passed for f in faults)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
