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
  3. `webhook-500`: the receiver answers 500 for a fixed outage (`WEBHOOK_OUTAGE_S`, 5 minutes
     from the first delivery attempt), then 200; deliver must retry with its own schedule
     (`queue.retry_policy("deliver")`), never go dead, and deliver the same event once the
     receiver is back, with no operator retry (follow-ups 93, 265).
  4. `held-replies`: every model reply is held for 90 s with five extract jobs in flight (the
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

# The drill receipt: what the fake model returns and what the PDF prints, so the rules ground
# every value and the sums check (D36). Synthetic.
RECEIPT_LINES: Final = ("LATTE 4.50", "MUFFIN 3.25", "SUBTOTAL 7.75", "TAX 0.62", "TOTAL 8.37")
DRILL_RECEIPT: Final[Mapping[str, Any]] = {
    "line_items": [
        {"name": "LATTE", "quantity": None, "unit_price": None, "price": "4.50"},
        {"name": "MUFFIN", "quantity": None, "unit_price": None, "price": "3.25"},
    ],
    "subtotal": "7.75",
    "tax": "0.62",
    "service_charge": None,
    "discount": None,
    "total": "8.37",
    "cash": None,
    "change": None,
}


# -- synthetic documents --------------------------------------------------------------------


def _pdf_text(line: str) -> str:
    return line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def receipt_pdf(n: int) -> bytes:
    """A one-page PDF with a text layer: the drill receipt under a numbered header (so every
    document has its own hash). Built by hand, so the drill needs no PDF library."""
    lines = [f"DRILL CAFE #{n:03d}", *RECEIPT_LINES]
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
    are refused as with a stopped Ollama; `start()` comes back on the same port."""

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
        self._server: ThreadingHTTPServer | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def running(self) -> bool:
        return self._server is not None

    def reply_body(self) -> bytes:
        content = json.dumps(DRILL_RECEIPT)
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

    def _chat(self) -> bytes:
        with self._lock:
            self.chats += 1
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.arrivals.append(time.monotonic())
        try:
            if self.hold_s > 0:
                self._release.wait(self.hold_s)
            return self.reply_body()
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
                body = fake._chat()
                if not self._send(200, body):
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

    def _send(self, status: int, body: bytes) -> bool:
        """False if the client had gone (a killed worker's held call)."""
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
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
            }
        if stage == "deliver":
            return self._loopback_webhooks()
        if stage == "maintenance":
            # Never a delete pass from a scratch database over the shared store (H1); the
            # sweep also refuses any database but INTAKE_ORPHAN_SWEEP_DATABASE.
            return {"INTAKE_ORPHAN_SWEEP": "off"}
        return {}

    def start_worker(self, stage: str, concurrency: int = 1) -> Proc:
        role = {
            "extract": "extract",
            "validate": "validate",
            "deliver": "deliver",
            "maintenance": "maintenance",
        }[stage]
        extra = self.stage_env(stage, concurrency)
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
        self.note("worker started", stage=stage, pid=proc.popen.pid, concurrency=concurrency)
        return proc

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

    def upload(self) -> str:
        self.uploaded += 1
        n = self.uploaded
        r = self._http.post(
            "/documents",
            files={"file": (f"drill-{n:03d}.pdf", receipt_pdf(n), "application/pdf")},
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

    def provider_pause(self, provider: str) -> dict[str, Any] | None:
        rows = self.sql(
            "SELECT consecutive_failures, pauses, paused_until IS NOT NULL, reason, probe_token"
            " IS NOT NULL FROM provider_pauses WHERE provider = %s",
            (provider,),
        )
        if not rows:
            return None
        failures, pauses, paused, reason, probing = rows[0]
        return {
            "consecutive_failures": failures,
            "pauses": pauses,
            "paused": paused,
            "reason": reason,
            "probing": probing,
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
            "the deferred runs are ProviderPaused",
            bool(deferred) and all(r["error_class"] == "ProviderPaused" for r in deferred),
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
            pause is not None and not pause["paused"] and pause["consecutive_failures"] == 0,
            pause,
        )
        drill.delivered_once(fault, doc)
        fault.observed["document"] = drill.snapshot(doc)
    return fault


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


def render_markdown(record: Mapping[str, Any]) -> str:
    lines = [
        f"# Fault drill {record['run_id']}",
        "",
        f"- Date: {record['started_at'][:10]}; commit {record['commit']}"
        + (" (tree dirty)" if record["tree_dirty"] else " (clean tree)"),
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
    "Stopping a real Ollama: none runs on this machine (Tailscale to the GPU machine is not set "
    "up); a fake Ollama with its listener closed stands in. A stopped peer over Tailscale may "
    "time out instead of refusing the connection, and that path is not injected.",
    "A provider that accepts the call and never answers within the 120 s Ollama timeout: not "
    "injected (held replies end at 90 s; five timed-out attempts would take over 10 minutes).",
    "Gemini (rate limits, 429 deferral): the drill switches Gemini off and makes no remote "
    "model call.",
    "The provider pause is drilled with Ollama refusing connections only: not with a 429 or "
    "`INTAKE_EXTRACT_PAUSE_ON_QUOTA`, and not through a pause long enough to use up a "
    "document's attempts. The queue-age alert (15 min) is not drilled; Sentry issues on dead "
    "stages are not built (S7).",
    "The per-provider bulkhead at its default (1 Ollama call per process): the drill raises it "
    "to the extract worker's concurrency so the held-replies fault can hold 5 calls at once.",
    "Readiness reporting Ollama as `degraded` (ADR 0015 2.3): the API holds no provider "
    "settings and does not check Ollama, so there is nothing to observe.",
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
        for stage in ("validate", "deliver", "maintenance"):
            drill.start_worker(stage)
        drill.sampler.start()
        faults.append(baseline(drill))
        killed, extract = worker_killed(drill, extract)
        faults.append(killed)
        faults.append(provider_down(drill))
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

    from intake_api import queue

    phases = sorted({s.phase for s in drill.sampler.samples})
    record: dict[str, Any] = {
        "run_id": run_id,
        "kind": "fault drill (ADR 0015 2.4); not an eval, no model calls",
        "started_at": started.isoformat(),
        "finished_at": datetime.now(UTC).isoformat(),
        "commit": _git("rev-parse", "--short", "HEAD"),
        "tree_dirty": bool(_git("status", "--porcelain")),
        "python": sys.version.split()[0],
        "procrastinate": metadata.version("procrastinate"),
        "parse_driver_image": drill.container_image,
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
