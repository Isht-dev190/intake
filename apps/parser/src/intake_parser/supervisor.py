"""The parser's supervisor (ADR 0010): an HTTP front that never opens a document itself.

For each `POST /parse` it starts a fresh child process (one at a time), hands it the document
as a file, and returns the child's JSON. When the child exits (or its time is up), the
supervisor kills every other process in the container, confirms through /proc that none
has a live thread left, and empties every place a child can write: /tmp, /dev/mqueue (POSIX
message queues), /dev/shm (if mounted) and System V IPC objects. Cleanup fails closed: if
anything survives, or cleanup itself fails in any way, the supervisor exits and the container
is recycled, so the next document never sees the previous one's leftovers.

Two user IDs (ADR 0010, amended 2026-12-24): the supervisor runs as root holding only
CAP_SETUID, CAP_SETGID and CAP_KILL (Docker gives no capabilities to a non-root process), and
each child runs as CHILD_UID with no capabilities and no supplementary groups. A child can't
signal, trace or read the supervisor (or tini, PID 1, also root), and can't open its files.
Root without CAP_DAC_OVERRIDE or CAP_FOWNER can't delete what a child leaves in its own
directories, so the wiping is done by a short helper running as the child's user (`scrub`);
the supervisor then checks, as root, that nothing is left.

The child gets no pipes: its input, output and error streams are files the supervisor opened,
in a directory only root can enter, so it holds them only as inherited descriptors; a process
it leaves behind can't hold the supervisor up, and its output is read with a cap.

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
)
# The real child runs isolated (-I): PYTHON* variables and the user site are ignored, and neither
# the current directory (/tmp, where documents are written) nor the script's is on sys.path. It
# needs no PYTHON* setting: its stdout is one JSON write at a normal exit, so PYTHONUNBUFFERED is
# moot, and -B does what PYTHONDONTWRITEBYTECODE did (the root filesystem is read-only anyway).
CHILD_CMD: Final = (sys.executable, "-I", "-B", "-m", "intake_parser.child")
TMP: Final = Path("/tmp")  # noqa: S108 (the container's private tmpfs)
MQUEUE: Final = Path("/dev/mqueue")
SHM: Final = Path("/dev/shm")  # noqa: S108 (the container's own, if mounted)
# Every place a child can write in this container; a test checks the mount table.
WRITABLE: Final = (TMP, MQUEUE, SHM)
# The supervisor's own files for the current child: root's, mode 0700. In sticky /tmp a child
# can't remove, rename or replace it, nor open anything inside.
WORK: Final = TMP / ".supervisor"
# The children's user and group (ADR 0010): no name needed, no supplementary groups, owns nothing
# in the image. Only ever used for children and the scrub helper.
CHILD_UID: Final = 10010
CHILD_GID: Final = 10010
# The supervisor's whole privilege: CAP_KILL (5), CAP_SETGID (6) and CAP_SETUID (7). It refuses to
# run with any other capability (no CAP_DAC_OVERRIDE, CAP_FOWNER, CAP_SYS_PTRACE, ...).
ALLOWED_CAPS: Final = (1 << 5) | (1 << 6) | (1 << 7)
PROC_STATUS: Final = Path("/proc/self/status")
# The scrub helper: isolated mode (no PYTHON* variables, no current directory on the path).
SCRUB_CMD: list[str] = [sys.executable, "-I", "-m", "intake_parser.supervisor", "--scrub"]
SCRUB_TIMEOUT_S: Final = 30.0
EXIT_UNSUPPORTED: Final = 3  # the child's "this is not a document I can parse"
EXIT_RECYCLE: Final = 75
SANDBOX_MARKER: Final = "INTAKE_PARSER_SANDBOX"
# PID 1 (tini) is never killed. It runs as root, so a child's user ID can't attach to it; Yama's
# ptrace restriction (1 = descendants only, or stricter) is kept as a second lock (review 1.4,
# M-A).
YAMA_PTRACE_SCOPE: Final = Path("/proc/sys/kernel/yama/ptrace_scope")
# The Compose healthcheck's command (compose.yaml, `parser.healthcheck.test` after "CMD";
# apps/api/tests/test_compose_config.py checks the two match). Docker starts it as the
# container's user, root, in the working directory /tmp, so it runs isolated (-I): without it
# `python -c` puts the current directory first on sys.path, and a module a child planted in /tmp
# (`/tmp/urllib/__init__.py`) would run as root. -B: it writes no bytecode.
# Cleanup leaves it alone (follow-up 33) only while it is younger than the healthcheck's timeout:
# a child can't start a root process (no capabilities, no_new_privs), so root, this exact command
# line and a young process together can't be a document's leftover; a healthcheck still running
# after its timeout is killed like anything else. A `docker exec` session is killed at the next
# cleanup too: an operator's shell in the parser doesn't outlive a document.
HEALTHCHECK_ARGV: Final = (
    "python",
    "-I",
    "-B",
    "-c",
    "import urllib.request as u; u.urlopen('http://127.0.0.1:8080/healthz', timeout=2)",
)
# compose.yaml `parser.healthcheck.timeout` (test_compose_config.py checks the two match).
HEALTHCHECK_TIMEOUT_S: Final = 5.0
PROC_UPTIME: Final = Path("/proc/uptime")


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
    _require_privileges()


def _require_privileges() -> None:
    """No capability beyond ALLOWED_CAPS, and no way to gain one (no_new_privs): run as root
    without `cap_drop: [ALL]`, the supervisor would hold Docker's whole default set."""
    try:
        fields = dict(
            line.split(":", 1) for line in PROC_STATUS.read_text().splitlines() if ":" in line
        )
        caps = {name: int(fields[name].strip(), 16) for name in ("CapPrm", "CapEff", "CapAmb")}
        no_new_privs = fields["NoNewPrivs"].strip()
    except (OSError, KeyError, ValueError) as exc:
        raise RuntimeError("cannot read this process's capabilities; refusing to start") from exc
    extra = {name: hex(value) for name, value in caps.items() if value & ~ALLOWED_CAPS}
    if extra:
        raise RuntimeError(f"capabilities beyond SETUID, SETGID and KILL: {extra}")
    if no_new_privs != "1":
        raise RuntimeError("no_new_privs is not set; the parser needs no-new-privileges")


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


def process_age_s(pid: int) -> float | None:
    """Seconds since `pid` started (its start time in /proc/<pid>/stat against /proc/uptime), or
    None if either can't be read."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        uptime = float(PROC_UPTIME.read_text().split()[0])
        # Field 22, starttime, in clock ticks after boot; the fields after the command name (in
        # parentheses, may contain spaces) start at field 3.
        started = int(stat[stat.rindex(")") + 2 :].split()[19]) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None
    return uptime - started


def is_healthcheck(pid: int) -> bool:
    """True only for a process whose real, effective, saved and filesystem user IDs are all 0,
    whose command line is exactly HEALTHCHECK_ARGV, and which started less than the healthcheck's
    timeout ago. Unreadable means no: it gets killed."""
    try:
        status = Path(f"/proc/{pid}/status").read_text()
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    uids = next((line.split()[1:] for line in status.splitlines() if line.startswith("Uid:")), [])
    if uids != ["0", "0", "0", "0"]:
        return False
    if cmdline != b"".join(arg.encode() + b"\0" for arg in HEALTHCHECK_ARGV):
        return False
    age = process_age_s(pid)
    return age is not None and age < HEALTHCHECK_TIMEOUT_S


def spared() -> set[int]:
    """PID 1 (the init that reaps orphans), this process and the healthcheck's processes
    running now: what cleanup never kills."""
    keep = {1, os.getpid()}
    return keep | {pid for pid in other_pids(keep) if is_healthcheck(pid)}


def kill_everything_else(deadline_s: float = 5.0) -> None:
    """SIGKILL every process but PID 1 (the init that reaps orphans), this one and a running
    healthcheck (`spared`), zombies included: SIGKILL to a zombie leader kills its remaining
    threads, and to a plain zombie it does nothing. Done when no other process has a live
    thread. The supervisor holds CAP_KILL, so a refusal means something is wrong: recycle."""
    end = time.monotonic() + deadline_s
    while True:
        # Looked at again each round: a spared PID that exits can be reused by anything.
        keep = spared()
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


def empty_dir(path: Path, keep: frozenset[str] = frozenset()) -> None:
    """Delete everything under `path` except the top-level names in `keep`, iteratively (no
    recursion limit on deep trees), first giving back to the owner any permission a child took
    away (a read-only directory can't be emptied otherwise). Symlinks are removed, never
    followed. Only works on what the calling user owns: the scrub helper runs as the child."""
    if not path.is_dir():
        return
    with os.scandir(path) as entries:
        for entry in list(entries):
            if entry.name in keep:
                continue
            if entry.is_dir(follow_symlinks=False):
                _remove_tree(entry.path)
            else:
                os.unlink(entry.path)
    left = sorted(set(os.listdir(path)) - keep)
    if left:
        raise Recycle(f"could not empty {path}: {left[:5]}")


def _remove_tree(top: str) -> None:
    os.chmod(top, stat.S_IRWXU)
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
    os.rmdir(top)


_IPC_RMID: Final = 0


def clear_sysv_ipc() -> None:
    """Shared memory, semaphores and message queues outlive their creator and are not files
    (review follow-up 8). Remove every one in the namespace: run as the child's user, which
    created them (root without CAP_SYS_ADMIN can't)."""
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


def work_dir() -> Path:
    """The supervisor's private directory, created on first use and checked every time: a
    directory (not a link), root's, mode 0700. Anything else and the container goes."""
    with contextlib.suppress(FileExistsError):
        os.mkdir(WORK, 0o700)
    info = os.lstat(WORK)
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise Recycle(f"{WORK} is not the supervisor's private directory")
    return WORK


def scrub() -> int:
    """The scrub helper (`python -I -m intake_parser.supervisor --scrub`), run as CHILD_UID with
    no capabilities: kill every process this user can signal, then empty /tmp (all but the
    supervisor's directory), /dev/mqueue, /dev/shm and SysV IPC. Exit 0 only if all of it went."""
    require_sandbox()
    if os.getuid() != CHILD_UID or os.geteuid() != CHILD_UID:
        # kill(-1) as anyone else would hit processes that aren't the child's.
        raise RuntimeError("the scrub helper runs only as the children's user")
    with contextlib.suppress(OSError):
        os.kill(-1, signal.SIGKILL)  # every process this user may signal, except PID 1 and us
    try:
        empty_dir(TMP, keep=frozenset({WORK.name}))
        empty_dir(MQUEUE)
        empty_dir(SHM)
        clear_sysv_ipc()
    except Exception:  # any failure is the same answer: not clean
        return 1
    return 0


def _scrub_as_child() -> None:
    try:
        done = subprocess.run(  # noqa: S603 (fixed command)
            SCRUB_CMD,
            user=CHILD_UID,
            group=CHILD_GID,
            extra_groups=[],
            env={SANDBOX_MARKER: "1"},
            cwd="/",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=SCRUB_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise Recycle("the scrub helper timed out") from exc
    if done.returncode != 0:
        raise Recycle(f"the scrub helper exited {done.returncode}")


def _verify_clean() -> None:
    """Checked as root, independently of what the scrub helper reported."""
    alive = live_pids(spared())
    if alive:
        raise Recycle(f"processes survived: {alive}")
    left = sorted(set(os.listdir(TMP)) - {WORK.name})
    if left:
        raise Recycle(f"{TMP} is not empty: {len(left)} entries")
    if os.listdir(work_dir()):
        raise Recycle(f"{WORK} is not empty")
    for path in (MQUEUE, SHM):
        if path.is_dir() and os.listdir(path):
            raise Recycle(f"{path} is not empty")
    for kind in ("shm", "sem", "msg"):
        table = Path(f"/proc/sysvipc/{kind}")
        if table.exists() and _ipc_ids(table):
            raise Recycle(f"sysv {kind} objects remain")


def clean_slate() -> None:
    """Kill everything, wipe the supervisor's own files, scrub as the child's user, kill again,
    then check. Fails closed: any error here, of any kind, becomes Recycle (review 1.4, H1)."""
    require_sandbox()
    try:
        kill_everything_else()
        empty_dir(work_dir())
        _scrub_as_child()
        kill_everything_else()
        _verify_clean()
    except Recycle:
        raise
    except Exception as exc:
        raise Recycle(f"cleanup failed: {type(exc).__name__}: {exc}") from exc


def not_dumpable() -> None:
    """Same-user processes can't read this one's memory, environment or file descriptors
    through /proc, whatever the kernel's ptrace policy (review 1.4, M3). The children no longer
    share the supervisor's user ID; kept as defence in depth."""
    pr_set_dumpable = 4
    if ctypes.CDLL(None, use_errno=True).prctl(pr_set_dumpable, 0, 0, 0, 0) != 0:
        raise RuntimeError("prctl(PR_SET_DUMPABLE) failed")


@contextlib.contextmanager
def _workfile(name: str, data: bytes | None = None) -> Iterator[int]:
    """A new file (a new inode each document) in the private directory, removed afterwards."""
    path = work_dir() / name
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        if data is not None:
            os.write(fd, data)
            os.lseek(fd, 0, os.SEEK_SET)
        yield fd
    finally:
        os.close(fd)
        os.unlink(path)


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
        self.child_cmd = child_cmd or list(CHILD_CMD)
        self.timeout_s = timeout_s
        self.lock = threading.Lock()
        self.served = 0
        self.last_child_pid: int | None = None

    def parse(self, content_type: str, body: bytes) -> tuple[int, bytes]:
        """Run one child for one document. Returns an HTTP status and a JSON body."""
        started = time.monotonic()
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
                    # Its own user ID: setuid from root drops every capability.
                    user=CHILD_UID,
                    group=CHILD_GID,
                    extra_groups=[],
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
    if sys.argv[1:] == ["--scrub"]:
        sys.exit(scrub())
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
