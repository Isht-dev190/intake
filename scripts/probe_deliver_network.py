"""Deliver network probe (follow-up 78; runbook docs/runbooks/workers.md "Deliver worker network
egress").

Starts compose.yaml's `db`, `objects`, `s3`, `parser`, `parse-driver` and `deliver` services in a
project of its own (`intake-deliver-netprobe`, never the dev stack's `intake`), with an override
that removes the published ports and replaces the parse driver's and the deliver worker's
commands with a sleep, so neither logs in anywhere. From inside the `deliver` container it then
opens TCP connections and looks up names, and writes one recorded run,
`docs/runs/deliver-network-<ts>-<hex>.json`. Everything it started is removed (`down -v`), pass
or fail. Standard library only, so the CI `ci-scripts` job tests it without installing anything.

    python scripts/probe_deliver_network.py           # repo root, Docker running

Needs: the images `intake-api:dev` and `intake-parser:dev` already built (the probe never builds:
a build would retag the dev stack's images), and `uv run intake-dev credentials` done once
(compose.yaml's binds refuse a missing file; the probe itself reads none of them).

It only probes: a TCP connect that is closed at once, no byte sent, and name lookups. No document,
credential or request body leaves the container.

Checks (pass or fail):
- the started containers sit on the networks compose.yaml declares (deliver on `deliver-db` and
  `deliver-egress` only; `deliver-db` holding db and deliver; `deliver-egress` deliver alone);
- `db:5432` connects;
- `objects`, `s3`, `parser` and `parse-driver` don't resolve;
- the db's, object store's and parse driver's `default`-network addresses and the parser's and
  driver's `parse`-network addresses don't connect (time out or unreachable; refused counts as
  reached);
- exactly one default route, on deliver's `deliver-egress` interface;
- a public address (1.1.1.1:443) connects and a public name resolves (the egress it needs).

Facts (recorded as found, never a pass or a fail): what deliver reaches outside Compose with no
credential: `host.docker.internal` (Docker Desktop's name for the host) and the egress network's
gateway on the native API's port 8000, the web app's 3000, and the dev stack's published 5432 and
8333; and, with `--ollama-url` or `INTAKE_OLLAMA_URL`, the Ollama address (its class only:
tailnet, loopback, private or other; the address is never recorded).

Exit codes: 0 every check passed, 1 a check failed, 2 refused (nothing started), 3 incomplete
(the stack did not start; a record is written with the error).
"""

from __future__ import annotations

import argparse
import importlib.util
import ipaddress
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any, Final

REPO_ROOT: Final = Path(__file__).resolve().parents[1]
RUNS_DIR: Final = REPO_ROOT / "docs" / "runs"
COMPOSE_FILE: Final = REPO_ROOT / "compose.yaml"
TREE_STATE: Final = REPO_ROOT / "evals" / "src" / "intake_evals" / "tree_state.py"

RECORD_FORMAT: Final = "deliver-network-v1"
RUN_PREFIX: Final = "deliver-network-"
PROJECT: Final = "intake-deliver-netprobe"
DEV_PROJECT: Final = "intake"
IMAGES: Final = ("intake-api:dev", "intake-parser:dev")
SERVICES: Final = ("db", "objects", "s3", "parser", "parse-driver", "deliver")
CONNECT_TIMEOUT_S: Final = 3.0
TAILNET_V4: Final = ipaddress.IPv4Network("100.64.0.0/10")
ANY_V4: Final = "0.0.0.0"  # noqa: S104 (a route's destination, not a bind)
NOT_CONNECTED: Final = frozenset({"timeout", "unreachable"})
# Host ports looked at from deliver: the native API, the web app, and the dev stack's published
# database and object store (compose.yaml binds those to the host's 127.0.0.1).
HOST_PORTS: Final = {"api": 8000, "web": 3000, "db": 5432, "s3": 8333}

PASS, FAIL = "pass", "fail"

# Both sleepers hold no connection: the parse driver is there only so its name and addresses
# exist; deliver runs the probe code below with `exec`.
SLEEP: Final = ["python", "-I", "-c", "import time; time.sleep(3600)"]
OVERRIDE: Final = f"""\
# Written by scripts/probe_deliver_network.py; removed after the run.
services:
  db:
    ports: !reset []
  objects:
    ports: !reset []
  parse-driver:
    command: {json.dumps(SLEEP)}
    restart: "no"
  deliver:
    command: {json.dumps(SLEEP)}
    restart: "no"
"""

# Runs inside the deliver container (`python -I -c`), with a JSON plan as its one argument.
# Prints one JSON object; it sends no byte on any connection it opens.
PROBE_CODE: Final = r"""
import errno, fcntl, json, socket, struct, sys
plan = json.loads(sys.argv[1])
t = plan["timeout"]
def tcp(host, port):
    try:
        infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    except socket.gaierror:
        return "no_name"
    fam, typ, proto, _, addr = infos[0]
    s = socket.socket(fam, typ, proto)
    s.settimeout(t)
    try:
        s.connect(addr)
        return "connected"
    except ConnectionRefusedError:
        return "refused"
    except TimeoutError:
        return "timeout"
    except OSError as e:
        if e.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH):
            return "unreachable"
        return "error:" + errno.errorcode.get(e.errno or 0, "unknown")
    finally:
        s.close()
def resolves(name):
    try:
        return sorted({i[4][0] for i in socket.getaddrinfo(name, None, socket.AF_INET)})
    except socket.gaierror:
        return []
def hexip(h):
    return socket.inet_ntoa(struct.pack("<L", int(h, 16)))
routes = []
with open("/proc/net/route") as f:
    for line in f.read().splitlines()[1:]:
        p = line.split()
        routes.append(
            {"iface": p[0], "dest": hexip(p[1]), "gateway": hexip(p[2]), "mask": hexip(p[7])}
        )
addrs = {}
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
for _, name in socket.if_nameindex():
    try:
        raw = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", name[:15].encode()))
        addrs[name] = socket.inet_ntoa(raw[20:24])
    except OSError:
        pass
s.close()
gateway = next((r["gateway"] for r in routes if r["dest"] == "0.0.0.0"), None)
tcp_results = {k: tcp(h, p) for k, h, p in plan["tcp"]}
for k, p in plan["gateway_ports"]:
    tcp_results[k] = tcp(gateway, p) if gateway else "no_gateway"
print(json.dumps({
    "tcp": tcp_results,
    "names": {n: resolves(n) for n in plan["names"]},
    "routes": routes,
    "addrs": addrs,
}))
"""


class Refused(Exception):
    """A state the probe will not start anything in."""


class SetupError(Exception):
    """The stack did not start, or an observation could not be made."""


Runner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


def run_docker(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    # Fixed arguments built in this file; no shell.
    return subprocess.run(
        ["docker", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )


def _tree_state() -> ModuleType:
    """The recorders' shared `intake_evals.tree_state`, loaded by path (standard library only)."""
    module = sys.modules.get("intake_evals.tree_state")
    if module is None:
        spec = importlib.util.spec_from_file_location("intake_evals_tree_state", TREE_STATE)
        if spec is None or spec.loader is None:  # pragma: no cover - the file is in the repo
            raise ImportError(f"cannot load {TREE_STATE.name}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


tree_state = _tree_state()


def git_snapshot() -> tuple[str, bool, dict[str, Any]]:
    """(short SHA, old dirty flag, `tree_state` block), as the other recorders write them."""
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown", True, tree_state.unknown()
    tree = tree_state.working_tree(REPO_ROOT)
    return sha or "unknown", tree_state.legacy_dirty(tree), tree


def new_run_id(started: datetime) -> str:
    stamp = f"{started:%Y%m%d-%H%M%S}-{started.microsecond // 1000:03d}"
    return f"{RUN_PREFIX}{stamp}-{secrets.token_hex(2)}"


def address_class(host: str) -> str:
    """What the record says about an address: never the address itself."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "name"
    if ip.is_loopback:
        return "loopback"
    if isinstance(ip, ipaddress.IPv4Address) and ip in TAILNET_V4:
        return "tailnet"
    if ip.is_private:
        return "private"
    return "other"


def ollama_target(url: str | None) -> tuple[str, int] | None:
    if not url:
        return None
    parts = urllib.parse.urlsplit(url)
    if not parts.hostname:
        return None
    return parts.hostname, parts.port or 11434


def compose_args(override: Path, *rest: str) -> list[str]:
    base = ["compose", "-p", PROJECT, "-f", str(COMPOSE_FILE), "-f", str(override)]
    return [*base, "--profile", "deliver", *rest]


def plan_for(
    addresses: Mapping[str, Mapping[str, str]], ollama: tuple[str, int] | None
) -> dict[str, Any]:
    """The probe plan: the targets deliver must reach, must not reach, and the facts."""
    tcp: list[list[Any]] = [["db:5432", "db", 5432], ["internet:1.1.1.1:443", "1.1.1.1", 443]]
    blocked = (
        ("db", "default", 5432),
        ("objects", "default", 8333),
        ("parse-driver", "default", 8080),
        ("parser", "parse", 8080),
        ("parse-driver", "parse", 8080),
    )
    for service, network, port in blocked:
        ip = addresses.get(service, {}).get(network)
        if ip:
            tcp.append([f"blocked:{service}@{network}:{port}", ip, port])
    for label, port in HOST_PORTS.items():
        tcp.append([f"fact:host.docker.internal:{label}", "host.docker.internal", port])
    if ollama is not None:
        tcp.append(["fact:ollama", ollama[0], ollama[1]])
    return {
        "timeout": CONNECT_TIMEOUT_S,
        "tcp": tcp,
        "gateway_ports": [[f"fact:egress-gateway:{k}", p] for k, p in HOST_PORTS.items()],
        "names": ["objects", "s3", "parser", "parse-driver", "example.com", "host.docker.internal"],
    }


def _check(name: str, ok: bool, detail: Any) -> dict[str, Any]:
    return {"name": name, "result": PASS if ok else FAIL, "detail": detail}


def evaluate(
    observed: Mapping[str, Any],
    networks: Mapping[str, Sequence[str]],
    addresses: Mapping[str, Mapping[str, str]],
    ollama_class: str | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """(checks, facts) from the probe's output and the containers' networks (service -> its
    networks, project prefix removed; service -> network -> IPv4)."""
    tcp: Mapping[str, str] = observed["tcp"]
    names: Mapping[str, list[str]] = observed["names"]
    members: dict[str, list[str]] = {}
    for service, joined in networks.items():
        for network in joined:
            members.setdefault(network, []).append(service)
    checks = [
        _check(
            "deliver is on deliver-db and deliver-egress only",
            sorted(networks.get("deliver", [])) == ["deliver-db", "deliver-egress"],
            sorted(networks.get("deliver", [])),
        ),
        _check(
            "deliver-db holds db and deliver only",
            sorted(members.get("deliver-db", [])) == ["db", "deliver"],
            sorted(members.get("deliver-db", [])),
        ),
        _check(
            "deliver-egress holds deliver only",
            sorted(members.get("deliver-egress", [])) == ["deliver"],
            sorted(members.get("deliver-egress", [])),
        ),
        _check("db:5432 connects", tcp.get("db:5432") == "connected", tcp.get("db:5432")),
    ]
    for name in ("objects", "s3", "parser", "parse-driver"):
        found = names.get(name)
        checks.append(
            _check(f"{name} does not resolve", found == [], "no name" if not found else "resolves")
        )
    blocked = {k: v for k, v in tcp.items() if k.startswith("blocked:")}
    checks.append(
        _check(
            "other services' default- and parse-network addresses don't connect",
            len(blocked) == 5 and all(v in NOT_CONNECTED for v in blocked.values()),
            {k.removeprefix("blocked:"): v for k, v in sorted(blocked.items())},
        )
    )
    defaults = [r for r in observed["routes"] if r["dest"] == ANY_V4 and r["mask"] == ANY_V4]
    egress_ip = addresses.get("deliver", {}).get("deliver-egress")
    iface_ip = observed["addrs"].get(defaults[0]["iface"]) if len(defaults) == 1 else None
    checks.append(
        _check(
            "exactly one default route, via deliver-egress",
            len(defaults) == 1 and egress_ip is not None and iface_ip == egress_ip,
            {
                "default_routes": len(defaults),
                "on_deliver_egress": egress_ip is not None and iface_ip == egress_ip,
            },
        )
    )
    internet = tcp.get("internet:1.1.1.1:443")
    checks.append(
        _check(
            "internet egress: 1.1.1.1:443 connects and example.com resolves",
            internet == "connected" and bool(names.get("example.com")),
            {
                "1.1.1.1:443": internet,
                "example.com": "resolves" if names.get("example.com") else "no name",
            },
        )
    )
    hdi = names.get("host.docker.internal") or []
    facts: dict[str, Any] = {
        "note": "reached at the network level with no credential; nothing was sent, so what "
        "answers was not looked at. 'refused' means the host answered with no listener there.",
        "host.docker.internal": {
            "resolves": bool(hdi),
            "address_class": address_class(hdi[0]) if hdi else None,
            **{label: tcp.get(f"fact:host.docker.internal:{label}") for label in HOST_PORTS},
        },
        "egress_gateway": {label: tcp.get(f"fact:egress-gateway:{label}") for label in HOST_PORTS},
        "ports": {f"{label}": port for label, port in HOST_PORTS.items()},
        "ollama": (
            {
                "address_class": ollama_class,
                "tcp": tcp.get("fact:ollama"),
                "address_recorded": False,
            }
            if ollama_class is not None
            else "not probed (no --ollama-url or INTAKE_OLLAMA_URL)"
        ),
    }
    return checks, facts


def _inspect_networks(
    docker: Runner, override: Path
) -> tuple[dict[str, list[str]], dict[str, dict[str, str]]]:
    networks: dict[str, list[str]] = {}
    addresses: dict[str, dict[str, str]] = {}
    prefix = f"{PROJECT}_"
    for service in SERVICES:
        ids = docker(compose_args(override, "ps", "-q", service)).stdout.split()
        if not ids:
            if service == "s3":  # shares the objects namespace: no networks of its own
                continue
            raise SetupError(f"service {service} is not running")
        info = json.loads(docker(["inspect", ids[0]]).stdout)[0]
        joined = info["NetworkSettings"]["Networks"] or {}
        if service == "s3":
            continue
        networks[service] = sorted(n.removeprefix(prefix) for n in joined)
        addresses[service] = {
            n.removeprefix(prefix): v.get("IPAddress", "") for n, v in joined.items()
        }
    return networks, addresses


def _image_revision(docker: Runner, image: str) -> str | None:
    found = docker(
        [
            "image",
            "inspect",
            "--format",
            '{{index .Config.Labels "org.opencontainers.image.revision"}}',
            image,
        ]
    )
    return found.stdout.strip() or None if found.returncode == 0 else None


LIMITS: Final = (
    "One Docker host, as found; Docker Desktop and a Linux host differ (host.docker.internal, "
    "the gateway's reach to host ports).",
    "The parse driver and the deliver worker ran a sleep, not their workers: the networks are "
    "compose.yaml's, the processes are not.",
    "TCP connects only: whether a reachable port answers a request was not tried.",
    "The Ollama address, when probed, is recorded by class only.",
)


def build_record(
    *,
    run_id: str,
    started: datetime,
    git: tuple[str, bool, Mapping[str, Any]],
    docker_info: Mapping[str, Any],
    checks: list[dict[str, Any]],
    facts: dict[str, Any] | None,
    setup_error: str | None,
    teardown: Mapping[str, Any],
) -> dict[str, Any]:
    if setup_error is not None:
        overall = "incomplete"
    else:
        overall = PASS if checks and all(c["result"] == PASS for c in checks) else FAIL
    return {
        "record_format": RECORD_FORMAT,
        "run_id": run_id,
        "date": started.isoformat(),
        "git_sha": git[0],
        "working_tree_dirty": git[1],
        "working_tree": dict(git[2]),
        "purpose": "follow-up 78: what the deliver service's Compose networks let it reach; "
        "probes only, no data sent",
        "compose_project": PROJECT,
        "docker": dict(docker_info),
        "checks": checks,
        "facts": facts,
        "setup_error": setup_error,
        "teardown": dict(teardown),
        "overall": overall,
        "limits": list(LIMITS),
    }


def write_record(record: Mapping[str, Any], out_dir: Path, secret_texts: Sequence[str]) -> Path:
    text = json.dumps(record, indent=2, ensure_ascii=True) + "\n"
    for secret in secret_texts:
        if secret and secret in text:
            raise Refused("the record would contain an address it must not; not written")
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{record['run_id']}.json"
    with path.open("x", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    return path


def _preflight(docker: Runner, project: str) -> None:
    if project == DEV_PROJECT:
        raise Refused("the dev stack's project is never used")
    if docker(["version", "--format", "{{.Server.Version}}"]).returncode != 0:
        raise Refused("docker is not answering")
    for image in IMAGES:
        if docker(["image", "inspect", image]).returncode != 0:
            raise Refused(f"image {image} is not built (the probe never builds)")
    left = docker(["ps", "-a", "-q", "--filter", f"label=com.docker.compose.project={project}"])
    if left.stdout.strip():
        raise Refused(f"project {project} already has containers; remove them first")


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    p.add_argument(
        "--ollama-url", help="default: INTAKE_OLLAMA_URL (its address is never recorded)"
    )
    p.add_argument("--out-dir", type=Path, default=RUNS_DIR)
    return p


def main(
    argv: Sequence[str] | None = None,
    *,
    docker: Runner = run_docker,
    git: Callable[[], tuple[str, bool, dict[str, Any]]] = git_snapshot,
) -> int:
    args = _parser().parse_args(argv)
    try:
        if shutil.which("docker") is None and docker is run_docker:
            raise Refused("docker is not installed")
        _preflight(docker, PROJECT)
        found = git()
        if found[0] == "unknown":
            raise Refused("git could not name the commit: a recorded run must carry its SHA")
    except Refused as exc:
        print(f"deliver network probe: refused: {exc}", file=sys.stderr)
        return 2

    ollama = ollama_target(args.ollama_url or os.environ.get("INTAKE_OLLAMA_URL"))
    started = datetime.now(UTC)
    run_id = new_run_id(started)
    docker_info = {
        "server": docker(
            ["version", "--format", "{{.Server.Version}} {{.Server.Os}}/{{.Server.Arch}}"]
        ).stdout.strip(),
        "operating_system": docker(["info", "--format", "{{.OperatingSystem}}"]).stdout.strip(),
        "images": {image: {"revision": _image_revision(docker, image)} for image in IMAGES},
    }
    checks: list[dict[str, Any]] = []
    facts: dict[str, Any] | None = None
    setup_error: str | None = None
    teardown: dict[str, Any] = {}
    workdir = Path(tempfile.mkdtemp(prefix="deliver-netprobe-"))
    override = workdir / "override.yaml"
    override.write_text(OVERRIDE, encoding="utf-8", newline="\n")
    try:
        up = docker(
            compose_args(
                override, "up", "-d", "--no-build", "--wait", "--wait-timeout", "420", *SERVICES
            )
        )
        if up.returncode != 0:
            lines = up.stderr.strip().splitlines()
            raise SetupError("compose up failed" + (f": {lines[-1][:300]}" if lines else ""))
        networks, addresses = _inspect_networks(docker, override)
        plan = plan_for(addresses, ollama)
        probe = docker(
            compose_args(
                override,
                "exec",
                "-T",
                "deliver",
                "python",
                "-I",
                "-c",
                PROBE_CODE,
                json.dumps(plan),
            )
        )
        if probe.returncode != 0:
            raise SetupError("the probe did not run in the deliver container")
        observed = json.loads(probe.stdout)
        checks, facts = evaluate(
            observed, networks, addresses, address_class(ollama[0]) if ollama else None
        )
    except (SetupError, json.JSONDecodeError, KeyError, IndexError) as exc:
        setup_error = f"{type(exc).__name__}: {exc}"[:400]
    finally:
        down = docker(compose_args(override, "down", "-v", "--remove-orphans", "--timeout", "5"))
        left = docker(["ps", "-a", "-q", "--filter", f"label=com.docker.compose.project={PROJECT}"])
        teardown = {"down_ok": down.returncode == 0, "containers_left": len(left.stdout.split())}
        shutil.rmtree(workdir, ignore_errors=True)

    record = build_record(
        run_id=run_id,
        started=started,
        git=found,
        docker_info=docker_info,
        checks=checks,
        facts=facts,
        setup_error=setup_error,
        teardown=teardown,
    )
    try:
        path = write_record(record, args.out_dir, [ollama[0]] if ollama else [])
    except (Refused, OSError) as exc:
        print(f"deliver network probe: record not written: {exc}", file=sys.stderr)
        return 2
    for check in checks:
        print(f"  {check['result']:<5} {check['name']}: {json.dumps(check['detail'])}")
    if facts is not None:
        print(f"  facts: {json.dumps({k: v for k, v in facts.items() if k != 'note'})}")
    if setup_error:
        print(f"  setup error: {setup_error}")
    print(f"deliver network probe {run_id}: {record['overall']}; record {path.name}")
    if not tree_state.is_clean(record["working_tree"]):
        print("  note: the working tree is dirty; re-run on a clean commit before citing it")
    return {PASS: 0, FAIL: 1}.get(record["overall"], 3)


if __name__ == "__main__":
    sys.exit(main())
