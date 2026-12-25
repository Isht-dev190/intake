"""ADR 0010 acceptance tests for the parse sandbox, from the outside: what Docker enforces around
the running `parser` and `parse-driver` Compose services.

Needs `docker compose up -d --wait parser parse-driver`; skipped when the parser isn't running
(the in-container tests are in apps/parser/tests).
"""

import hashlib
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

# The parser container's whole environment: non-secret names only (ADR 0010). The image's base
# (python:3.12-slim) sets GPG_KEY (the public key ID its Python release was verified with),
# LANG, PYTHON_VERSION and PYTHON_SHA256; Docker sets HOSTNAME and HOME.
PARSER_ENV_ALLOWLIST = {
    "GPG_KEY",
    "HF_HUB_OFFLINE",
    "HOME",
    "HOSTNAME",
    "INTAKE_PARSER_MODELS",
    "INTAKE_PARSER_SANDBOX",
    "LANG",
    "OMP_NUM_THREADS",
    "PATH",
    "PYTHONDONTWRITEBYTECODE",
    "PYTHONUNBUFFERED",
    "PYTHON_SHA256",
    "PYTHON_VERSION",
    "TRANSFORMERS_OFFLINE",
}


def _run(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    # Fixed docker/compose arguments built in this file; no shell.
    return subprocess.run(  # noqa: S603
        ["docker", *args],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=120,
        check=check,
    )


def _container(service: str) -> dict[str, Any]:
    ids = _run("compose", "ps", "-q", service, check=False).stdout.split()
    if not ids:
        pytest.skip(f"compose service {service!r} is not running")
    info: list[dict[str, Any]] = json.loads(_run("inspect", ids[0]).stdout)
    return info[0]


@pytest.fixture(scope="module")
def parser() -> dict[str, Any]:
    return _container("parser")


@pytest.fixture(scope="module")
def driver() -> dict[str, Any]:
    return _container("parse-driver")


@pytest.fixture(scope="module", autouse=True)
def _stack_running(parser: dict[str, Any], driver: dict[str, Any]) -> None:
    """Every test here needs both services: skip the whole module, not test by test, when they
    aren't running (CI; follow-up 25). Three tests once missed the skip and failed in CI."""


def _exec_python(service: str, code: str) -> str:
    return _run("compose", "exec", "-T", service, "python", "-c", code).stdout


# The Python packages baked into the intake-api image, as (import name, source folder).
_SRC = Path(__file__).resolve().parents[3]
_IMAGE_PACKAGES = {
    "intake_api": _SRC / "apps" / "api" / "src" / "intake_api",
    "intake_schemas": _SRC / "packages" / "schemas" / "src" / "intake_schemas",
}
_SOURCE_HASHES = """
import hashlib, importlib, json, sys
from pathlib import Path
out = {}
for name in sys.argv[1:]:
    root = Path(importlib.import_module(name).__file__).parent
    for f in sorted(root.rglob("*.py")):
        key = name + "/" + f.relative_to(root).as_posix()
        out[key] = hashlib.sha256(f.read_bytes()).hexdigest()
print(json.dumps(out))
"""


def _source_hashes() -> dict[str, str]:
    out = {}
    for name, root in _IMAGE_PACKAGES.items():
        for f in sorted(root.rglob("*.py")):
            data = f.read_bytes().replace(b"\r\n", b"\n")
            out[f"{name}/{f.relative_to(root).as_posix()}"] = hashlib.sha256(data).hexdigest()
    return out


def test_the_driver_runs_the_current_source() -> None:
    """The parse driver runs from a built image, which goes stale when the source changes (a soak
    run on 2026-12-24 failed on an image from before a settings change)."""
    live: dict[str, str] = json.loads(
        _run(
            *("compose", "exec", "-T", "parse-driver", "python", "-c", _SOURCE_HASHES),
            *_IMAGE_PACKAGES,
        ).stdout
    )
    source = _source_hashes()
    stale = sorted(k for k in live.keys() | source.keys() if live.get(k) != source.get(k))
    assert not stale, (
        f"the parse-driver image is stale, rebuild: docker compose up -d --build ({stale})"
    )


def test_only_the_parser_and_its_driver_are_on_the_parse_network(
    parser: dict[str, Any], driver: dict[str, Any]
) -> None:
    networks = parser["NetworkSettings"]["Networks"]
    assert list(networks) == ["intake_parse"]
    net = json.loads(_run("network", "inspect", "intake_parse").stdout)[0]
    assert net["Internal"] is True
    members = {c["Name"] for c in net["Containers"].values()}
    assert members == {parser["Name"].lstrip("/"), driver["Name"].lstrip("/")}


def test_the_parser_runs_locked_down(parser: dict[str, Any]) -> None:
    config, host = parser["Config"], parser["HostConfig"]
    # Root holding only the three capabilities the supervisor needs to start children as their
    # own user and kill what they leave (ADR 0010, amended 2026-12-24).
    assert config["User"] == "0:0"
    assert host["ReadonlyRootfs"] is True
    assert host["CapDrop"] == ["ALL"]
    assert sorted(c.removeprefix("CAP_") for c in host["CapAdd"]) == ["KILL", "SETGID", "SETUID"]
    assert "no-new-privileges:true" in host["SecurityOpt"]
    assert host["IpcMode"] == "none"
    assert host["Privileged"] is False
    assert host["PidsLimit"] and host["Memory"] and host["NanoCpus"]
    assert not host["PortBindings"]
    mounts = [m["Destination"] for m in parser["Mounts"]]
    assert mounts == []  # no volumes or binds: only the tmpfs below
    assert set(host["Tmpfs"]) == {"/tmp"}  # noqa: S108
    assert not any("docker.sock" in str(m) for m in parser["Mounts"])


_IDENTITY = """
import json
from pathlib import Path
out = {}
for proc in Path("/proc").iterdir():
    if not proc.name.isdigit():
        continue
    try:
        cmdline = (proc / "cmdline").read_bytes().split(b"\\0")
        status = dict(l.split(":", 1) for l in (proc / "status").read_text().splitlines())
    except OSError:
        continue
    if proc.name == "1" or (b"intake_parser.supervisor" in cmdline and b"--scrub" not in cmdline):
        name = "init" if proc.name == "1" else "supervisor"
        out[name] = {k: status[k].split() for k in ("Uid", "CapEff", "CapPrm", "NoNewPrivs")}
print(json.dumps(out))
"""


def test_the_running_supervisor_holds_only_its_three_capabilities() -> None:
    """The live processes, not just the config: tini and the supervisor are root with exactly
    CAP_KILL, CAP_SETGID and CAP_SETUID (0xe0), and no way to gain more."""
    procs = json.loads(_exec_python("parser", _IDENTITY))
    assert set(procs) == {"init", "supervisor"}, procs
    for status in procs.values():
        assert status["Uid"] == ["0"] * 4
        assert status["CapEff"] == status["CapPrm"] == ["00000000000000e0"]
        assert status["NoNewPrivs"] == ["1"]


def test_the_parser_environment_is_the_committed_allowlist(parser: dict[str, Any]) -> None:
    names = {entry.split("=", 1)[0] for entry in parser["Config"]["Env"]}
    assert names <= PARSER_ENV_ALLOWLIST, names - PARSER_ENV_ALLOWLIST
    live = set(_exec_python("parser", "import os; print('\\n'.join(os.environ))").split())
    assert live <= PARSER_ENV_ALLOWLIST, live - PARSER_ENV_ALLOWLIST


# Run inside the parser: each probe prints one JSON line `[host, port, outcome]`. "refused" means
# a packet reached a host that answered, so only no route, no answer or no name count as closed.
_PROBE = """
import errno, json, socket
for host, port in {targets!r}:
    try:
        socket.create_connection((host, port), timeout=2).close()
        outcome = "OPEN"
    except socket.gaierror:
        outcome = "gaierror"
    except TimeoutError:
        outcome = "timeout"
    except ConnectionRefusedError:
        outcome = "refused"
    except OSError as exc:
        unreachable = exc.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH)
        outcome = "unreachable" if unreachable else f"other:{{type(exc).__name__}}:{{exc.errno}}"
    print(json.dumps([host, port, outcome]))
"""
CLOSED = {"timeout", "unreachable", "gaierror"}


def _probe(targets: list[tuple[str, int]]) -> list[tuple[str, int, str]]:
    out = _exec_python("parser", _PROBE.format(targets=targets))
    results = [tuple(json.loads(line)) for line in out.splitlines()]
    assert [(h, p) for h, p, _ in results] == targets, out
    return results  # type: ignore[return-value]


def _network() -> dict[str, Any]:
    result: dict[str, Any] = json.loads(_run("network", "inspect", "intake_parse").stdout)[0]
    return result


def test_the_parse_network_has_no_way_to_the_host(parser: dict[str, Any]) -> None:
    """Review 1.4, M5: an internal network's bridge still takes the IPAM gateway address on the
    Docker host, and the host answered on every port there. The bridge is now given no IPv4
    address at all, so the parser has no gateway and no route off its own subnet."""
    network = _network()
    assert network["Options"].get("com.docker.network.bridge.inhibit_ipv4") == "true", network
    assert not any(c.get("Gateway") for c in network["IPAM"]["Config"]), network["IPAM"]
    assert not parser["NetworkSettings"]["Networks"]["intake_parse"]["Gateway"]
    routes = _exec_python("parser", "print(open('/proc/net/route').read())").splitlines()[1:]
    gateways = {line.split()[2] for line in routes if line.strip()}
    assert gateways == {"00000000"}, routes  # on-link routes only: no default, no gateway


def test_the_parser_can_reach_nothing(parser: dict[str, Any]) -> None:
    """Internet, Postgres, the object store, the Docker host (its bridge address and
    host.docker.internal, on the database, object-store and Docker API ports), the LAN and the
    tailnet, by address: names don't resolve on the internal network, which is itself part of
    the point. Each probe must find no route, no answer or no name (review 1.4, M5)."""
    db = _container("db")["NetworkSettings"]["Networks"]["intake_default"]["IPAddress"]
    objects = _container("objects")["NetworkSettings"]["Networks"]["intake_default"]["IPAddress"]
    # The address the bridge held before it was given none (now a peer's or nobody's), and the
    # name Docker Desktop gives the host.
    subnet_first = _network()["IPAM"]["Config"][0]["Subnet"].split("/")[0]
    own = parser["NetworkSettings"]["Networks"]["intake_parse"]["IPAddress"]
    old_gateway = subnet_first[: subnet_first.rindex(".")] + ".1"
    # Members of the parse network (the parser itself, the driver) are not "outside": the
    # driver is the permitted peer and has its own test. Probing either would answer
    # "refused" and fail for no real reason (review 1.4, L-A).
    members = {c["IPv4Address"].split("/")[0] for c in _network()["Containers"].values()} | {own}
    hosts = [h for h in (old_gateway, "host.docker.internal") if h not in members]
    targets = [
        (db, 5432),
        (objects, 8333),
        (objects, 8888),
        *[(host, port) for host in hosts for port in (22, 5432, 8333, 2375)],
        ("host.docker.internal", 8000),
        ("1.1.1.1", 443),
        ("8.8.8.8", 53),
        ("192.168.1.1", 80),
        ("100.100.100.100", 53),  # Tailscale's resolver
    ]
    results = _probe(targets)
    print("\n".join(f"{h}:{p} {o}" for h, p, o in results))  # shown with -s or on failure
    reached = [r for r in results if r[2] not in CLOSED]
    assert not reached, reached


def test_the_parser_cannot_resolve_outside_names() -> None:
    """Docker's embedded resolver (127.0.0.11) forwards unknown names to the host's resolvers
    on ordinary networks: the classic way out of an internal one. Here it must not."""
    code = """
import socket
try:
    print("RESOLVED", socket.getaddrinfo("example.com", 443))
except socket.gaierror as exc:
    print("gaierror", exc.errno)
"""
    out = _exec_python("parser", code)
    print(out)
    assert out.startswith("gaierror"), out


def test_the_driver_is_the_parsers_only_peer_and_listens_on_nothing() -> None:
    """The one host the parser does reach, by design (ADR 0010): the driver answers, with a
    refusal, because nothing listens there."""
    assert _probe([("parse-driver", 8000)])[0][2] == "refused"


def test_the_driver_listens_on_no_port(driver: dict[str, Any]) -> None:
    code = """
listening = []
for table in ("/proc/net/tcp", "/proc/net/tcp6"):
    for line in open(table).read().splitlines()[1:]:
        fields = line.split()
        # TCP_LISTEN, except 127.0.0.11: Docker's embedded DNS resolver, which the engine puts
        # in every container on a user-defined network (not the driver's process).
        if fields[3] == "0A" and not fields[1].startswith("0B00007F:"):
            listening.append(fields[1])
print(listening)
"""
    assert (
        _run("compose", "exec", "-T", "parse-driver", "python", "-c", code).stdout.strip() == "[]"
    )
    assert not driver["HostConfig"]["PortBindings"]


def test_the_parser_answers_its_driver() -> None:
    code = (
        "import urllib.request as u; "
        "print(u.urlopen('http://parser:8080/healthz', timeout=5).read().decode())"
    )
    assert json.loads(_exec_python("parse-driver", code)) == {"status": "ok"}


def test_the_parser_has_no_ipv6(parser: dict[str, Any]) -> None:
    """Review 1.4, L-E: IPv6 off today; a daemon default could turn it on and add a route."""
    lines = _exec_python("parser", "print(open('/proc/net/if_inet6').read())").splitlines()
    interfaces = {line.split()[-1] for line in lines if line.strip()}
    assert interfaces <= {"lo"}, lines


def test_a_post_from_the_parsers_own_address_is_refused(parser: dict[str, Any]) -> None:
    """Review 1.4, M-B: a child reaching its supervisor through the container's own network
    address (not only loopback) gets 403."""
    own = parser["NetworkSettings"]["Networks"]["intake_parse"]["IPAddress"]
    code = f"""
import http.client
for host in ("127.0.0.1", "{own}"):
    conn = http.client.HTTPConnection(host, 8080, timeout=5)
    conn.request("POST", "/parse", body=b"%PDF", headers={{"content-type": "application/pdf"}})
    print(host, conn.getresponse().status)
"""
    out = _exec_python("parser", code).split()
    assert out == ["127.0.0.1", "403", own, "403"], out


_SUPERVISOR_ARGV = r"""
import json, pathlib
found = []
for cmd in pathlib.Path("/proc").glob("[0-9]*/cmdline"):
    try:
        argv = cmd.read_bytes().split(b"\0")
    except OSError:
        continue
    if b"intake_parser.supervisor" in argv:
        found.append([a.decode() for a in argv if a])
print(json.dumps(found))
"""


def test_the_supervisor_runs_isolated_from_its_working_directory(parser: dict[str, Any]) -> None:
    """The supervisor is root and its working directory, /tmp, is writable by children: with -I,
    /tmp is never on its import path, so a file a child leaves there can't run as root."""
    running = json.loads(_exec_python("parser", _SUPERVISOR_ARGV))
    assert running, "no supervisor process found"
    for argv in running:
        assert "-I" in argv, argv


_KILL_SUPERVISOR = r"""
import os, pathlib, signal
for cmd in pathlib.Path("/proc").glob("[0-9]*/cmdline"):
    try:
        argv = cmd.read_bytes().split(b"\0")
    except OSError:
        continue
    if b"intake_parser.supervisor" in argv and b"--scrub" not in argv:
        os.kill(int(cmd.parent.name), signal.SIGKILL)
"""


def _parser_state(container_id: str) -> tuple[int, bool, str]:
    """RestartCount, whether it runs, and when it last started."""
    out = _run(
        "inspect",
        "--format",
        "{{.RestartCount}} {{.State.Running}} {{.State.StartedAt}}",
        container_id,
    ).stdout.split()
    return int(out[0]), out[1] == "true", out[2]


def _wait_until_answering(container_id: str, restarts: int, timeout_s: float = 90.0) -> str:
    """Wait for the parser's `restarts`-th restart and its /healthz answering the driver;
    returns when it started."""
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        count, running, started = _parser_state(container_id)
        if count >= restarts and running:
            probe = _run(
                "compose",
                "exec",
                "-T",
                "parse-driver",
                "python",
                "-c",
                "import urllib.request as u; u.urlopen('http://parser:8080/healthz', timeout=2)",
                check=False,
            )
            if probe.returncode == 0:
                return started
        time.sleep(0.5)
    raise AssertionError(f"the parser did not come back: {_parser_state(container_id)}")


def test_a_recycled_parser_comes_back_even_after_an_exit_in_its_first_10_s(
    parser: dict[str, Any],
) -> None:
    """Follow-up 7: recycling is the supervisor exiting (after INTAKE_PARSER_RECYCLE_AFTER
    documents, or when cleanup fails), and Compose's `restart: unless-stopped` must bring the
    container back, also when it exits again within 10 s of starting (Docker's restart backoff
    then grows, from 100 ms). The supervisor is killed from inside, as its own exit would end
    it: a `docker kill` would count as a manual stop, which the policy never restarts. Runs last
    in this module; a parse in flight on the dev stack at that moment gets a 5xx and retries."""
    container = parser["Id"]
    before, running, _ = _parser_state(container)
    assert running
    killed = time.monotonic()
    _run("compose", "exec", "-T", "parser", "python", "-c", _KILL_SUPERVISOR, check=False)
    first = _wait_until_answering(container, before + 1)
    # Again at once. The restarted container started after the first kill, so it has run for
    # less than this, inside its first 10 s.
    assert time.monotonic() - killed < 10
    _run("compose", "exec", "-T", "parser", "python", "-c", _KILL_SUPERVISOR, check=False)
    second = _wait_until_answering(container, before + 2)
    assert second != first
    count, running, _ = _parser_state(container)
    assert (count, running) == (before + 2, True)
