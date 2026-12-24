"""The parser's supervisor (ADR 0010): an HTTP front that never opens a document itself.

For each `POST /parse` it starts a fresh child process (one at a time), hands it the document
as a file, and returns the child's JSON. When the child exits (or its time is up), the
supervisor kills every other process in the container, confirms through /proc that none
has a live thread left, and empties every place a child can write: /tmp, /dev/mqueue (POSIX
message queues), /dev/shm (if mounted) and System V IPC objects. Cleanup fails closed: if
anything survives, or cleanup itself fails in any way, the supervisor exits and the container
is recycled, so the next document never sees the previous one's leftovers.

The child gets no pipes: its input, output and error streams are files the supervisor opened,
so a process it leaves behind can't hold the supervisor up, and its output is read with a cap.

Standard library only: the trusted part stays small enough to read.
"""

import contextlib
import ctypes
import ipaddress
import json
import logging
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Final

log = logging.getLogger("intake_parser.supervisor")

MAX_BYTES: Final = int(os.environ.get("INTAKE_PARSER_MAX_BYTES", str(20 * 1024 * 1024)))
# The child's output is untrusted too: read at most this much (the driver's own bound).
MAX_OUTPUT_BYTES: Final = 64 * 1024 * 1024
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
MQUEUE: Final = Path("/dev/mqueue")
SHM: Final = Path("/dev/shm")  # noqa: S108 (the container's own, if mounted)
# Every place a child (same user) can write in this container; a test checks the mount table.
WRITABLE: Final = (TMP, MQUEUE, SHM)
WORK: Final = TMP / ".supervisor"
EXIT_UNSUPPORTED: Final = 3  # the child's "this is not a document I can parse"
EXIT_RECYCLE: Final = 75
SANDBOX_MARKER: Final = "INTAKE_PARSER_SANDBOX"
# PID 1 (tini) runs as the children's user and is never killed: only Yama's ptrace restriction
# (1 = descendants only, or stricter) stops a child from attaching to it (review 1.4, M-A).
YAMA_PTRACE_SCOPE: Final = Path("/proc/sys/kernel/yama/ptrace_scope")


class Recycle(Exception):
    """Leftover state the supervisor could not clear: the container must restart."""


def require_sandbox() -> None:
    """Cleanup kills every other process and empties /tmp: only ever inside the parser's own
    container (the image sets the marker), never on a developer's machine (review 1.4, M8)."""
    if os.environ.get(SANDBOX_MARKER) != "1" or not Path("/.dockerenv").exists():
        raise RuntimeError("the parser supervisor runs only inside its container")
    try:
        scope = int(YAMA_PTRACE_SCOPE.read_text().strip())
    except (OSError, ValueError) as exc:
        raise RuntimeError("cannot confirm Yama ptrace restriction; refusing to start") from exc
    if scope < 1:
        raise RuntimeError(f"kernel.yama.ptrace_scope is {scope}; the parser needs 1 or more")


def child_env() -> dict[str, str]:
    env = {name: os.environ[name] for name in CHILD_ENV_NAMES if name in os.environ}
    env["HOME"] = str(TMP)
    return env


def other_pids(keep: Iterable[int]) -> list[int]:
    keep = set(keep)
    return sorted(
        int(p.name) for p in Path("/proc").iterdir() if p.name.isdigit() and int(p.name) not in keep
    )


def has_live_thread(pid: int) -> bool:
    """True unless every thread of `pid` is dead (Z or X) or the process is gone. A process whose
    main thread exited shows as a zombie while its other threads run on (review 1.4, H-A), so
    the state of each thread is read, not the leader's. Unreadable means alive: fail closed."""
    tasks = Path(f"/proc/{pid}/task")
    try:
        names = [t.name for t in tasks.iterdir()]
    except FileNotFoundError:
        return False
    except OSError:
        return True
    for name in names:
        try:
            stat = (tasks / name / "stat").read_text()
        except FileNotFoundError:
            continue  # that thread just went
        except OSError:
            return True
        # The state follows the command name, which is in parentheses and may contain spaces.
        if stat[stat.rindex(")") + 2 :][:1] not in ("Z", "X"):
            return True
    return False


def live_pids(keep: Iterable[int]) -> list[int]:
    return [pid for pid in other_pids(keep) if has_live_thread(pid)]


def kill_everything_else(deadline_s: float = 5.0) -> None:
    """SIGKILL every process but PID 1 (the init that reaps orphans) and this one, zombies
    included: SIGKILL to a zombie leader kills its remaining threads, and to a plain zombie it
    does nothing. Done when no other process has a live thread."""
    keep = {1, os.getpid()}
    end = time.monotonic() + deadline_s
    while True:
        alive = live_pids(keep)
        if not alive:
            break
        for pid in other_pids(keep):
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
    """Delete everything under `path`, iteratively (no recursion limit on deep trees), first
    giving back to the owner any permission a child took away (a read-only directory can't be
    emptied otherwise). Symlinks are removed, never followed."""
    if not path.is_dir():
        return
    top = os.fspath(path)
    for root, dirs, _files in os.walk(top, topdown=True, followlinks=False):
        for name in dirs:
            full = os.path.join(root, name)
            if not os.path.islink(full):
                os.chmod(full, stat.S_IRWXU)
    for root, dirs, files in os.walk(top, topdown=False, followlinks=False):
        for name in files:
            os.unlink(os.path.join(root, name))
        for name in dirs:
            full = os.path.join(root, name)
            if os.path.islink(full):
                os.unlink(full)
            else:
                os.rmdir(full)
    left = os.listdir(top)
    if left:
        raise Recycle(f"could not empty {path}: {left[:5]}")


_IPC_RMID: Final = 0


def clear_sysv_ipc() -> None:
    """Shared memory, semaphores and message queues outlive their creator and are not files
    (review follow-up 8). Remove every one this user can see."""
    libc = ctypes.CDLL(None, use_errno=True)
    removers: tuple[tuple[str, Callable[[int], int]], ...] = (
        ("shm", lambda ident: int(libc.shmctl(ident, _IPC_RMID, None))),
        ("sem", lambda ident: int(libc.semctl(ident, 0, _IPC_RMID))),
        ("msg", lambda ident: int(libc.msgctl(ident, _IPC_RMID, None))),
    )
    for kind, remove in removers:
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
    """Fails closed: any error here, of any kind, becomes Recycle (review 1.4, H1)."""
    require_sandbox()
    try:
        kill_everything_else()
        for path in WRITABLE:
            empty_dir(path)
        clear_sysv_ipc()
    except Recycle:
        raise
    except Exception as exc:
        raise Recycle(f"cleanup failed: {type(exc).__name__}: {exc}") from exc


def not_dumpable() -> None:
    """Same-user processes can't read this one's memory, environment or file descriptors
    through /proc, whatever the kernel's ptrace policy (review 1.4, M3; defence in depth)."""
    pr_set_dumpable = 4
    if ctypes.CDLL(None, use_errno=True).prctl(pr_set_dumpable, 0, 0, 0, 0) != 0:
        raise RuntimeError("prctl(PR_SET_DUMPABLE) failed")


@contextlib.contextmanager
def _workfile(name: str, data: bytes | None = None) -> Iterator[int]:
    fd = os.open(WORK / name, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        if data is not None:
            os.write(fd, data)
            os.lseek(fd, 0, os.SEEK_SET)
        yield fd
    finally:
        os.close(fd)


def _read_capped(fd: int, cap: int) -> bytes | None:
    """The file's content from the start, or None if it is longer than `cap`."""
    size = os.fstat(fd).st_size
    if size > cap:
        return None
    os.lseek(fd, 0, os.SEEK_SET)
    chunks, left = [], size
    while left > 0:
        chunk = os.read(fd, min(left, 1024 * 1024))
        if not chunk:
            break
        chunks.append(chunk)
        left -= len(chunk)
    return b"".join(chunks)


def _read_tail(fd: int, n: int) -> bytes:
    size = os.fstat(fd).st_size
    os.lseek(fd, max(0, size - n), os.SEEK_SET)
    return os.read(fd, n)


class Supervisor:
    def __init__(
        self, child_cmd: list[str] | None = None, timeout_s: float = CHILD_TIMEOUT_S
    ) -> None:
        self.child_cmd = child_cmd or [sys.executable, "-m", "intake_parser.child"]
        self.timeout_s = timeout_s
        self.lock = threading.Lock()
        self.served = 0
        self.last_child_pid: int | None = None

    def parse(self, content_type: str, body: bytes) -> tuple[int, bytes]:
        """Run one child for one document. Returns an HTTP status and a JSON body."""
        started = time.monotonic()
        WORK.mkdir(mode=0o700, exist_ok=True)
        try:
            with (
                _workfile("input", body) as stdin,
                _workfile("output") as stdout,
                _workfile("errors") as stderr,
            ):
                child = subprocess.Popen(  # noqa: S603 (fixed command; the document is a file)
                    [*self.child_cmd, content_type],
                    stdin=stdin,
                    stdout=stdout,
                    stderr=stderr,
                    env=child_env(),
                    cwd=TMP,
                    start_new_session=True,  # its own process group and session
                    close_fds=True,
                )
                self.last_child_pid = child.pid
                try:
                    code: int | None = child.wait(timeout=self.timeout_s)
                except subprocess.TimeoutExpired:
                    code = None
                # Whatever happened, nothing of the child's survives the document.
                kill_everything_else()
                out = _read_capped(stdout, MAX_OUTPUT_BYTES)
                tail = _read_tail(stderr, 500)
        finally:
            self.served += 1
            clean_slate()
        elapsed_ms = round((time.monotonic() - started) * 1000)
        if code is None:
            return _error(HTTPStatus.GATEWAY_TIMEOUT, "parse timed out")
        if out is None:
            return _error(HTTPStatus.BAD_GATEWAY, "parser output too large")
        if code == 0:
            log.info("parsed in %d ms (%d bytes out)", elapsed_ms, len(out))
            return HTTPStatus.OK, out
        # The child's stderr is untrusted: never logged raw (it could forge log lines or carry
        # document text). Only the refusal reason is returned, quoted inside JSON.
        if code == EXIT_UNSUPPORTED:
            reason = tail.decode("utf-8", "replace").strip()[-200:] or "unsupported document"
            return _error(HTTPStatus.UNPROCESSABLE_ENTITY, reason)
        log.warning("child exited %s (%d bytes of stderr withheld)", code, len(tail))
        return _error(HTTPStatus.INTERNAL_SERVER_ERROR, f"parser child exited {code}")


def _error(code: HTTPStatus, message: str) -> tuple[int, bytes]:
    return code, json.dumps({"error": message}).encode()


def _from_inside(peer: str, own: str) -> bool:
    """A request from this container itself: a child calling the supervisor (review 1.4, M1)."""
    try:
        return peer == own or ipaddress.ip_address(peer).is_loopback
    except ValueError:
        return True


def make_handler(supervisor: Supervisor) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "intake-parser"
        sys_version = ""

        def do_GET(self) -> None:
            if self.path == "/healthz":
                self._reply(HTTPStatus.OK, b'{"status":"ok"}')
            elif self.path == "/ready":
                busy = supervisor.lock.locked()
                self._reply(
                    HTTPStatus.SERVICE_UNAVAILABLE if busy else HTTPStatus.OK,
                    json.dumps({"ready": not busy}).encode(),
                )
            else:
                self._reply(*_error(HTTPStatus.NOT_FOUND, "not found"))

        def do_POST(self) -> None:
            if _from_inside(self.client_address[0], self.connection.getsockname()[0]):
                self._reply(*_error(HTTPStatus.FORBIDDEN, "not from inside the container"))
                return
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
            if len(body) != length:
                self._reply(*_error(HTTPStatus.BAD_REQUEST, "short body"))
                return
            if not supervisor.lock.acquire(blocking=False):
                self._reply(*_error(HTTPStatus.SERVICE_UNAVAILABLE, "busy"))
                return
            try:
                status, payload = supervisor.parse(content_type, body)
            except Exception as exc:
                # Recycle or anything unexpected: the state is unknown, so the container goes.
                log.error("recycling the container: %s", type(exc).__name__)
                # 502, not 503: the driver re-posts on 503 (busy) at once, so one document that
                # keeps forcing recycles would cost up to 25 restarts; 502 uses an attempt
                # (review 1.4, L-B).
                with contextlib.suppress(Exception):
                    self._reply(*_error(HTTPStatus.BAD_GATEWAY, "parser recycling"))
                os._exit(EXIT_RECYCLE)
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

        def log_message(self, format: str, *args: object) -> None:
            log.debug(format, *args)

    return Handler


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    require_sandbox()
    not_dumpable()
    clean_slate()
    supervisor = Supervisor()
    port = int(os.environ.get("INTAKE_PARSER_PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(supervisor))  # noqa: S104
    log.info("parser supervisor listening on %d", port)
    server.serve_forever()


if __name__ == "__main__":
    main()
