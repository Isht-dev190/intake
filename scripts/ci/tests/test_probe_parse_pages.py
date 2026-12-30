"""scripts/probe_parse_pages.py (follow-up 362) with a fake `docker`: no Docker, no parser."""

import importlib.util
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

_PATH = Path(__file__).resolve().parents[2] / "probe_parse_pages.py"
_SPEC = importlib.util.spec_from_file_location("probe_parse_pages", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
probe = importlib.util.module_from_spec(_SPEC)
sys.modules["probe_parse_pages"] = probe
_SPEC.loader.exec_module(probe)

SHA = "d" * 40
SUMMARY: dict[str, Any] = {
    "ok": True,
    "pages": 25,
    "lines": 375,
    "text_chars": 15000,
    "page_images": 25,
    "image_b64_chars": 3_000_000,
    "image_notes": {},
    "visibility_checked_pages": 25,
    "parser_version": "x+child.6+src.abc",
    "parser_ocr": "tesseract 5.5.0 (eng)",
    "ready_wait_s": 0.02,
    "parse_s": 61.5,
}


def test_the_pdf_has_every_page_and_a_correct_xref() -> None:
    pdf = probe.make_pdf(50)
    assert pdf.startswith(b"%PDF-1.4\n") and pdf.endswith(b"%%EOF\n")
    assert b"/Count 50 " in pdf and pdf.count(b"/Type /Page ") == 50
    match = re.search(rb"startxref\n(\d+)\n", pdf)
    assert match is not None
    xref = int(match[1])
    assert pdf[xref:].startswith(b"xref\n0 ")
    offsets = [int(m) for m in re.findall(rb"(\d{10}) 00000 n ", pdf)]
    for n, offset in enumerate(offsets, start=1):
        assert pdf[offset:].startswith(f"{n} 0 obj\n".encode())
    # Same seed, same bytes: the record's sha256 names the input.
    assert probe.make_pdf(50) == pdf
    assert probe.make_pdf(3) != probe.make_pdf(3, seed=1)


def test_the_receipt_text_needs_no_pdf_escaping() -> None:
    import random

    for n in range(1, 60):
        page = probe.receipt_page(n, 60, random.Random(n))
        strings = re.findall(r"\((.*?)\) Tj", page)
        assert strings and all(re.fullmatch(r"[A-Za-z0-9 .,:%-]+", s) for s in strings)
        assert "TOTAL" in page


@pytest.mark.parametrize("pages", [0, probe.MAX_PROBE_PAGES + 1])
def test_a_page_count_out_of_range_is_refused(pages: int) -> None:
    with pytest.raises(ValueError):
        probe.make_pdf(pages)


@pytest.mark.parametrize(
    ("text", "size"),
    [
        ("31.03MiB / 3GiB", int(31.03 * 1024**2)),
        ("1.25GiB / 3GiB", int(1.25 * 1024**3)),
        ("812kB / 3GiB", 812_000),
        ("0B / 0B", 0),
        ("--", None),
        ("12 parsecs / 3GiB", None),
    ],
)
def test_docker_stats_sizes(text: str, size: int | None) -> None:
    assert probe.parse_size(text) == size


def test_the_cgroup_peak_counts_only_when_the_parse_raised_it() -> None:
    raised = probe.memory_block(1_000, 1_800, [900, 1_200], 3_000)
    assert raised["peak_raised_during_probe"] is True and raised["peak_share_of_limit"] == 0.6
    assert raised["stats_max_bytes"] == 1_200
    flat = probe.memory_block(1_800, 1_800, [], 3_000)
    assert flat["peak_raised_during_probe"] is False and flat["peak_share_of_limit"] is None
    unknown = probe.memory_block(None, 1_800, [], None)
    assert unknown["peak_raised_during_probe"] is False


class FakeDocker:
    """Answers the probe's docker calls; records them (and the bytes sent on stdin)."""

    def __init__(
        self,
        *,
        summary: dict[str, Any] | None = None,
        exec_rc: int = 0,
        stdout: bytes | None = None,
        running: tuple[str, ...] = ("parser", "parse-driver"),
    ) -> None:
        self.calls: list[list[str]] = []
        self.stdin: list[bytes | None] = []
        self.summary = SUMMARY if summary is None else summary
        self.exec_rc = exec_rc
        self.stdout = stdout
        self.running = running
        self.peaks = iter([b"1000000000\n", b"1800000000\n"])

    def __call__(
        self, args: Sequence[str], *, stdin: bytes | None = None, timeout: float = 120.0
    ) -> subprocess.CompletedProcess[bytes]:
        argv = list(args)
        self.calls.append(argv)
        self.stdin.append(stdin)
        out, rc = b"", 0
        if argv[0] == "compose" and "ps" in argv:
            out = f"id-{argv[-1]}\n".encode() if argv[-1] in self.running else b""
        elif argv[0] == "inspect" and "--format" in argv:
            out = b"sha256:img intake-parser:dev\n"
        elif argv[0] == "inspect":
            info = {
                "HostConfig": {"Memory": 3 * 1024**3, "NanoCpus": 2_000_000_000, "PidsLimit": 128},
                "Config": {"Env": ["OMP_NUM_THREADS=2", "PATH=/opt/venv/bin", "SECRET=nope"]},
            }
            out = json.dumps([info]).encode()
        elif argv[:2] == ["image", "inspect"]:
            out = f"sha256:img {SHA}\n".encode()
        elif argv[0] == "exec" and "/sys/fs/cgroup/memory.peak" in argv:
            out = next(self.peaks, b"1800000000\n")
        elif argv[0] == "exec":
            rc = self.exec_rc
            out = json.dumps(self.summary).encode() if rc == 0 else b""
            if self.stdout is not None:
                out = self.stdout
        elif argv[0] == "stats":
            out = b"1.1GiB / 3GiB\n"
        return subprocess.CompletedProcess(argv, rc, out, b"")


def _git() -> tuple[str, bool, dict[str, Any]]:
    return "abc1234", False, probe.tree_state.unknown()


def _main(tmp_path: Path, docker: FakeDocker, *args: str) -> tuple[int, dict[str, Any] | None]:
    code = probe.main(
        ["--out-dir", str(tmp_path), *args], docker=docker, git=_git, full_sha=lambda: SHA
    )
    found = list(tmp_path.glob("parse-pages-*.json"))
    return code, json.loads(found[0].read_text("utf-8")) if found else None


def test_main_sends_the_pdf_through_the_driver_and_records_a_pass(tmp_path: Path) -> None:
    docker = FakeDocker()
    code, record = _main(tmp_path, docker)
    assert code == 0 and record is not None
    assert record["overall"] == "pass" and record["input"]["pages"] == probe.DEFAULT_PAGES == 25
    assert record["input"]["expect"] == "parsed"
    # The PDF went on stdin to the parse-driver container, through the driver's own client.
    (call,) = [c for c in docker.calls if c[0] == "exec" and "-c" in c]
    assert call[:3] == ["exec", "-i", "id-parse-driver"]
    assert "ParserClient" in call[-1]
    sent = docker.stdin[docker.calls.index(call)]
    assert sent == probe.make_pdf(probe.DEFAULT_PAGES)
    assert record["input"]["sha256"] == probe.hashlib.sha256(sent).hexdigest()
    # The parser's cgroup peak was raised by this parse; only allowlisted env names are kept.
    assert record["memory"]["peak_raised_during_probe"] is True
    assert set(record["parser_limits"]["env"]) == set(probe.PARSER_ENV)
    assert "SECRET" not in json.dumps(record)
    assert record["images"]["parser"]["label"] == SHA
    assert record["images"]["parser"]["matches_commit"] is True
    # Nothing was started, stopped or built.
    assert not any(c[0] in ("run", "start", "stop", "build") or "up" in c for c in docker.calls)


def test_a_parse_failure_is_a_recorded_fail(tmp_path: Path) -> None:
    failed = {"ok": False, "stage": "parse", "error_class": "ParseTimedOut", "status": 504}
    code, record = _main(tmp_path, FakeDocker(summary={**failed, "parse_s": 120.4}))
    assert code == 1 and record is not None
    assert record["overall"] == "fail"
    assert record["checks"][0]["detail"] == "ParseTimedOut"


def test_fewer_pages_back_than_sent_fails(tmp_path: Path) -> None:
    code, record = _main(tmp_path, FakeDocker(summary={**SUMMARY, "pages": 24}))
    assert code == 1 and record is not None
    assert record["checks"][1]["result"] == "fail"


def test_a_call_that_does_not_run_is_incomplete(tmp_path: Path) -> None:
    code, record = _main(tmp_path, FakeDocker(exec_rc=1))
    assert code == 3 and record is not None
    assert record["overall"] == "incomplete" and record["setup_error"]


def test_no_running_parser_is_refused_and_nothing_is_sent(tmp_path: Path) -> None:
    docker = FakeDocker(running=("parse-driver",))
    code, record = _main(tmp_path, docker)
    assert code == 2 and record is None
    assert not any(c[0] == "exec" for c in docker.calls)


REFUSED: dict[str, Any] = {
    "ok": False,
    "stage": "parse",
    "error_class": "ParseTooManyPages",
    "status": 422,
    "detail": "over 25 pages",
    "parse_s": 9.5,
}


def test_an_expected_refusal_that_comes_fast_passes(tmp_path: Path) -> None:
    """Follow-up 362: a PDF past MAX_PAGES, refused by name inside a quarter of the parser's
    time limit (the supervisor's default 120 s here: the fake container sets none)."""
    docker = FakeDocker(summary=REFUSED)
    code, record = _main(tmp_path, docker, "--pages", "26", "--expect", "too_many_pages")
    assert code == 0 and record is not None
    assert record["overall"] == "pass" and record["input"]["expect"] == "too_many_pages"
    assert record["record_format"] == "parse-pages-v2"
    assert [c["result"] for c in record["checks"]] == ["pass", "pass"]
    assert record["checks"][1]["detail"] == {"parse_s": 9.5, "bound_s": 30.0}


@pytest.mark.parametrize(
    "summary",
    [
        {**REFUSED, "error_class": "ParseTimedOut", "status": 504, "parse_s": 120.6},
        {**REFUSED, "error_class": "ParseUnreadableDocument"},
        {**REFUSED, "parse_s": 31.0},
        SUMMARY,
    ],
    ids=["timed-out", "another-class", "slow-refusal", "parsed"],
)
def test_an_expected_refusal_that_is_slow_or_not_named_fails(
    tmp_path: Path, summary: dict[str, Any]
) -> None:
    """Negative: a timeout, another refusal, a slow one, or a parse are all a fail."""
    code, record = _main(
        tmp_path, FakeDocker(summary=summary), "--pages", "26", "--expect", "too_many_pages"
    )
    assert code == 1 and record is not None and record["overall"] == "fail"


@pytest.mark.parametrize("pages", ["1", "25"])
def test_an_expected_refusal_within_max_pages_is_refused_before_any_docker_call(
    tmp_path: Path, pages: str
) -> None:
    """Negative (follow-up 362 review, L5): a PDF the parser would accept can't be a refusal."""
    docker = FakeDocker(summary=REFUSED)
    code, record = _main(tmp_path, docker, "--pages", pages, "--expect", "too_many_pages")
    assert code == 2 and record is None and docker.calls == []


def test_the_refusal_record_says_what_it_probes(tmp_path: Path) -> None:
    _, refusal = _main(
        tmp_path / "r", FakeDocker(summary=REFUSED), "--pages", "26", "--expect", "too_many_pages"
    )
    _, parse = _main(tmp_path / "p", FakeDocker())
    assert refusal is not None and parse is not None
    assert "refuses" in refusal["purpose"] and "ParseTooManyPages" in refusal["purpose"]
    assert "wall time and memory" in parse["purpose"]


def test_the_probes_max_pages_is_the_parsers_and_the_drivers() -> None:
    root = _PATH.parent.parent
    for source in (
        root / "apps/parser/src/intake_parser/child.py",
        root / "apps/api/src/intake_api/parse.py",
    ):
        found = re.search(r"^MAX_PAGES: Final = (\d+)$", source.read_text("utf-8"), re.M)
        assert found is not None and int(found[1]) == probe.PARSER_MAX_PAGES, source


def test_too_many_pages_is_refused_before_any_docker_call(tmp_path: Path) -> None:
    docker = FakeDocker()
    code, _ = _main(tmp_path, docker, "--pages", str(probe.MAX_PROBE_PAGES + 1))
    assert code == 2 and docker.calls == []


def test_the_driver_code_prints_counts_only() -> None:
    # The reply's text and images never leave the container: only lengths and counts.
    code = probe.DRIVER_CODE
    assert "len(reply.text)" in code and "reply.text," not in code
    assert "image_png_b64 or" in code  # summed as a length
    compile(code, "<driver>", "exec")


def test_an_exec_timeout_is_recorded_as_a_timeout(tmp_path: Path) -> None:
    code, record = _main(tmp_path, FakeDocker(exec_rc=probe.common.TIMEOUT_RETURNCODE))
    assert code == 3 and record is not None and record["overall"] == "incomplete"
    assert record["setup_error"].startswith("timeout:")
    assert "exited" not in record["setup_error"]
    # The host waits past the driver's own worst case before calling it a timeout.
    assert probe.EXEC_TIMEOUT_S > 2 * 120 + 5 * 150


@pytest.mark.parametrize(
    "stdout",
    [b"Traceback (most recent call last):\n", b"[1, 2]", b'{"pages": 50}', b""],
)
def test_output_that_is_not_a_summary_is_incomplete(tmp_path: Path, stdout: bytes) -> None:
    code, record = _main(tmp_path, FakeDocker(stdout=stdout))
    assert code == 3 and record is not None and record["overall"] == "incomplete"
    assert record["result"] is None and record["setup_error"]


def test_the_summary_keeps_only_known_keys_of_known_types() -> None:
    kept = probe.summary_from(
        json.dumps({**SUMMARY, "extra": "dropped", "parser_version": "v" * 1000}).encode()
    )
    assert "extra" not in kept and len(kept["parser_version"]) == probe.MAX_RESULT_STRING
    for bad in (
        {**SUMMARY, "pages": "25"},
        {**SUMMARY, "pages": True},
        {**SUMMARY, "ok": 1},
        {**SUMMARY, "image_notes": {"anything goes": 1}},
        {**SUMMARY, "image_notes": {"dropped:over_budget": "1"}},
    ):
        with pytest.raises(ValueError):
            probe.summary_from(json.dumps(bad).encode())
    notes = {**SUMMARY, "image_notes": {"scaled:over_budget": 2}}
    assert probe.summary_from(json.dumps(notes).encode())["image_notes"] == {
        "scaled:over_budget": 2
    }


def test_an_unset_parser_setting_is_recorded_with_the_supervisors_default(tmp_path: Path) -> None:
    _, record = _main(tmp_path, FakeDocker())
    assert record is not None
    env = record["parser_limits"]["env"]
    assert env["OMP_NUM_THREADS"] == {"value": "2", "source": "container environment"}
    # This commit's supervisor.py: 120 s and 20 MiB.
    assert env["INTAKE_PARSER_TIMEOUT_S"]["value"] == "120"
    assert env["INTAKE_PARSER_MAX_BYTES"]["value"] == str(20 * 1024 * 1024)
    assert "supervisor.py" in env["INTAKE_PARSER_TIMEOUT_S"]["source"]


def test_supervisor_defaults_are_read_only_when_plainly_written() -> None:
    source = 'X = float(os.environ.get("A", "1.5"))\nY = int(os.environ.get("B", str(2 * 3)))\n'
    assert probe.supervisor_default("A", source) == "1.5"
    assert probe.supervisor_default("B", source) == "6"
    assert probe.supervisor_default("C", source) is None


def test_an_unknown_commit_is_refused_with_nothing_sent_or_recorded(tmp_path: Path) -> None:
    docker = FakeDocker()
    code = probe.main(
        ["--out-dir", str(tmp_path)],
        docker=docker,
        git=lambda: ("unknown", True, probe.tree_state.unknown()),
        full_sha=lambda: SHA,
    )
    assert code == 2 and docker.calls == [] and list(tmp_path.iterdir()) == []


def test_a_record_that_cannot_be_written_has_its_own_exit_code(tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    code = probe.main(
        ["--out-dir", str(blocker)], docker=FakeDocker(), git=_git, full_sha=lambda: SHA
    )
    assert code == probe.common.EXIT_NOT_RECORDED
