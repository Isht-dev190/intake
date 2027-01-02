"""Checks between compose.yaml and the code it configures, read as files: no database. One
check also reads `docker compose config` (no container started; skipped without Docker). The
checks against the running containers are in test_parse_sandbox.py, and the deliver service's
reach is probed by scripts/probe_deliver_network.py."""

import ast
import json
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from intake_api.devsetup import DELIVER_WORKER_FILES

REPO = Path(__file__).resolve().parents[3]
COMPOSE = (REPO / "compose.yaml").read_text(encoding="utf-8")
SUPERVISOR = REPO / "apps" / "parser" / "src" / "intake_parser" / "supervisor.py"


def _service(name: str) -> str:
    """The text of one top-level service block in compose.yaml."""
    match = re.search(rf"^  {re.escape(name)}:\n((?:    .*\n|\s*\n)+)", COMPOSE, re.MULTILINE)
    assert match is not None, name
    return match.group(1)


def _supervisor_constant(name: str) -> object:
    tree = ast.parse(SUPERVISOR.read_text(encoding="utf-8"))
    for node in tree.body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == name
            and node.value is not None
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found in {SUPERVISOR}")


def test_the_parser_healthcheck_is_the_command_its_cleanup_spares() -> None:
    """Follow-up 33: the supervisor's cleanup leaves Docker's healthcheck running only when its
    command line is exactly HEALTHCHECK_ARGV; a changed healthcheck would be killed again."""
    line = re.search(r"^      test: (\[.*\])$", _service("parser"), re.MULTILINE)
    assert line is not None
    test = json.loads(line.group(1))
    assert test[0] == "CMD"
    assert tuple(test[1:]) == _supervisor_constant("HEALTHCHECK_ARGV")


def test_the_parser_healthcheck_runs_isolated_and_is_spared_only_for_its_timeout() -> None:
    """Review of 2026-12-25 (High): the healthcheck runs as root in /tmp, which children write, so
    it must be `python -I` (no current directory on sys.path, no PYTHON* variables). The cleanup
    spares it for at most HEALTHCHECK_TIMEOUT_S, which must be the Compose timeout."""
    argv = _supervisor_constant("HEALTHCHECK_ARGV")
    assert isinstance(argv, tuple)
    assert argv[:4] == ("python", "-I", "-B", "-c")
    timeout = re.search(r"^      timeout: (\d+)s$", _service("parser"), re.MULTILINE)
    assert timeout is not None
    assert float(timeout.group(1)) == _supervisor_constant("HEALTHCHECK_TIMEOUT_S")


def test_the_parser_image_is_labelled_with_its_commit() -> None:
    """Follow-up 44: compose.yaml passes the commit as a build argument, and the parser image's
    runtime stage turns it into the OCI revision label."""
    assert "GIT_REVISION: ${INTAKE_GIT_REVISION:-unknown}" in _service("parser")
    dockerfile = (REPO / "apps" / "parser" / "Dockerfile").read_text(encoding="utf-8")
    runtime = dockerfile.split("FROM base AS runtime", 1)[1].split("\nFROM ", 1)[0]
    assert "ARG GIT_REVISION=unknown" in runtime
    assert "LABEL org.opencontainers.image.revision=$GIT_REVISION" in runtime


# -- the deliver service's networks (follow-up 78) ---------------------------------------------


def _services(compose: str) -> dict[str, str]:
    """Each top-level service's block, by name."""
    body = compose.split("\nservices:\n", 1)[1].split("\nnetworks:\n", 1)[0]
    blocks = re.split(r"^  ([a-z][a-z0-9-]*):\n", body, flags=re.MULTILINE)[1:]
    return dict(zip(blocks[::2], blocks[1::2], strict=True))


def _members(compose: str) -> dict[str, set[str]]:
    """network -> the services on it. A service with no `networks:` line is on `default`, and one
    sharing another's namespace (`network_mode: "service:x"`) is where x is."""
    services = _services(compose)
    joined: dict[str, list[str]] = {}
    shared: dict[str, str] = {}
    for name, block in services.items():
        if mode := re.search(r'^    network_mode: "service:([a-z0-9-]+)"$', block, re.MULTILINE):
            shared[name] = mode.group(1)
            continue
        line = re.search(r"^    networks: \[(.*)\]$", block, re.MULTILINE)
        assert line is not None or "\n    networks:" not in block, f"{name}: networks not a list"
        joined[name] = [n.strip() for n in line.group(1).split(",")] if line else ["default"]
    for name, owner in shared.items():
        joined[name] = joined[owner]
    members: dict[str, set[str]] = {}
    for name, networks in joined.items():
        for network in networks:
            members.setdefault(network, set()).add(name)
    return members


def _check_deliver_networks(compose: str) -> None:
    members = _members(compose)
    assert set(members) == set(EXPECTED_MEMBERS)
    # The parse sandbox's network keeps its two members (ADR 0010).
    assert members["parse"] == EXPECTED_MEMBERS["parse"]
    # The database: `default` for the parse driver and the pollers, `deliver-db` for deliver.
    assert {n for n, held in members.items() if "db" in held} == {"default", "deliver-db"}
    # The database link: the database and the deliver service's two processes, nothing else.
    assert members["deliver-db"] == {"db", "deliver", "sheets-exporter"}
    # The way out: the deliver service's two processes only, so neither reaches another service.
    assert members["deliver-egress"] == {"deliver", "sheets-exporter"}
    for network in ("default", "parse"):
        assert not members[network] & {"deliver", "sheets-exporter"}, network
    networks = compose.split("\nnetworks:\n", 1)[1].split("\nvolumes:\n", 1)[0]
    db_link = re.search(r"^  deliver-db:\n((?:    .*\n|  #.*\n)+)", networks, re.MULTILINE)
    assert db_link is not None
    assert "    internal: true\n" in db_link.group(1)
    assert 'com.docker.network.bridge.inhibit_ipv4: "true"' in db_link.group(1)
    assert "\n  deliver-egress: {}\n" in networks  # an ordinary bridge: not internal


def test_the_deliver_service_is_on_its_own_two_networks_only() -> None:
    _check_deliver_networks(COMPOSE)


# Every network and its members, all profiles on (follow-up 78; ADR 0010 for `parse`).
EXPECTED_MEMBERS = {
    "default": {"db", "objects", "s3", "parse-driver", "drive-poller", "imap-poller"},
    "parse": {"parser", "parse-driver"},
    "deliver-db": {"db", "deliver", "sheets-exporter"},
    "deliver-egress": {"deliver", "sheets-exporter"},
}


def _resolved_config() -> dict[str, Any]:
    """compose.yaml as Docker Compose reads it, every profile on. `--no-env-resolution`: the env
    files are not read, so no password enters the output, and no infra/local file is needed."""
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed")
    profiles = ("deliver", "sheets", "drive", "imap")
    args = ["docker", "compose", *(a for p in profiles for a in ("--profile", p))]
    found = subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [*args, "config", "--no-env-resolution", "--format", "json"],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if found.returncode != 0 and "docker daemon" in found.stderr.lower():
        pytest.skip("docker is not answering")
    assert found.returncode == 0, found.stderr[-500:]
    config: dict[str, Any] = json.loads(found.stdout)
    return config


def test_compose_resolves_the_networks_and_members_exactly_as_designed() -> None:
    """The same layout read by Compose itself, not by this file's text parser."""
    config = _resolved_config()
    joined: dict[str, set[str]] = {}
    for name, service in config["services"].items():
        mode = service.get("network_mode")
        if mode is not None:
            assert mode == "service:objects", name  # s3 alone shares a namespace
            continue
        joined[name] = set(service.get("networks") or {"default": None})
    joined["s3"] = joined["objects"]
    members: dict[str, set[str]] = {}
    for name, networks in joined.items():
        for network in networks:
            members.setdefault(network, set()).add(name)
    assert members == EXPECTED_MEMBERS
    assert joined["db"] == {"default", "deliver-db"}
    flags = {
        name: (bool(net.get("internal")), (net.get("driver_opts") or {}))
        for name, net in config["networks"].items()
    }
    inhibit = {"com.docker.network.bridge.inhibit_ipv4": "true"}
    assert flags == {
        "default": (False, {}),
        "parse": (True, inhibit),
        "deliver-db": (True, inhibit),
        "deliver-egress": (False, {}),
    }


def _widened(service: str, old: str, new: str) -> str:
    """compose.yaml with `old` replaced by `new` in one service's block only."""
    block = _service(service)
    assert block.count(old) == 1, (service, old)
    return COMPOSE.replace(block, block.replace(old, new), 1)


@pytest.mark.parametrize(
    "widened",
    [
        # deliver back on the default network, beside the object store and the parse driver
        lambda: _widened("deliver", "networks: [deliver-db,", "networks: [default, deliver-db,"),
        # the Sheets exporter on the parse network
        lambda: _widened("sheets-exporter", "deliver-egress]", "deliver-egress, parse]"),
        # another service joining the egress network
        lambda: _widened(
            "parse-driver",
            "networks: [default, parse]",
            "networks: [default, parse, deliver-egress]",
        ),
        # the database link given a route out
        lambda: COMPOSE.replace("  deliver-db:\n    internal: true\n", "  deliver-db:\n", 1),
    ],
    ids=["deliver-on-default", "sheets-on-parse", "driver-on-egress", "db-link-not-internal"],
)
def test_the_deliver_network_check_refuses_a_wider_layout(widened: Callable[[], str]) -> None:
    compose = widened()
    assert compose != COMPOSE
    with pytest.raises(AssertionError):
        _check_deliver_networks(compose)


def test_the_deliver_service_holds_only_its_database_password() -> None:
    """Behind its profile, as the `deliver` role, with one read-only file: no object-store keys,
    no OAuth client file, no loopback switch (a container's loopback is itself)."""
    block = _service("deliver")
    assert "    profiles: [deliver]\n" in block  # a plain `docker compose up` leaves it out
    assert 'command: ["intake-worker", "deliver"]' in block
    assert "postgresql+psycopg://deliver@db:5432/intake" in block
    sources = re.findall(r"^        source: (\S+)$", block, re.MULTILINE)
    assert sources == [f"./infra/local/credentials/deliver/{n}" for n in DELIVER_WORKER_FILES]
    assert "        read_only: true\n        bind:\n          create_host_path: false\n" in block
    assert "INTAKE_S3" not in block and "INTAKE_WEBHOOK" not in block
    assert "google_oauth_client" not in block
    assert "    read_only: true\n" in block and "    cap_drop: [ALL]\n" in block
    assert "docker.sock" not in COMPOSE
