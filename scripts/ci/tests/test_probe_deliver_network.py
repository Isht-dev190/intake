"""scripts/probe_deliver_network.py (follow-up 78) with a fake `docker`: no Docker, no network."""

import importlib.util
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

_PATH = Path(__file__).resolve().parents[2] / "probe_deliver_network.py"
_SPEC = importlib.util.spec_from_file_location("probe_deliver_network", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
probe = importlib.util.module_from_spec(_SPEC)
sys.modules["probe_deliver_network"] = probe
_SPEC.loader.exec_module(probe)

PREFIX = f"{probe.PROJECT}_"
ANY = probe.ANY_V4
NETWORKS = {
    "db": ["default", "deliver-db"],
    "objects": ["default"],
    "parser": ["parse"],
    "parse-driver": ["default", "parse"],
    "deliver": ["deliver-db", "deliver-egress"],
}
ADDRESSES = {
    "db": {"default": "172.23.0.2", "deliver-db": "172.24.0.1"},
    "objects": {"default": "172.23.0.3"},
    "parser": {"parse": "172.25.0.1"},
    "parse-driver": {"default": "172.23.0.4", "parse": "172.25.0.2"},
    "deliver": {"deliver-db": "172.24.0.2", "deliver-egress": "172.26.0.2"},
}


def _observed(**changes: Any) -> dict[str, Any]:
    tcp = {
        "db:5432": "connected",
        "internet:1.1.1.1:443": "connected",
        "blocked:db@default:5432": "timeout",
        "blocked:objects@default:8333": "timeout",
        "blocked:parse-driver@default:8080": "timeout",
        "blocked:parser@parse:8080": "unreachable",
        "blocked:parse-driver@parse:8080": "timeout",
        **{f"fact:host.docker.internal:{k}": "connected" for k in probe.HOST_PORTS},
        **{f"fact:egress-gateway:{k}": "refused" for k in probe.HOST_PORTS},
    }
    observed: dict[str, Any] = {
        "tcp": tcp,
        "names": {
            "objects": [],
            "s3": [],
            "parser": [],
            "parse-driver": [],
            "example.com": ["93.184.215.14"],
            "host.docker.internal": ["192.168.65.254"],
        },
        "routes": [
            {"iface": "eth1", "dest": ANY, "gateway": "172.26.0.1", "mask": ANY},
            {"iface": "eth0", "dest": "172.24.0.0", "gateway": ANY, "mask": "255.255.0.0"},
            {"iface": "eth1", "dest": "172.26.0.0", "gateway": ANY, "mask": "255.255.0.0"},
        ],
        "addrs": {"lo": "127.0.0.1", "eth0": "172.24.0.2", "eth1": "172.26.0.2"},
    }
    observed.update(changes)
    return observed


def _failed(checks: list[dict[str, Any]]) -> list[str]:
    return [c["name"] for c in checks if c["result"] != probe.PASS]


def test_the_expected_layout_passes_and_facts_are_kept_apart() -> None:
    checks, facts = probe.evaluate(_observed(), NETWORKS, ADDRESSES, None)
    assert _failed(checks) == []
    # Reaching the host's API and web ports is a fact, never a pass or a fail.
    assert facts["host.docker.internal"]["api"] == "connected"
    assert facts["host.docker.internal"]["address_class"] == "private"
    assert not any("host.docker.internal" in c["name"] for c in checks)


@pytest.mark.parametrize(
    ("observed", "networks", "failing"),
    [
        (_observed(tcp={**_observed()["tcp"], "db:5432": "timeout"}), NETWORKS, "db:5432"),
        (_observed(names={**_observed()["names"], "objects": ["172.23.0.3"]}), NETWORKS, "objects"),
        (
            _observed(tcp={**_observed()["tcp"], "blocked:objects@default:8333": "refused"}),
            NETWORKS,
            "addresses don't connect",
        ),
        (
            _observed(tcp={**_observed()["tcp"], "blocked:parser@parse:8080": "connected"}),
            NETWORKS,
            "addresses don't connect",
        ),
        (
            _observed(
                routes=[
                    *_observed()["routes"],
                    {"iface": "eth0", "dest": ANY, "gateway": "172.24.0.9", "mask": ANY},
                ]
            ),
            NETWORKS,
            "default route",
        ),
        (_observed(addrs={"eth1": "172.24.0.2"}), NETWORKS, "default route"),
        (
            _observed(tcp={**_observed()["tcp"], "internet:1.1.1.1:443": "timeout"}),
            NETWORKS,
            "internet egress",
        ),
        (_observed(), {**NETWORKS, "deliver": ["default", "deliver-db", "deliver-egress"]}, "only"),
        (_observed(), {**NETWORKS, "objects": ["default", "deliver-db"]}, "deliver-db holds"),
        (_observed(), {**NETWORKS, "parse-driver": ["default", "deliver-egress"]}, "egress holds"),
    ],
)
def test_a_wider_reach_fails_a_check(
    observed: dict[str, Any], networks: dict[str, list[str]], failing: str
) -> None:
    checks, _ = probe.evaluate(observed, networks, ADDRESSES, None)
    failed = _failed(checks)
    assert failed, failing
    assert any(failing in name for name in failed), failed


def test_a_missing_blocked_target_is_a_fail_not_a_pass() -> None:
    tcp = {k: v for k, v in _observed()["tcp"].items() if "parser@parse" not in k}
    checks, _ = probe.evaluate(_observed(tcp=tcp), NETWORKS, ADDRESSES, None)
    assert any("addresses don't connect" in name for name in _failed(checks))


def test_address_classes_never_carry_the_address() -> None:
    assert probe.address_class("100.101.2.3") == "tailnet"
    assert probe.address_class("127.0.0.1") == "loopback"
    assert probe.address_class("192.168.65.254") == "private"
    assert probe.address_class("1.1.1.1") == "other"
    assert probe.address_class("gpu.example") == "name"


def test_the_record_never_holds_the_ollama_address(tmp_path: Path) -> None:
    record = {"run_id": "deliver-network-20261230-000000-000-abcd", "note": "100.101.2.3"}
    with pytest.raises(probe.Refused):
        probe.write_record(record, tmp_path, ["100.101.2.3"])
    assert list(tmp_path.iterdir()) == []


def test_overall_is_incomplete_after_a_setup_error_and_fail_with_no_checks() -> None:
    common: dict[str, Any] = {
        "run_id": "x",
        "started": probe.datetime.now(probe.UTC),
        "git": ("abc1234", False, probe.tree_state.unknown()),
        "docker_info": {},
        "facts": None,
        "teardown": {},
    }
    assert probe.build_record(**common, checks=[], setup_error="boom")["overall"] == "incomplete"
    assert probe.build_record(**common, checks=[], setup_error=None)["overall"] == probe.FAIL


def test_the_run_id_is_a_record_name() -> None:
    run_id = probe.new_run_id(probe.datetime.now(probe.UTC))
    assert probe.tree_state.RECORD_NAME.fullmatch(f"{run_id}.json")


def test_the_override_only_unpublishes_ports_and_quiets_two_services() -> None:
    text = probe.OVERRIDE
    assert text.count("ports: !reset []") == 2
    assert "docker.sock" not in text and "networks" not in text
    assert set(probe.SERVICES) >= {"db", "objects", "parser", "parse-driver", "deliver"}


class FakeDocker:
    """Answers the probe's docker calls; records them."""

    def __init__(self, *, missing_image: bool = False, probe_fails: bool = False) -> None:
        self.calls: list[list[str]] = []
        self.missing_image = missing_image
        self.probe_fails = probe_fails

    def __call__(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        argv = list(args)
        self.calls.append(argv)
        out, rc = "", 0
        if argv[:2] == ["image", "inspect"]:
            rc = 1 if self.missing_image else 0
            out = "abc1234\n" if "--format" in argv else "[]"
        elif argv[0] == "compose" and "ps" in argv:
            out = f"id-{argv[-1]}\n"
        elif argv[0] == "inspect":
            service = argv[1].removeprefix("id-")
            found = ADDRESSES.get(service, {})
            nets = {f"{PREFIX}{n}": {"IPAddress": ip} for n, ip in found.items()}
            out = json.dumps([{"NetworkSettings": {"Networks": nets}}])
        elif argv[0] == "compose" and "exec" in argv:
            if self.probe_fails:
                rc = 1
            else:
                out = json.dumps(_observed())
        elif argv[0] == "version":
            out = "29.0.0 linux/amd64"
        elif argv[0] == "info":
            out = "Docker Desktop"
        return subprocess.CompletedProcess(argv, rc, out, "")


def _git() -> tuple[str, bool, dict[str, Any]]:
    return "abc1234", False, probe.tree_state.unknown()


def test_main_runs_the_probe_writes_a_record_and_tears_down(tmp_path: Path) -> None:
    docker = FakeDocker()
    code = probe.main(["--out-dir", str(tmp_path)], docker=docker, git=_git)
    assert code == 0
    (path,) = tmp_path.glob("deliver-network-*.json")
    record = json.loads(path.read_text("utf-8"))
    assert record["overall"] == "pass" and record["teardown"]["down_ok"] is True
    assert record["compose_project"] == probe.PROJECT
    compose = [c for c in docker.calls if c[0] == "compose"]
    assert all(c[1:3] == ["-p", probe.PROJECT] for c in compose)
    assert compose[-1][compose[-1].index("down") :][:3] == ["down", "-v", "--remove-orphans"]
    assert not any("--build" in c or c[:1] == ["build"] for c in docker.calls)


def test_main_tears_down_and_records_incomplete_when_the_probe_fails(tmp_path: Path) -> None:
    docker = FakeDocker(probe_fails=True)
    assert probe.main(["--out-dir", str(tmp_path)], docker=docker, git=_git) == 3
    (path,) = tmp_path.glob("deliver-network-*.json")
    record = json.loads(path.read_text("utf-8"))
    assert record["overall"] == "incomplete" and record["setup_error"]
    assert any(c[0] == "compose" and "down" in c for c in docker.calls)


def test_main_refuses_without_an_image_and_starts_nothing(tmp_path: Path) -> None:
    docker = FakeDocker(missing_image=True)
    assert probe.main(["--out-dir", str(tmp_path)], docker=docker, git=_git) == 2
    assert list(tmp_path.iterdir()) == []
    assert not any(c[0] == "compose" for c in docker.calls)


def test_the_dev_stacks_project_is_refused_before_any_docker_call() -> None:
    docker = FakeDocker()
    with pytest.raises(probe.Refused):
        probe._preflight(docker, probe.DEV_PROJECT)
    assert docker.calls == []
