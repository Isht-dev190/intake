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
        p = Path(p)
        return sorted(str(x) for x in p.rglob("*")) if p.is_dir() else None
    shm_ids = [l.split()[1] for l in Path("/proc/sysvipc/shm").read_text().splitlines()[1:]]
    print(json.dumps({"pid": os.getpid(), "tmp": listing("/tmp"), "shm": listing("/dev/shm"),
                      "sysv_shm": shm_ids, "env": sorted(os.environ)}))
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
    s = sup.Supervisor(child(textwrap.dedent(REPORT) + 'Path("/tmp/left-behind").write_text("x")\n'))
    first, second = run(s), run(s)
    assert first["pid"] != second["pid"]
    assert second["tmp"] == []


def test_child_environment_is_the_committed_allowlist() -> None:
    os.environ["INTAKE_SECRET_PROBE"] = "must-not-leak"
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
    alive = [p for p in sup.other_pids({1, os.getpid()}) if not sup._is_zombie(p)]
    assert alive == []


def test_a_hung_child_is_killed_and_its_group_with_it() -> None:
    hang = """
        import os, time
        if os.fork() == 0:
            time.sleep(600)
        time.sleep(600)
    """
    status, payload = sup.Supervisor(child(hang), timeout_s=1).parse("application/pdf", b"x")
    assert status == 504, payload
    assert [p for p in sup.other_pids({1, os.getpid()}) if not sup._is_zombie(p)] == []


def test_a_child_cannot_trace_the_supervisor() -> None:
    tracer = f"""
        import ctypes, json
        libc = ctypes.CDLL(None, use_errno=True)
        PTRACE_ATTACH = 16
        rc = libc.ptrace(PTRACE_ATTACH, {os.getpid()}, None, None)
        print(json.dumps({{"rc": rc, "errno": ctypes.get_errno()}}))
    """
    result = run(sup.Supervisor(child(tracer)))
    assert result["rc"] == -1, result  # EPERM: Yama or the seccomp profile refuses it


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
