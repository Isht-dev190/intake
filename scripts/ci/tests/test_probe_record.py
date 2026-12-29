"""scripts/probe_record.py, the helper the dev-stack probes share (follow-ups 324, 362, 367)."""

import importlib.util
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

_PATH = Path(__file__).resolve().parents[2] / "probe_record.py"
_SPEC = importlib.util.spec_from_file_location("probe_record", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
common = sys.modules.get("probe_record") or importlib.util.module_from_spec(_SPEC)
if "probe_record" not in sys.modules:
    sys.modules["probe_record"] = common
    _SPEC.loader.exec_module(common)


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1:3000", "http://localhost:8000/", "https://[::1]:3000", "http://127.9.9.9"],
)
def test_loopback_urls_are_taken(url: str) -> None:
    assert common.loopback_url(url) == url.rstrip("/")


@pytest.mark.parametrize(
    "url",
    [
        "http://192.168.1.10:3000",
        "http://100.101.2.3:8000",
        "http://gpu.example:3000",
        "http://localhost.example.com",
        "ftp://127.0.0.1/",
        "http://user:pw@127.0.0.1:3000",
        "http://127.0.0.1:3000/?x=1",
        "http://127.0.0.1:3000/#f",
        "file:///etc/passwd",
    ],
)
def test_anything_but_loopback_http_is_refused(url: str) -> None:
    with pytest.raises(common.Refused):
        common.loopback_url(url)


@pytest.mark.parametrize("prefix", ["parse-pages", "large-upload", "cord-orientation"])
def test_each_new_run_id_is_a_record_name(prefix: str) -> None:
    run_id = common.new_run_id(prefix, datetime.now(UTC))
    assert common.tree_state.RECORD_NAME.fullmatch(f"{run_id}.json")
    assert common.tree_state.is_record(f"docs/runs/{run_id}.json")


def test_a_record_is_written_once_and_never_overwritten(tmp_path: Path) -> None:
    record = {"run_id": "parse-pages-20261230-000000-000-abcd", "x": 1}
    path = common.write_record(record, tmp_path)
    assert json.loads(path.read_text("utf-8")) == record
    with pytest.raises(FileExistsError):
        common.write_record({**record, "x": 2}, tmp_path)
    assert json.loads(path.read_text("utf-8"))["x"] == 1


def _fault_drill() -> Any:
    path = Path(__file__).resolve().parents[2] / "fault_drill.py"
    spec = importlib.util.spec_from_file_location("fault_drill_for_parity", path)
    assert spec is not None and spec.loader is not None
    module = sys.modules.get("fault_drill_for_parity")
    if module is None:
        module = importlib.util.module_from_spec(spec)
        sys.modules["fault_drill_for_parity"] = module  # dataclasses look their module up
        spec.loader.exec_module(module)
    return module


SHA = "a" * 40
REVISION_CASES = [
    (SHA, SHA),
    (SHA, SHA[:7]),
    (SHA[:7], SHA),
    (SHA[:6], SHA[:6]),
    ("b" * 40, SHA),
    (f"{SHA}-dirty", SHA),
    ("unknown", SHA),
    (None, SHA),
    (SHA, None),
    (SHA, "  "),
    (SHA.upper(), SHA),
    ("not-hex-at-all", SHA),
]


@pytest.mark.parametrize(("label", "commit"), REVISION_CASES)
@pytest.mark.parametrize("image", ["parser", "parse-driver"])
def test_revision_record_is_the_fault_drills_own(
    label: str | None, commit: str | None, image: str
) -> None:
    # The copy must say what scripts/fault_drill.py says, field for field (review L3).
    drill = _fault_drill()
    assert common.revision_record(label, commit, image=image) == drill.revision_record(
        label, commit, image=image
    )


def test_revision_record_matches_by_prefix_and_never_a_dirty_label() -> None:
    assert common.revision_record(SHA, SHA[:7])["matches_commit"] is True
    dirty = common.revision_record(f"{SHA}-dirty", SHA)
    assert dirty["matches_commit"] is False and "uncommitted" in dirty["note"]
    block = common.image_block(
        {"image": "x:dev", "image_id": "sha256:1", "revision": SHA}, SHA, "x"
    )
    assert block == {
        "image": "x:dev",
        "image_id": "sha256:1",
        "label": SHA,
        "commit": SHA,
        "matches_commit": True,
        "note": None,
    }


def test_run_docker_turns_a_timeout_into_its_own_return_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def expire(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs["timeout"])

    monkeypatch.setattr(common.subprocess, "run", expire)
    done = common.run_docker(["exec", "x"], stdin=b"data", timeout=0.5)
    assert done.returncode == common.TIMEOUT_RETURNCODE and common.timed_out(done)
    assert done.args == ["docker", "exec", "x"]
    assert not common.timed_out(subprocess.CompletedProcess([], -1, b"", b""))


def test_the_dev_project_and_services_are_compose_yamls() -> None:
    # The probes look at compose.yaml's project by name, and at these services.
    compose = common.COMPOSE_FILE.read_text(encoding="utf-8")
    assert re.search(rf"^name: {re.escape(common.DEV_PROJECT)}$", compose, re.M)
    for service in ("parser", "parse-driver"):
        assert re.search(rf"^  {re.escape(service)}:$", compose, re.M), service
    assert re.search(r"^    image: intake-parser:dev$", compose, re.M)


def _fake(answers: dict[str, bytes]) -> Any:
    def docker(
        args: Sequence[str], *, stdin: bytes | None = None, timeout: float = 120.0
    ) -> subprocess.CompletedProcess[bytes]:
        argv = list(args)
        for key, out in answers.items():
            if key in argv:
                return subprocess.CompletedProcess(argv, 0, out, b"")
        return subprocess.CompletedProcess(argv, 1, b"", b"")

    return docker


def test_a_container_is_named_by_the_image_it_runs_not_by_its_tag() -> None:
    docker = _fake(
        {
            "{{.Image}} {{.Config.Image}}": b"sha256:feed intake-parser:dev\n",
            "sha256:feed": b"sha256:feed " + b"c" * 40 + b"\n",
        }
    )
    assert common.container_image(docker, "cid") == {
        "image": "intake-parser:dev",
        "image_id": "sha256:feed",
        "revision": "c" * 40,
    }


def test_one_running_container_or_none() -> None:
    assert common.running_container(_fake({"parser": b"abc\n"}), "parser") == "abc"
    assert common.running_container(_fake({"parser": b""}), "parser") is None
    assert common.running_container(_fake({"parser": b"a\nb\n"}), "parser") is None
