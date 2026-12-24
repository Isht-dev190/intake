"""The parser's supervisor (ADR 0010): an HTTP front that never opens a document itself.

For each `POST /parse` it starts a fresh child process (one at a time), pipes the document's
bytes to it, and returns the child's JSON. When the child exits, the supervisor kills every
other process in the container, confirms through /proc that none remain, and empties every
place a child could write: /tmp, /dev/shm (if mounted) and System V IPC objects. If anything
survives, it exits so the container is recycled: the next document never sees the previous
one's leftovers.

Standard library only: the trusted part stays small enough to read.
"""

import ctypes
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Final

log = logging.getLogger("intake_parser.supervisor")

MAX_BYTES: Final = int(os.environ.get("INTAKE_PARSER_MAX_BYTES", str(20 * 1024 * 1024)))
CHILD_TIMEOUT_S: Final = float(os.environ.get("INTAKE_PARSER_TIMEOUT_S", "120"))
# Recycle the container after this many documents anyway (ADR 0010: N set in 1.4; a first value).
RECYCLE_AFTER: Final = int(os.environ.get("INTAKE_PARSER_RECYCLE_AFTER", "200"))
ACCEPTED_TYPES: Final = frozenset(
    {"application/pdf", "image/png", "image/jpeg", "image/tiff", "image/webp"}
)
# The child's whole environment: a committed allowlist of non-secret names (ADR 0010).
CHILD_ENV_NAMES: Final = (
    "PATH",
    "HF_HUB_OFFLINE",
    "TRANSFORMERS_OFFLINE",
    "INTAKE_PARSER_MODELS",
    "OMP_NUM_THREADS",
    "PYTHONDONTWRITEBYTECODE",
    "PYTHONUNBUFFERED",
)
TMP: Final = Path("/tmp")  # noqa: S108 (the container's private tmpfs)
SHM: Final = Path("/dev/shm")
EXIT_UNSUPPORTED: Final = 3  # the child's "this is not a document I can parse"


class Recycle(Exception):
    """Leftover state the supervisor could not clear: the container must restart."""


def child_env() -> dict[str, str]:
    env = {name: os.environ[name] for name in CHILD_ENV_NAMES if name in os.environ}
    env["HOME"] = str(TMP)
    return env


def other_pids(keep: Iterable[int]) -> list[int]:
    keep = set(keep)
    return sorted(int(p.name) for p in Path("/proc").iterdir() if p.name.isdigit() and int(p.name) not in keep)


def _is_zombie(pid: int) -> bool:
    try:
        status = Path(f"/proc/{pid}/status").read_text()
    except OSError:
        return True  # already gone
    return "\nState:\tZ" in status


def kill_everything_else(deadline_s: float = 5.0) -> None:
    """SIGKILL every process but PID 1 (the init that reaps orphans) and this one. A zombie is
    dead and holds nothing; it is reaped by its parent or by init."""
    keep = {1, os.getpid()}
    end = time.monotonic() + deadline_s
    while True:
        alive = [pid for pid in other_pids(keep) if not _is_zombie(pid)]
        if not alive:
            break
        for pid in alive:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError as exc:
                raise Recycle(f"cannot kill process {pid}") from exc
        if time.monotonic() > end:
            raise Recycle(f"processes survived: {alive}")
        time.sleep(0.05)
    # Reap our own exited children so they don't linger as zombies.
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break
        if pid == 0:
            break


def empty_dir(path: Path) -> None:
    if not path.is_dir():
        return
    for entry in path.iterdir():
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    left = list(path.iterdir())
    if left:
        raise Recycle(f"could not empty {path}: {left[:5]}")


_IPC_RMID: Final = 0


def clear_sysv_ipc() -> None:
    """Shared memory, semaphores and message queues outlive their creator and are not files
    (review follow-up 8). Remove every one this user can see."""
    libc = ctypes.CDLL(None, use_errno=True)
    for kind, remove in (
        ("shm", lambda ident: libc.shmctl(ident, _IPC_RMID, None)),
        ("sem", lambda ident: libc.semctl(ident, 0, _IPC_RMID)),
        ("msg", lambda ident: libc.msgctl(ident, _IPC_RMID, None)),
    ):
        table = Path(f"/proc/sysvipc/{kind}")
        if not table.exists():
            continue
        for ident in _ipc_ids(table):
            if remove(ident) != 0:
                raise Recycle(f"cannot remove sysv {kind} {ident}: errno {ctypes.get_errno()}")
        if _ipc_ids(table):
            raise Recycle(f"sysv {kind} objects remain")


def _ipc_ids(table: Path) -> list[int]:
    lines = table.read_text().splitlines()[1:]
    return [int(line.split()[1]) for line in lines if line.strip()]


def clean_slate() -> None:
    kill_everything_else()
    empty_dir(TMP)
    empty_dir(SHM)
    clear_sysv_ipc()


class Supervisor:
    def __init__(self, child_cmd: list[str] | None = None, timeout_s: float = CHILD_TIMEOUT_S) -> None:
        self.child_cmd = child_cmd or [sys.executable, "-m", "intake_parser.child"]
        self.timeout_s = timeout_s
        self.lock = threading.Lock()
        self.served = 0
        self.last_child_pid: int | None = None

    def parse(self, content_type: str, body: bytes) -> tuple[int, bytes]:
        """Run one child for one document. Returns an HTTP status and a JSON body."""
        started = time.monotonic()
        child = subprocess.Popen(  # noqa: S603 (fixed command; the document goes to stdin)
            [*self.child_cmd, content_type],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env(),
            cwd=TMP,
            start_new_session=True,  # its own process group and session
            close_fds=True,
        )
        self.last_child_pid = child.pid
        try:
            out, err, timed_out = self._collect(child, body, started + self.timeout_s)
        finally:
            self.served += 1
            clean_slate()
        if timed_out:
            return _error(HTTPStatus.GATEWAY_TIMEOUT, "parse timed out")
        code = child.returncode
        elapsed_ms = round((time.monotonic() - started) * 1000)
        if code == 0:
            log.info("parsed in %d ms (%d bytes out)", elapsed_ms, len(out))
            return HTTPStatus.OK, out
        tail = err.decode("utf-8", "replace")[-500:]
        if code == EXIT_UNSUPPORTED:
            return _error(HTTPStatus.UNPROCESSABLE_ENTITY, tail.strip() or "unsupported document")
        log.warning("child exited %s: %s", code, tail)
        return _error(HTTPStatus.INTERNAL_SERVER_ERROR, f"parser child exited {code}")


    @staticmethod
    def _collect(
        child: "subprocess.Popen[bytes]", body: bytes, deadline: float
    ) -> tuple[bytes, bytes, bool]:
        """The child's output once it exits, or at the deadline. A process it left behind can
        hold the output pipes open, so waiting for end-of-file alone could block forever: once
        the child has exited (or the time is up), every other process is killed, which closes
        the pipes, and what was read so far is returned."""
        first = True
        while True:
            try:
                out, err = child.communicate(body if first else None, timeout=0.25)
                return out, err, False
            except subprocess.TimeoutExpired:
                first = False
                exited = child.poll() is not None
                if not exited and time.monotonic() < deadline:
                    continue
                kill_everything_else()  # the child too, if it is still running
                out, err = child.communicate()
                return out, err, not exited


def _error(code: HTTPStatus, message: str) -> tuple[int, bytes]:
    return code, json.dumps({"error": message}).encode()


def make_handler(supervisor: Supervisor) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "intake-parser"
        sys_version = ""

        def do_GET(self) -> None:
            if self.path == "/healthz":
                self._reply(HTTPStatus.OK, b'{"status":"ok"}')
            elif self.path == "/ready":
                busy = supervisor.lock.locked()
                self._reply(HTTPStatus.SERVICE_UNAVAILABLE if busy else HTTPStatus.OK,
                            json.dumps({"ready": not busy}).encode())
            else:
                self._reply(*_error(HTTPStatus.NOT_FOUND, "not found"))

        def do_POST(self) -> None:
            if self.path != "/parse":
                self._reply(*_error(HTTPStatus.NOT_FOUND, "not found"))
                return
            content_type = (self.headers.get("content-type") or "").split(";")[0].strip()
            if content_type not in ACCEPTED_TYPES:
                self._reply(*_error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "unsupported type"))
                return
            try:
                length = int(self.headers.get("content-length") or "-1")
            except ValueError:
                length = -1
            if not 0 < length <= MAX_BYTES:
                self._reply(*_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "bad length"))
                return
            body = self.rfile.read(length)
            if not supervisor.lock.acquire(blocking=False):
                self._reply(*_error(HTTPStatus.SERVICE_UNAVAILABLE, "busy"))
                return
            try:
                status, payload = supervisor.parse(content_type, body)
            except Recycle as exc:
                log.error("recycling the container: %s", exc)
                self._reply(*_error(HTTPStatus.SERVICE_UNAVAILABLE, "parser recycling"))
                os._exit(75)
            finally:
                if supervisor.lock.locked():
                    supervisor.lock.release()
            self._reply(status, payload)
            if supervisor.served >= RECYCLE_AFTER:
                log.info("served %d documents; recycling", supervisor.served)
                os._exit(0)

        def _reply(self, status: int, payload: bytes) -> None:
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            log.debug(format, *args)

    return Handler


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    clean_slate()
    supervisor = Supervisor()
    port = int(os.environ.get("INTAKE_PARSER_PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(supervisor))  # noqa: S104
    log.info("parser supervisor listening on %d", port)
    server.serve_forever()


if __name__ == "__main__":
    main()
