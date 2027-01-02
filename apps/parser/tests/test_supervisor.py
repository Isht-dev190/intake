"""ADR 0010 acceptance tests for the supervisor, run inside the parser's own image with the same
restrictions as production (read-only root, tmpfs /tmp, no IPC sharing; this test process is the
supervisor: root with only CAP_SETUID, CAP_SETGID and CAP_KILL, and its children run as
CHILD_UID with none).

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


def _status(text: str) -> dict[str, str]:
    return {
        k: v.strip() for k, v in (line.split(":", 1) for line in text.splitlines() if ":" in line)
    }


def test_the_supervisor_holds_only_its_three_capabilities_on_a_read_only_root() -> None:
    status = _status(Path("/proc/self/status").read_text())
    assert os.getresuid() == (0, 0, 0)
    for name in ("CapPrm", "CapEff"):
        assert int(status[name], 16) == sup.ALLOWED_CAPS == 0xE0, status[name]  # KILL|SETGID|SETUID
    assert int(status["CapAmb"], 16) == 0
    assert status["NoNewPrivs"] == "1"
    with pytest.raises(OSError):
        Path("/usr/local/probe").write_text("x")
    with pytest.raises(OSError):
        Path("/opt/venv/probe").write_text("x")


def test_a_child_runs_as_its_own_user_with_no_capabilities() -> None:
    identity = """
        import json, os
        from pathlib import Path
        status = {k: v.strip() for k, v in
                  (l.split(":", 1) for l in Path("/proc/self/status").read_text().splitlines()
                   if ":" in l)}
        print(json.dumps({
            "uid": os.getresuid(), "gid": os.getresgid(), "groups": os.getgroups(),
            "caps": {k: int(status[k], 16) for k in ("CapInh", "CapPrm", "CapEff", "CapAmb")},
            "nnp": status["NoNewPrivs"],
        }))
    """
    result = run(sup.Supervisor(child(identity)))
    assert result["uid"] == [sup.CHILD_UID] * 3 and result["gid"] == [sup.CHILD_GID] * 3
    assert result["groups"] == []
    assert result["caps"] == {"CapInh": 0, "CapPrm": 0, "CapEff": 0, "CapAmb": 0}
    assert result["nnp"] == "1"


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


def test_the_real_child_runs_isolated() -> None:
    """Follow-up 56: the child's interpreter flags put nothing from /tmp (its cwd) on sys.path."""
    probe = "import json, sys; print(json.dumps([sys.flags.isolated, sys.path]))"
    python = list(sup.CHILD_CMD[: sup.CHILD_CMD.index("-m")])
    status, payload = sup.Supervisor([*python, "-c", probe]).parse("application/pdf", b"x")
    assert status == 200, payload
    isolated, path = json.loads(payload)
    assert isolated == 1
    assert not [p for p in path if p in ("", ".") or p.startswith(str(sup.TMP))]


def test_a_module_planted_in_tmp_does_not_shadow_the_parser() -> None:
    """Follow-up 56: without -I, `python -m intake_parser.child` with cwd=/tmp would import a
    planted /tmp/intake_parser package instead of the installed one."""
    import subprocess

    planter = (
        "from pathlib import Path; p = Path('/tmp/intake_parser'); p.mkdir();"
        " (p / '__init__.py').write_text('');"
        " (p / 'child.py').write_text('print(\"SHADOWED\")')"
    )
    subprocess.run(  # noqa: S603 (fixed command)
        [sys.executable, "-I", "-c", planter],
        check=True,
        cwd="/",
        user=sup.CHILD_UID,
        group=sup.CHILD_GID,
        extra_groups=[],
    )
    planted = sup.TMP / "intake_parser"
    assert (planted / "child.py").is_file()
    status, payload = sup.Supervisor().parse("application/pdf", b"%PDF-1.7 not a real pdf")
    assert b"SHADOWED" not in payload
    assert status == 422, payload  # the installed child ran, and refused the document
    assert not planted.exists()  # and the plant was cleaned up after it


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


def test_cleanup_spares_the_healthcheck_and_nothing_that_imitates_it() -> None:
    """Follow-up 33: Docker's healthcheck (root, HEALTHCHECK_ARGV) runs on through a cleanup.
    The same command line as the children's user, and any other root process (a `docker exec`
    session), are killed."""
    import socket
    import subprocess

    def start(args: list[str], uid: int | None = None) -> subprocess.Popen[bytes]:
        return subprocess.Popen(  # noqa: S603 (fixed commands)
            args,
            user=uid,
            group=None if uid is None else sup.CHILD_GID,
            extra_groups=None if uid is None else [],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    with socket.socket() as listener:
        # Accepts nothing: the healthcheck connects, then waits up to its 2 s timeout.
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 8080))
        listener.listen(8)
        check = start(list(sup.HEALTHCHECK_ARGV))
        shell = start([sys.executable, "-c", "import time; time.sleep(60)"])
        imitation = start(list(sup.HEALTHCHECK_ARGV), uid=sup.CHILD_UID)
        try:
            time.sleep(0.3)
            assert sup.is_healthcheck(check.pid)
            assert not sup.is_healthcheck(shell.pid)
            assert not sup.is_healthcheck(imitation.pid)
            sup.kill_everything_else()
            assert sup.has_live_thread(check.pid)
            assert not sup.has_live_thread(shell.pid)
            assert not sup.has_live_thread(imitation.pid)
        finally:
            check.kill()
            check.wait()
    assert sup.live_pids(sup.spared()) == []


def test_a_module_planted_in_tmp_does_not_run_in_the_root_healthcheck() -> None:
    """Review of 2026-12-25 (High): Docker runs the healthcheck as root in the working directory
    /tmp, which children write. `python -c` without -I puts that directory first on sys.path, so
    a planted /tmp/urllib would run as root; HEALTHCHECK_ARGV is isolated. The same command
    without -I is run too, to show the plant would have worked."""
    import subprocess

    marker = sup.TMP / "planted-ran"
    planted = f"open({str(marker)!r}, 'w').close()\nprint('PLANTED')\n"
    planter = (
        "import sys; from pathlib import Path; p = Path('/tmp/urllib'); p.mkdir();"
        " (p / '__init__.py').write_text(sys.argv[1])"
    )
    subprocess.run(  # noqa: S603 (fixed command)
        [sys.executable, "-I", "-c", planter, planted],
        check=True,
        cwd="/",
        user=sup.CHILD_UID,
        group=sup.CHILD_GID,
        extra_groups=[],
    )

    def healthcheck(argv: list[str]) -> bytes:
        done = subprocess.run(  # noqa: S603 (fixed commands)
            argv, cwd=sup.TMP, capture_output=True, timeout=30, check=False
        )
        return done.stdout + done.stderr

    try:
        output = healthcheck(list(sup.HEALTHCHECK_ARGV))
        assert b"PLANTED" not in output
        assert not marker.exists()
        unisolated = [arg for arg in sup.HEALTHCHECK_ARGV if arg != "-I"]
        assert b"PLANTED" in healthcheck(unisolated)  # the control: without -I, the plant runs
        assert marker.exists()
    finally:
        # Root's file: the scrub (the children's user) can't remove it from sticky /tmp.
        marker.unlink(missing_ok=True)


def test_a_healthcheck_older_than_its_timeout_is_not_spared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A healthcheck still running after Docker's timeout is no longer spared: a process that
    keeps HEALTHCHECK_ARGV as its command line can't stay across documents."""
    import socket
    import subprocess

    monkeypatch.setattr(sup, "HEALTHCHECK_TIMEOUT_S", 0.5)
    with socket.socket() as listener:
        # Accepts nothing: the healthcheck connects, then waits up to its 2 s timeout.
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 8080))
        listener.listen(8)
        check = subprocess.Popen(  # noqa: S603 (fixed command)
            list(sup.HEALTHCHECK_ARGV),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            time.sleep(0.1)
            assert sup.is_healthcheck(check.pid)  # young: spared
            age = sup.process_age_s(check.pid)
            assert age is not None and 0 <= age < 0.5
            time.sleep(0.8)
            assert sup.has_live_thread(check.pid)  # still waiting on its own 2 s timeout
            assert not sup.is_healthcheck(check.pid)
            sup.kill_everything_else()
            assert not sup.has_live_thread(check.pid)
        finally:
            check.kill()
            check.wait()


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


def test_a_child_cannot_signal_the_supervisor() -> None:
    """Follow-up 24: a different user ID, so the kernel refuses (signal 0 runs the same
    permission check as a real signal, without sending one). PID 1 (tini) is root too."""
    signaller = f"""
        import json, os
        out = {{}}
        for name, pid in (("supervisor", {os.getpid()}), ("init", 1)):
            try:
                os.kill(pid, 0)
                out[name] = "sent"
            except PermissionError:
                out[name] = "EPERM"
        print(json.dumps(out))
    """
    result = run(sup.Supervisor(child(signaller)))
    assert result == {"supervisor": "EPERM", "init": "EPERM"}


def test_a_child_cannot_open_the_supervisors_files() -> None:
    """Its input, output and errors are only inherited descriptors: by path (or by reopening
    /proc/self/fd) it can't read, write, list, add to, rename or remove them."""
    opener = """
        import json, os
        out = {}
        attempts = {
            "list": lambda: os.listdir("/tmp/.supervisor"),
            "read input": lambda: open("/tmp/.supervisor/input", "rb").read(),
            "write output": lambda: open("/tmp/.supervisor/output", "r+b"),
            "reopen stdin": lambda: open("/proc/self/fd/0", "r+b"),
            "create": lambda: open("/tmp/.supervisor/new", "w"),
            "rename": lambda: os.rename("/tmp/.supervisor", "/tmp/moved"),
            "rmdir": lambda: os.rmdir("/tmp/.supervisor"),
            "chmod": lambda: os.chmod("/tmp/.supervisor", 0o777),
        }
        for name, attempt in attempts.items():
            try:
                attempt()
                out[name] = "allowed"
            except PermissionError:
                out[name] = "denied"
            except OSError as exc:
                out[name] = f"errno {exc.errno}"
        print(json.dumps(out))
    """
    result = run(sup.Supervisor(child(opener)))
    assert set(result.values()) == {"denied"}, result


def test_a_child_cannot_read_the_supervisor_through_proc() -> None:
    """Different user IDs: /proc/<pid>/environ, fd and mem of the supervisor and of PID 1 are
    denied, whether or not the process is dumpable (this test process is)."""
    prober = f"""
        import json, os
        out = {{}}
        for pid in ({os.getpid()}, 1):
            for what in ("environ", "fd", "mem"):
                path = f"/proc/{{pid}}/{{what}}"
                try:
                    os.listdir(path) if what == "fd" else open(path, "rb").read(1)
                    out[f"{{pid}}/{{what}}"] = "read"
                except PermissionError:
                    out[f"{{pid}}/{{what}}"] = "denied"
        print(json.dumps(out))
    """
    result = run(sup.Supervisor(child(prober)))
    assert len(result) == 6 and set(result.values()) == {"denied"}, result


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
    """H2: every mount in the container that a child's user can write to is one the cleanup
    empties (the kernel's own pseudo-filesystems aside). Checked from inside a child."""
    mounts = """
        import json, os
        from pathlib import Path
        writable = []
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            mount_point = line.split()[4]
            if mount_point.startswith(("/proc", "/sys", "/dev/pts")):
                continue
            if os.access(mount_point, os.W_OK):
                writable.append(mount_point)
        print(json.dumps({"writable": writable}))
    """
    writable = run(sup.Supervisor(child(mounts)))["writable"]
    assert isinstance(writable, list) and str(sup.TMP) in writable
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

    def broken(path: Path, keep: frozenset[str] = frozenset()) -> None:
        raise PermissionError("simulated")

    monkeypatch.setattr(sup, "empty_dir", broken)
    with pytest.raises(sup.Recycle):
        sup.clean_slate()


def test_a_file_the_child_user_cannot_remove_recycles() -> None:
    """Something in /tmp the scrub helper (the child's user) can't delete: here a file of
    root's. The helper fails and the container is recycled, never reused."""
    stuck = Path("/tmp/stuck")  # noqa: S108 (the container's private tmpfs)
    stuck.write_text("x")
    try:
        with pytest.raises(sup.Recycle, match="scrub helper exited"):
            sup.clean_slate()
        assert stuck.exists()
    finally:
        stuck.unlink()


def test_the_supervisor_checks_for_itself_what_the_scrub_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scrub helper that reports success but removed nothing: the supervisor's own check, as
    root, still finds the child's file and recycles."""
    s = sup.Supervisor(child('open("/tmp/left-behind", "w").write("x"); print("{}")'))
    monkeypatch.setattr(sup, "SCRUB_CMD", [sys.executable, "-c", "pass"])
    with pytest.raises(sup.Recycle, match="tmp is not empty"):
        s.parse("application/pdf", b"x")


def test_the_scrub_helper_runs_only_as_the_child_user() -> None:
    """Its kill(-1) as root (with CAP_KILL) would kill every process in the container."""
    with pytest.raises(RuntimeError, match="children's user"):
        sup.scrub()


def test_the_supervisor_refuses_extra_capabilities(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run as root without `cap_drop: [ALL]` (Docker's default set includes CAP_DAC_OVERRIDE
    and CAP_FOWNER), or without no-new-privileges, the supervisor won't start."""
    status = sup.work_dir() / "status"
    monkeypatch.setattr(sup, "PROC_STATUS", status)
    base = {
        "CapPrm": "00000000000000e0",
        "CapEff": "00000000000000e0",
        "CapAmb": "0",
        "NoNewPrivs": "1",
    }

    def write(**fields: str) -> None:
        status.write_text("".join(f"{k}:\t{v}\n" for k, v in {**base, **fields}.items()))

    write(CapEff="00000000000000e2")  # + CAP_DAC_OVERRIDE
    with pytest.raises(RuntimeError, match="beyond SETUID"):
        sup.require_sandbox()
    write(CapPrm="00000000000000e8")  # + CAP_FOWNER, permitted but not effective
    with pytest.raises(RuntimeError, match="beyond SETUID"):
        sup.require_sandbox()
    write(NoNewPrivs="0")
    with pytest.raises(RuntimeError, match="no_new_privs"):
        sup.require_sandbox()
    write()
    sup.require_sandbox()


def test_a_thread_behind_a_zombie_leader_does_not_survive() -> None:
    """Review 1.4, H-A: a process ends only its main thread (raw exit syscall) and shows as a
    zombie while another thread runs on. It must still be killed: otherwise it could tamper with
    the next document (its files are no longer open to it by path, but /tmp is)."""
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


def test_a_non_dumpable_process_is_not_readable_by_a_same_user_child() -> None:
    """Review 1.4, M-B: `not_dumpable` makes /proc/<pid>/environ and fd root-owned. The
    children no longer share the supervisor's user ID; this checks the second lock on its own,
    with a holder process running as the children's user."""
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
        user=sup.CHILD_UID,
        group=sup.CHILD_GID,
        extra_groups=[],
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


def test_the_supervisor_refuses_a_host_that_allows_ptrace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review 1.4, M-A: PID 1 is never killed; Yama is the second lock (after the user ID) that
    stops children attaching to it. (Not tmp_path: anything of root's left in /tmp makes the
    cleanup recycle; the supervisor's own directory is emptied by root.)"""
    scope = sup.work_dir() / "ptrace_scope"
    monkeypatch.setattr(sup, "YAMA_PTRACE_SCOPE", scope)
    scope.write_text("0\n")
    with pytest.raises(RuntimeError, match="ptrace_scope is 0"):
        sup.require_sandbox()
    scope.unlink()
    with pytest.raises(RuntimeError, match="cannot confirm"):
        sup.require_sandbox()
    scope.write_text("1\n")
    sup.require_sandbox()
