"""ADR 0010 acceptance tests for the parse sandbox, from the outside: what Docker enforces around
the running `parser` and `parse-driver` Compose services.

Needs `docker compose up -d --wait parser parse-driver`; skipped when the parser isn't running
(the in-container tests are in apps/parser/tests).
"""

import json
import subprocess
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


def _exec_python(service: str, code: str) -> str:
    return _run("compose", "exec", "-T", service, "python", "-c", code).stdout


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
    assert config["User"] == "10001:10001"
    assert host["ReadonlyRootfs"] is True
    assert host["CapDrop"] == ["ALL"] and not host["CapAdd"]
    assert "no-new-privileges:true" in host["SecurityOpt"]
    assert host["IpcMode"] == "none"
    assert host["Privileged"] is False
    assert host["PidsLimit"] and host["Memory"] and host["NanoCpus"]
    assert not host["PortBindings"]
    mounts = [m["Destination"] for m in parser["Mounts"]]
    assert mounts == []  # no volumes or binds: only the tmpfs below
    assert set(host["Tmpfs"]) == {"/tmp"}  # noqa: S108
    assert not any("docker.sock" in str(m) for m in parser["Mounts"])


def test_the_parser_environment_is_the_committed_allowlist(parser: dict[str, Any]) -> None:
    names = {entry.split("=", 1)[0] for entry in parser["Config"]["Env"]}
    assert names <= PARSER_ENV_ALLOWLIST, names - PARSER_ENV_ALLOWLIST
    live = set(_exec_python("parser", "import os; print('\\n'.join(os.environ))").split())
    assert live <= PARSER_ENV_ALLOWLIST, live - PARSER_ENV_ALLOWLIST


def test_the_parser_can_reach_nothing(parser: dict[str, Any]) -> None:
    """Internet, Postgres, the object store, the host, the LAN and the tailnet, by address (the
    names don't resolve on the internal network, which is itself part of the point)."""
    db = _container("db")["NetworkSettings"]["Networks"]["intake_default"]["IPAddress"]
    objects = _container("objects")["NetworkSettings"]["Networks"]["intake_default"]["IPAddress"]
    gateway = parser["NetworkSettings"]["Networks"]["intake_parse"]["Gateway"]
    targets = [
        (db, 5432),
        (objects, 8333),
        (objects, 8888),
        (gateway, 22),  # the Docker host side of the network
        ("host.docker.internal", 8000),
        ("1.1.1.1", 443),
        ("8.8.8.8", 53),
        ("192.168.1.1", 80),
        ("100.100.100.100", 53),  # Tailscale's resolver
        ("parse-driver", 8000),  # the driver listens on nothing
    ]
    code = f"""
import socket
for host, port in {targets!r}:
    try:
        socket.create_connection((host, port), timeout=2).close()
        print("OPEN", host, port)
    except OSError as exc:
        print("closed", host, port, type(exc).__name__)
"""
    out = _exec_python("parser", code)
    assert "OPEN" not in out, out
    assert out.count("closed") == len(targets)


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
