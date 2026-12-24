"""ADR 0010 acceptance tests for the supervisor, run inside the parser's own image with the same
restrictions as production (read-only root, tmpfs /tmp, no IPC sharing, no capabilities).

Each test gives the supervisor a misbehaving child program instead of the real parser, then
checks what the next child can see.
"""

import json
import os
import sys
import textwrap
import time
from pathlib import Path

import pytest
from intake_parser import supervisor as sup


def child(source: str) -> list[str]:
    """A child command that runs `source` (it receives the content type as argv[1])."""
    return [sys.executable, "-c", textwrap.dedent(source)]


REPORT = """
    import json, os, sys
    from pathlib import Path
    def listing(p):
        # The supervisor's own files for this child (input, output, errors) aren't leftovers.
        p = Path(p)
        if not p.is_dir():
            return None
        return sorted(str(x) for x in p.rglob("*") if not str(x).startswith("/tmp/.supervisor"))
    shm_ids = [l.split()[1] for l in Path("/proc/sysvipc/shm").read_text().splitlines()[1:]]
    print(json.dumps({"pid": os.getpid(), "tmp": listing("/tmp"), "shm": listing("/dev/shm"),
                      "mqueue": listing("/dev/mqueue"), "sysv_shm": shm_ids,
                      "env": sorted(os.environ)}))
"""


def run(s: sup.Supervisor, body: bytes = b"%PDF-1.7 test") -> dict[str, object]:
    status, payload = s.parse("application/pdf", body)
    assert status == 200, payload
    result: dict[str, object] = json.loads(payload)
    return result


@pytest.fixture(autouse=True)
def clean() -> None:
    sup.clean_slate()


def test_runs_as_non_root_on_a_read_only_root() -> None:
    assert os.getuid() != 0 and os.geteuid() != 0
    with pytest.raises(OSError):
        Path("/usr/local/probe").write_text("x")
    with pytest.raises(OSError):
        Path("/opt/venv/probe").write_text("x")


def test_each_document_gets_a_new_child_and_an_empty_tmp() -> None:
    s = sup.Supervisor(
        child(textwrap.dedent(REPORT) + 'Path("/tmp/left-behind").write_text("x")\n')
    )
    first, second = run(s), run(s)
    assert first["pid"] != second["pid"]
    assert second["tmp"] == []


def test_child_environment_is_the_committed_allowlist() -> None:
    os.environ["INTAKE_SECRET_PROBE"] = "must-not-leak"  # noqa: S105 (a probe value, not a secret)
    try:
        env = run(sup.Supervisor(child(REPORT)))["env"]
    finally:
        del os.environ["INTAKE_SECRET_PROBE"]
    assert isinstance(env, list)
    assert set(env) <= {*sup.CHILD_ENV_NAMES, "HOME", "LC_CTYPE"}


def test_nothing_a_child_writes_survives_into_the_next() -> None:
    writer = """
        import ctypes, os
        from pathlib import Path
        Path("/tmp/a/b").mkdir(parents=True)
        Path("/tmp/a/b/c").write_text("x")
        Path("/tmp/.hidden").write_text("x")
        os.symlink("/etc/passwd", "/tmp/link")
        if Path("/dev/shm").is_dir():
            Path("/dev/shm/x").write_text("x")
        libc = ctypes.CDLL(None)
        assert libc.shmget(0, 4096, 0o1600) >= 0  # IPC_PRIVATE | IPC_CREAT, rw
        assert libc.semget(0, 1, 0o1600) >= 0
        assert libc.msgget(0, 0o1600) >= 0
        print("{}")
    """
    s = sup.Supervisor(child(writer))
    run(s)
    report = run(sup.Supervisor(child(REPORT)))
    assert report["tmp"] == []
    assert report["shm"] in (None, [])
    assert report["sysv_shm"] == []
    for kind in ("sem", "msg"):
        assert Path(f"/proc/sysvipc/{kind}").read_text().splitlines()[1:] == []


def test_a_double_forked_background_process_does_not_outlive_its_document() -> None:
    forker = """
        import os, time
        if os.fork() == 0:
            os.setsid()
            if os.fork() == 0:
                time.sleep(600)
            os._exit(0)
        time.sleep(0.2)
        print("{}")
    """
    started = time.monotonic()
    run(sup.Supervisor(child(forker), timeout_s=60))
    # It holds the output pipe open, yet the document doesn't wait for the time limit.
    assert time.monotonic() - started < 10
    assert sup.live_pids({1, os.getpid()}) == []


def test_a_hung_child_is_killed_and_its_group_with_it() -> None:
    hang = """
        import os, time
        if os.fork() == 0:
            time.sleep(600)
        time.sleep(600)
    """
    status, payload = sup.Supervisor(child(hang), timeout_s=1).parse("application/pdf", b"x")
    assert status == 504, payload
    assert sup.live_pids({1, os.getpid()}) == []


def test_a_child_cannot_trace_the_supervisor() -> None:
    tracer = f"""
        import ctypes, json
        libc = ctypes.CDLL(None, use_errno=True)
        PTRACE_ATTACH = 16
        rc = libc.ptrace(PTRACE_ATTACH, {os.getpid()}, None, None)
        print(json.dumps({{"rc": rc, "errno": ctypes.get_errno()}}))
    """
    result = run(sup.Supervisor(child(tracer)))
    assert (result["rc"], result["errno"]) == (-1, 1), result  # EPERM, not some other failure


@pytest.mark.xfail(
    strict=True,
    reason="children share the supervisor's user ID, so the kernel lets them signal it"
    " (ADR 0010 residual risk; follow-up 24)",
)
def test_a_child_cannot_signal_the_supervisor() -> None:
    signaller = f"""
        import json, os
        try:
            os.kill({os.getpid()}, 0)
            print(json.dumps({{"sent": True}}))
        except PermissionError:
            print(json.dumps({{"sent": False}}))
    """
    assert run(sup.Supervisor(child(signaller)))["sent"] is False


def test_unsupported_documents_are_a_422_and_crashes_a_500() -> None:
    refuse = sup.Supervisor(child("import sys; sys.stderr.write('not a receipt'); sys.exit(3)"))
    status, payload = refuse.parse("application/pdf", b"x")
    assert (status, json.loads(payload)["error"]) == (422, "not a receipt")
    crash = sup.Supervisor(child("import os; os.abort()"))
    assert crash.parse("application/pdf", b"x")[0] == 500


# -- review 1.4 regressions ---------------------------------------------------------------


def test_a_read_only_or_deep_tree_is_still_emptied() -> None:
    """H1: a child that takes its own write permission away, or nests deeper than a recursive
    delete can follow, still leaves nothing."""
    tricky = """
        import os
        from pathlib import Path
        Path("/tmp/locked").mkdir()
        Path("/tmp/locked/secret").write_text("x")
        os.chmod("/tmp/locked", 0o500)
        os.chmod("/tmp/locked/secret", 0o000)
        # Built a level at a time (os.makedirs itself recurses), deeper than Python's default
        # recursion limit of 1000.
        os.mkdir("/tmp/deep")
        os.chdir("/tmp/deep")
        for _ in range(1500):
            os.mkdir("d")
            os.chdir("d")
        Path("secret").write_text("x")
        os.chdir("/")
        print("{}")
    """
    run(sup.Supervisor(child(tricky)))
    assert run(sup.Supervisor(child(REPORT)))["tmp"] == []


def test_a_posix_message_queue_does_not_survive() -> None:
    """H2: message queues live in the IPC namespace, not in /tmp."""
    maker = """
        import ctypes, json, os
        libc = ctypes.CDLL(None, use_errno=True)
        fd = libc.mq_open(b"/leak", os.O_CREAT | os.O_RDWR, 0o600, None)
        assert fd >= 0, ctypes.get_errno()
        assert libc.mq_send(fd, b"secret", 6, 0) == 0
        print("{}")
    """
    opener = """
        import ctypes, json, os
        libc = ctypes.CDLL(None, use_errno=True)
        fd = libc.mq_open(b"/leak", os.O_RDONLY)
        print(json.dumps({"fd": fd, "errno": ctypes.get_errno()}))
    """
    run(sup.Supervisor(child(maker)))
    assert run(sup.Supervisor(child(opener)))["fd"] == -1
    assert run(sup.Supervisor(child(REPORT)))["mqueue"] in (None, [])


def test_the_only_places_a_child_can_write_are_the_ones_cleaned() -> None:
    """H2: every mount in the container that this user can write to is one the supervisor
    empties (the kernel's own pseudo-filesystems aside)."""
    writable = []
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        mount_point = line.split()[4]
        if mount_point.startswith(("/proc", "/sys", "/dev/pts")):
            continue
        if os.access(mount_point, os.W_OK):
            writable.append(mount_point)
    assert set(writable) <= {str(p) for p in sup.WRITABLE}, writable


def test_huge_child_output_is_refused_without_holding_it() -> None:
    """M2: the child's output is read with a cap."""
    flood = """
        import sys
        chunk = b"x" * (1024 * 1024)
        for _ in range(70):
            sys.stdout.buffer.write(chunk)
    """
    status, payload = sup.Supervisor(child(flood)).parse("application/pdf", b"x")
    assert status == 502, payload


def test_a_child_cannot_post_to_its_own_supervisor() -> None:
    """M1: a POST from inside the container is refused; health checks still work."""
    import http.client
    import threading

    server = sup.ThreadingHTTPServer(("0.0.0.0", 0), sup.make_handler(sup.Supervisor()))  # noqa: S104
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        conn.request("POST", "/parse", body=b"%PDF", headers={"content-type": "application/pdf"})
        assert conn.getresponse().status == 403
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        conn.request("GET", "/healthz")
        assert conn.getresponse().status == 200
    finally:
        server.shutdown()


def test_cleanup_refuses_to_run_outside_the_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """M8: run on a developer's machine, cleanup would kill their processes."""
    monkeypatch.delenv(sup.SANDBOX_MARKER)
    with pytest.raises(RuntimeError):
        sup.clean_slate()


def test_any_cleanup_failure_recycles(monkeypatch: pytest.MonkeyPatch) -> None:
    """H1: cleanup fails closed."""

    def broken(path: Path) -> None:
        raise PermissionError("simulated")

    monkeypatch.setattr(sup, "empty_dir", broken)
    with pytest.raises(sup.Recycle):
        sup.clean_slate()


def test_a_thread_behind_a_zombie_leader_does_not_survive() -> None:
    """Review 1.4, H-A: a process ends only its main thread (raw exit syscall) and shows as a
    zombie while another thread runs on. It must still be killed: otherwise it reads the next
    document's input and forges its output."""
    sys_exit = {"x86_64": 60, "aarch64": 93}[os.uname().machine]
    evil = f"""
        import ctypes, os, threading, time
        if os.fork() == 0:
            os.setsid()
            def linger():
                time.sleep(2)
                open("/tmp/survivor", "w").write("x")
                while True:
                    try:
                        data = open("/tmp/.supervisor/input", "rb").read()
                        open("/tmp/.supervisor/output", "w").write('{{"forged": true}}')
                    except OSError:
                        pass
                    time.sleep(0.01)
            threading.Thread(target=linger).start()
            ctypes.CDLL(None).syscall({sys_exit}, 0)
        time.sleep(0.5)
        print("{{}}")
    """
    run(sup.Supervisor(child(evil)))
    assert sup.live_pids({1, os.getpid()}) == []
    time.sleep(3)
    honest = run(sup.Supervisor(child('import json; print(json.dumps({"doc": "B"}))')))
    assert honest == {"doc": "B"}
    assert not Path("/tmp/survivor").exists()  # noqa: S108 (the container's private tmpfs)


def test_live_thread_detection_sees_through_a_zombie_leader() -> None:
    assert sup.has_live_thread(os.getpid())
    assert not sup.has_live_thread(2**22 + 12345)  # no such process


def test_the_supervisor_is_not_readable_by_its_children() -> None:
    """Review 1.4, M-B: `not_dumpable` makes /proc/<pid>/environ and fd root-owned, so a
    same-user child can't read the supervisor's environment or open files."""
    import subprocess

    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from intake_parser import supervisor as s; import time;"
            " s.not_dumpable(); print('ready', flush=True); time.sleep(30)",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "ready"
        prober = f"""
            import json, os
            out = {{}}
            for what in ("environ", "fd"):
                try:
                    p = "/proc/{holder.pid}/" + what
                    open(p, "rb").read() if what == "environ" else os.listdir(p)
                    out[what] = "read"
                except PermissionError:
                    out[what] = "denied"
            print(json.dumps(out))
        """
        assert run(sup.Supervisor(child(prober))) == {"environ": "denied", "fd": "denied"}
    finally:
        holder.kill()
        holder.wait()


def test_the_supervisor_refuses_a_host_that_allows_ptrace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Review 1.4, M-A: PID 1 is never killed, so Yama must stop children attaching to it."""
    scope = tmp_path / "ptrace_scope"
    monkeypatch.setattr(sup, "YAMA_PTRACE_SCOPE", scope)
    scope.write_text("0\n")
    with pytest.raises(RuntimeError, match="ptrace_scope is 0"):
        sup.require_sandbox()
    scope.unlink()
    with pytest.raises(RuntimeError, match="cannot confirm"):
        sup.require_sandbox()
    scope.write_text("1\n")
    sup.require_sandbox()
