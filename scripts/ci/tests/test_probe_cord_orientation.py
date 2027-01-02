"""scripts/probe_cord_orientation.py (follow-up 324) with a fake `docker` and a made-up snapshot:
no Docker, no Tesseract, no CORD image."""

import hashlib
import importlib.util
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

_PATH = Path(__file__).resolve().parents[2] / "probe_cord_orientation.py"
_SPEC = importlib.util.spec_from_file_location("probe_cord_orientation", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
probe = importlib.util.module_from_spec(_SPEC)
sys.modules["probe_cord_orientation"] = probe
_SPEC.loader.exec_module(probe)

REVISION = "f" * 40
SHA = "e" * 40
# Tesseract 5.5's stderr when it won't guess (seen on CORD photos in the running parser).
TOO_FEW = "Too few characters. Skipping this page\nError during processing."


def _osd(degrees: int, confidence: float) -> bytes:
    rotate = (360 - degrees) % 360
    return (
        f"Page number: 0\nOrientation in degrees: {degrees}\nRotate: {rotate}\n"
        f"Orientation confidence: {confidence:.2f}\nScript: Latin\nScript confidence: 4.00\n"
    ).encode()


def test_tesseracts_answer_is_read_as_numbers() -> None:
    assert probe.parse_osd(_osd(180, 7.5).decode()) == {
        "degrees": 180,
        "rotate": 180,
        "confidence": 7.5,
        "script": "Latin",
        "script_confidence": 4.0,
    }
    assert probe.parse_osd("Page number: 0\nOrientation in degrees: 0\n") is None
    assert probe.parse_osd(_osd(0, 1.0).decode().replace(": 0\nRotate", ": 45\nRotate")) is None


@pytest.mark.parametrize(
    ("rc", "stderr", "reason"),
    [
        (1, TOO_FEW, "too_few_characters"),
        (137, "", "killed"),
        (-9, "", "killed"),
        (probe.common.TIMEOUT_RETURNCODE, "", "timeout"),
        (-1, "", "exit_-1"),
        (0, "", "no_answer_fields"),
        (2, "anything else, never kept", "exit_2"),
    ],
)
def test_failures_get_a_fixed_reason(rc: int, stderr: str, reason: str) -> None:
    assert probe.failure_reason(rc, stderr) == reason


def _snapshot(tmp_path: Path, per_split: int = 3) -> tuple[Path, Path, dict[str, bytes]]:
    root = tmp_path / REVISION
    images: dict[str, bytes] = {}
    for split in probe.SPLITS:
        (root / split / "images").mkdir(parents=True)
        rows = []
        for i in range(per_split):
            sid = f"cord-v2-{split}-{i:04d}"
            data = f"PNG {sid}".encode()
            (root / split / "images" / f"{sid}.png").write_bytes(data)
            images[sid] = data
            rows.append(json.dumps({"id": sid, "image": f"images/{sid}.png", "ground_truth": "{}"}))
        (root / split / "labels.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")
    hashes = tmp_path / "images-sha256.json"
    listed = {sid: hashlib.sha256(data).hexdigest() for sid, data in images.items()}
    hashes.write_text(
        json.dumps({"dataset": "naver-clova-ix/cord-v2", "revision": REVISION, "images": listed}),
        encoding="utf-8",
    )
    return root, hashes, images


class FakeDocker:
    """The parser's Tesseract: answers by the image bytes on stdin."""

    def __init__(
        self, answers: dict[bytes, list[tuple[int, bytes, bytes]]], *, version: bool = True
    ) -> None:
        self.answers = answers
        self.version = version
        self.calls: list[list[str]] = []
        self.sent: list[bytes] = []

    def __call__(
        self, args: Sequence[str], *, stdin: bytes | None = None, timeout: float = 120.0
    ) -> subprocess.CompletedProcess[bytes]:
        argv = list(args)
        self.calls.append(argv)
        rc, out, err = 0, b"", b""
        if argv[0] == "compose" and "ps" in argv:
            out = b"id-parser\n"
        elif argv[0] == "inspect":
            out = b"sha256:img intake-parser:dev\n"
        elif argv[:2] == ["image", "inspect"]:
            out = f"sha256:img {SHA}\n".encode()
        elif "--version" in argv:
            out = b"tesseract 5.5.0\n leptonica-1.84.1\n" if self.version else b""
            rc = 0 if self.version else 125
        elif argv[0] in ("exec", "run"):
            assert stdin is not None
            self.sent.append(stdin)
            queue = self.answers.get(stdin) or [(0, _osd(0, 3.0), b"")]
            rc, out, err = queue.pop(0) if len(queue) > 1 else queue[0]
        return subprocess.CompletedProcess(argv, rc, out, err)


def _git() -> tuple[str, bool, dict[str, Any]]:
    return "abc1234", False, probe.tree_state.unknown()


def _main(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    docker: FakeDocker,
    hashes: Path,
    root: Path,
    *args: str,
) -> tuple[int, dict[str, Any] | None]:
    monkeypatch.setattr(probe, "HASHES_FILE", hashes)
    out = tmp_path / "out"
    code = probe.main(
        ["--out-dir", str(out), *args],
        docker=docker,
        git=_git,
        full_sha=lambda: SHA,
        environ={probe.ENV_CORD_DIR: str(root)},
    )
    found = list(out.glob("cord-orientation-*.json")) if out.exists() else []
    return code, json.loads(found[0].read_text("utf-8")) if found else None


def test_main_counts_orientations_per_split_and_keeps_no_image_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, hashes, images = _snapshot(tmp_path)
    answers = {
        images["cord-v2-dev-0001"]: [(0, _osd(180, 9.0), b"")],
        images["cord-v2-test-0002"]: [(0, _osd(90, 0.4), b"")],
        images["cord-v2-test-0000"]: [(1, b"", b"Too few characters. Skipping this page")],
    }
    docker = FakeDocker(answers)
    code, record = _main(tmp_path, monkeypatch, docker, hashes, root)
    assert code == 0 and record is not None and record["overall"] == "complete"
    counts = record["counts"]
    assert counts["images"] == 6 and counts["detected"] == 5
    assert counts["failed"] == {"too_few_characters": 1}
    assert counts["by_degrees"] == {"0": 3, "90": 1, "180": 1, "270": 0}
    assert counts["nonzero_any_confidence"] == 2
    # The thresholded count comes first, under a name that carries the threshold.
    assert next(iter(counts)) == "nonzero_at_confidence_ge_2" and counts[next(iter(counts))] == 1
    assert record["counts_by_split"]["dev"]["by_degrees"]["180"] == 1
    assert record["samples"]["test"]["cord-v2-test-0000"] == {
        "status": "failed",
        "reason": "too_few_characters",
        "attempts": 1,
    }
    assert record["dataset"] == {
        "name": "naver-clova-ix/cord-v2",
        "revision": REVISION,
        "snapshot": probe.ENV_CORD_DIR,
    }
    text = json.dumps(record)
    assert not any(data.decode() in text for data in images.values())
    assert str(tmp_path) not in text and "Skipping" not in text
    # The default is a one-off container per image, by the image ID recorded at the start.
    assert record["mode"] == "run" and record["image"]["image_id"] == "sha256:img"
    runs = [c for c in docker.calls if c[0] == "run" and "--version" not in c]
    assert len(runs) == 6 and all(c[-5:] == ["sha256:img", *probe.TESSERACT[1:]] for c in runs)
    assert not any(c[0] == "exec" for c in docker.calls)
    assert sorted(docker.sent) == sorted(images.values())


def test_exec_mode_sends_each_image_to_the_running_parser_as_the_childrens_uid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, hashes, _ = _snapshot(tmp_path, per_split=1)
    docker = FakeDocker({})
    code, record = _main(tmp_path, monkeypatch, docker, hashes, root, "--mode", "exec")
    assert code == 0 and record is not None and record["mode"] == "exec"
    execs = [c for c in docker.calls if c[0] == "exec" and "--version" not in c]
    expected = ["exec", "-i", "-u", "10010:10010", "id-parser", *probe.TESSERACT]
    assert len(execs) == 2 and all(c == expected for c in execs)
    assert not any(c[0] == "run" for c in docker.calls)


def test_an_image_that_does_not_match_the_pinned_hash_is_never_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, hashes, _ = _snapshot(tmp_path, per_split=1)
    (root / "dev" / "images" / "cord-v2-dev-0000.png").write_bytes(b"something else")
    docker = FakeDocker({})
    code, record = _main(tmp_path, monkeypatch, docker, hashes, root)
    assert code == 3 and record is not None and record["overall"] == "incomplete"
    assert record["samples"]["dev"]["cord-v2-dev-0000"]["reason"] == "hash_mismatch"
    assert b"something else" not in docker.sent and len(docker.sent) == 1


def test_an_image_the_hash_list_does_not_name_is_never_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, hashes, images = _snapshot(tmp_path, per_split=1)
    doc = json.loads(hashes.read_text("utf-8"))
    del doc["images"]["cord-v2-test-0000"]
    hashes.write_text(json.dumps(doc), encoding="utf-8")
    docker = FakeDocker({})
    code, record = _main(tmp_path, monkeypatch, docker, hashes, root)
    assert code == 3 and record is not None
    assert record["samples"]["test"]["cord-v2-test-0000"]["reason"] == "not_in_hash_list"
    assert images["cord-v2-test-0000"] not in docker.sent


def test_a_killed_call_is_tried_once_more_then_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, hashes, images = _snapshot(tmp_path, per_split=1)
    answers = {
        images["cord-v2-dev-0000"]: [(137, b"", b""), (0, _osd(0, 2.5), b"")],
        images["cord-v2-test-0000"]: [(137, b"", b""), (137, b"", b"")],
    }
    docker = FakeDocker(answers)
    code, record = _main(tmp_path, monkeypatch, docker, hashes, root, "--mode", "exec")
    assert code == 3 and record is not None and record["overall"] == "incomplete"
    assert record["samples"]["dev"]["cord-v2-dev-0000"]["attempts"] == 2
    assert record["samples"]["test"]["cord-v2-test-0000"] == {
        "status": "failed",
        "reason": "killed",
        "attempts": 2,
    }


def test_a_limited_run_is_partial_never_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, hashes, _ = _snapshot(tmp_path)
    code, record = _main(tmp_path, monkeypatch, FakeDocker({}), hashes, root, "--limit", "2")
    assert code == 3 and record is not None
    assert record["overall"] == "partial" and record["counts"]["images"] == 2
    assert record["images_in_snapshot"] == 6


def test_the_one_off_mode_runs_a_sandboxed_container_per_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, hashes, _ = _snapshot(tmp_path, per_split=1)
    docker = FakeDocker({})
    code, record = _main(tmp_path, monkeypatch, docker, hashes, root)
    assert code == 0 and record is not None and record["mode"] == "run"
    runs = [c for c in docker.calls if c[0] == "run" and "--version" not in c]
    assert len(runs) == 2
    for argv in runs:
        assert argv[argv.index("--network") + 1] == "none"
        assert argv[argv.index("--pull") + 1] == "never"
        assert argv[argv.index("--ipc") + 1] == "none"
        assert argv[argv.index("--memory-swap") + 1] == argv[argv.index("--memory") + 1]
        assert argv[argv.index("--cpus") + 1] == "1"
        assert "--read-only" in argv and argv[argv.index("--cap-drop") + 1] == "ALL"
        assert argv[argv.index("--user") + 1] == "10010:10010"
        assert not any(a in ("-v", "--volume", "--mount", "--privileged") for a in argv)
        # By the image ID inspected at the start, never the tag, which could move mid-run.
        assert argv[-5:] == ["sha256:img", "stdin", "stdout", "--psm", "0"]
        assert probe.IMAGE not in argv
    assert not any(c[0] == "exec" for c in docker.calls)


def test_a_snapshot_folder_not_named_after_the_revision_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, hashes, _ = _snapshot(tmp_path)
    other = root.rename(tmp_path / "other")
    docker = FakeDocker({})
    code, record = _main(tmp_path, monkeypatch, docker, hashes, other)
    assert code == 2 and record is None and docker.calls == []


def test_an_image_path_outside_its_split_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, hashes, _ = _snapshot(tmp_path, per_split=1)
    row = {"id": "cord-v2-dev-0000", "image": "../../images-sha256.json"}
    (root / "dev" / "labels.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    docker = FakeDocker({})
    code, record = _main(tmp_path, monkeypatch, docker, hashes, root)
    assert code == 2 and record is None and docker.calls == []


def test_a_call_docker_cannot_start_stops_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, hashes, images = _snapshot(tmp_path)
    answers = {data: [(126, b"", b"OCI runtime exec failed")] for data in images.values()}
    docker = FakeDocker(answers)
    code, record = _main(tmp_path, monkeypatch, docker, hashes, root)
    assert code == 3 and record is not None and record["setup_error"]
    assert len(docker.sent) == 1


def test_a_docker_setup_failure_is_caught_on_the_first_call_actually_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first image is never sent (its bytes differ), so the first call is the second image.
    root, hashes, images = _snapshot(tmp_path)
    (root / "dev" / "images" / "cord-v2-dev-0000.png").write_bytes(b"something else")
    answers = {data: [(125, b"", b"docker: error")] for data in images.values()}
    docker = FakeDocker(answers)
    code, record = _main(tmp_path, monkeypatch, docker, hashes, root)
    assert code == 3 and record is not None and "first call" in record["setup_error"]
    assert len(docker.sent) == 1


def test_no_tesseract_version_is_refused_before_any_image_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, hashes, _ = _snapshot(tmp_path, per_split=1)
    docker = FakeDocker({}, version=False)
    code, record = _main(tmp_path, monkeypatch, docker, hashes, root)
    assert code == 2 and record is None and docker.sent == []


@pytest.mark.parametrize("value", ["nan", "inf", "-1", "-0.5"])
def test_a_min_confidence_that_is_not_finite_and_non_negative_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    root, hashes, _ = _snapshot(tmp_path, per_split=1)
    docker = FakeDocker({})
    code, record = _main(tmp_path, monkeypatch, docker, hashes, root, "--min-confidence", value)
    assert code == 2 and record is None and docker.calls == []


@pytest.mark.parametrize(
    "line",
    ["not json", "[1, 2]", '{"id": "cord-v2-dev-0000"}', '{"image": "images/x.png"}', '{"id": 7}'],
)
def test_a_malformed_labels_file_is_refused_plainly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    line: str,
) -> None:
    root, hashes, _ = _snapshot(tmp_path, per_split=1)
    (root / "dev" / "labels.jsonl").write_text(line + "\n", encoding="utf-8")
    docker = FakeDocker({})
    code, record = _main(tmp_path, monkeypatch, docker, hashes, root)
    assert code == 2 and record is None and docker.calls == []
    assert "dev/labels.jsonl line 1" in capsys.readouterr().err


def test_an_unknown_commit_is_refused_with_nothing_sent_or_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, hashes, _ = _snapshot(tmp_path, per_split=1)
    monkeypatch.setattr(probe, "HASHES_FILE", hashes)
    docker = FakeDocker({})
    code = probe.main(
        ["--out-dir", str(tmp_path / "out")],
        docker=docker,
        git=lambda: ("unknown", True, probe.tree_state.unknown()),
        full_sha=lambda: SHA,
        environ={probe.ENV_CORD_DIR: str(root)},
    )
    assert code == 2 and docker.calls == [] and not (tmp_path / "out").exists()


def test_a_record_that_cannot_be_written_has_its_own_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, hashes, _ = _snapshot(tmp_path, per_split=1)
    monkeypatch.setattr(probe, "HASHES_FILE", hashes)
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    code = probe.main(
        ["--out-dir", str(blocker)],
        docker=FakeDocker({}),
        git=_git,
        full_sha=lambda: SHA,
        environ={probe.ENV_CORD_DIR: str(root)},
    )
    assert code == probe.common.EXIT_NOT_RECORDED
    assert "cord-orientation-" in capsys.readouterr().out
