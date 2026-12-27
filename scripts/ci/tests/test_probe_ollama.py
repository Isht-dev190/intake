"""scripts/probe_ollama.py against a fake Ollama on loopback (follow-up 88; runbook ollama.md).

Standard library and pytest only: the CI `ci-scripts` job runs these with no other package.
"""

import importlib.util
import json
import re
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

_PATH = Path(__file__).resolve().parents[2] / "probe_ollama.py"
_SPEC = importlib.util.spec_from_file_location("probe_ollama", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
probe = importlib.util.module_from_spec(_SPEC)
sys.modules["probe_ollama"] = probe
_SPEC.loader.exec_module(probe)

MODEL = "qwen3.5:9b"
DIGEST = "a" * 64
TAGS = {"models": [{"name": MODEL, "model": MODEL, "digest": DIGEST, "size": 6_600_000_000}]}
PS_LOADED = {"models": [{"name": MODEL, "model": MODEL, "size": 100, "size_vram": 100}]}


class FakeOllama:
    """Routes path -> (status, JSON body, delay in seconds). Records every request path."""

    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, Any, float]] = {
            "/api/version": (200, {"version": "0.15.1"}, 0.0),
            "/api/tags": (200, TAGS, 0.0),
            "/api/ps": (200, {"models": []}, 0.0),
            "/api/generate": (200, {"model": MODEL, "response": "Hi", "done": True}, 0.0),
        }
        self.seen: list[tuple[str, str, Any]] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                fake.seen.append((method, self.path, body))
                status, payload, delay = fake.routes.get(self.path, (404, {"error": "no"}, 0.0))
                time.sleep(delay)
                data = json.dumps(payload).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    if 300 <= status < 400:  # a followed redirect would land on the tags
                        self.send_header("Location", "/api/tags")
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass  # the probe gave up first (the timeout test)

            def do_GET(self) -> None:
                self._answer("GET")

            def do_POST(self) -> None:
                self._answer("POST")

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"

    def paths(self) -> list[str]:
        return [path for _, path, _ in self.seen]


@pytest.fixture
def ollama() -> Iterator[FakeOllama]:
    fake = FakeOllama()
    thread = threading.Thread(target=fake.server.serve_forever, daemon=True)
    thread.start()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture(autouse=True)
def _no_ambient_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Never read the maintainer's real config (infra/local) or environment in a test.
    for name in ("INTAKE_OLLAMA_URL", "INTAKE_OLLAMA_MODEL", "INTAKE_CREDENTIALS_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("INTAKE_CREDENTIALS_DIR", str(tmp_path / "no-credentials"))


def _git() -> tuple[str, bool]:
    return "abc1234", False


def _run(
    fake: FakeOllama, out: Path, *extra: str, answers: list[str] | None = None
) -> tuple[int, dict[str, Any] | None]:
    args = ["--url", fake.url, "--model", MODEL, "--allow-loopback", "--out-dir", str(out)]
    replies = iter(answers or [])
    code = probe.main([*args, *extra], ask=lambda _prompt: next(replies), git=_git)
    files = sorted(out.glob("ollama-probe-*.json"))
    assert len(files) <= 1
    return code, json.loads(files[0].read_text(encoding="utf-8")) if files else None


def _by_id(record: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["id"]: c for c in record["checks"]}


# --- the URL --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://192.168.1.20:11434",  # LAN
        "http://8.8.8.8:11434",  # public
        "http://100.128.0.1:11434",  # just past 100.64.0.0/10
        "http://127.0.0.1:11434",  # loopback without the test flag
        "http://0.0.0.0:11434",
        "http://gpu.tailnet.ts.net:11434",  # a name, not the address
        "https://100.64.1.2:11434",
        "http://100.64.1.2",  # no explicit port
        "http://user:pw@100.64.1.2:11434",
        "http://100.64.1.2:11434/api",
        "http://100.64.1.2:11434/?x=1",
        "http://[fd7a:115c:a1e0::1]:11434",  # Tailscale IPv6: IPv4 only
        "http://100.100.100.100:11434",  # Tailscale's resolver
        "http://100.64.1.2:notaport",
    ],
)
def test_a_url_that_is_not_a_tailnet_ipv4_root_is_refused(url: str) -> None:
    with pytest.raises(probe.Refused) as err:
        probe.parse_target(url)
    host = url.split("//", 1)[1].split("/", 1)[0].rsplit(":", 1)[0]
    assert host not in str(err.value)  # never quoted back


def test_a_tailnet_address_is_accepted_without_recording_it() -> None:
    target = probe.parse_target("http://100.101.102.103:11434/")
    assert target.port == 11434 and not target.loopback
    facts = json.dumps(target.facts())
    assert "100.101.102.103" not in facts
    assert target.facts()["in_tailscale_cgnat_100_64_0_0_10"] is True


def test_refused_url_sends_nothing_and_writes_no_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = probe.main(
        ["--url", "http://192.168.7.9:11434", "--model", MODEL, "--out-dir", str(tmp_path)],
        git=_git,
    )
    assert code == 2
    assert not list(tmp_path.iterdir())
    out = capsys.readouterr()
    assert "refused" in out.err
    assert "192.168.7.9" not in out.out + out.err


def test_loopback_is_refused_without_the_test_flag(ollama: FakeOllama, tmp_path: Path) -> None:
    code = probe.main(["--url", ollama.url, "--model", MODEL, "--out-dir", str(tmp_path)], git=_git)
    assert code == 2
    assert ollama.seen == []


def test_a_test_mode_record_is_never_written_into_docs_runs(ollama: FakeOllama) -> None:
    args = ["--url", ollama.url, "--model", MODEL, "--allow-loopback"]  # default out dir
    assert probe.main(args, git=_git) == 2
    assert ollama.seen == []


@pytest.mark.parametrize("model", ["qwen3.5", "qwen3.5:latest", ""])
def test_an_unpinned_model_is_refused(model: str, ollama: FakeOllama, tmp_path: Path) -> None:
    args = ["--url", ollama.url, "--model", model, "--allow-loopback", "--out-dir", str(tmp_path)]
    assert probe.main(args, git=_git) == 2
    assert ollama.seen == []


def test_url_and_model_come_from_the_credentials_folder(
    ollama: FakeOllama, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    creds = tmp_path / "creds"
    creds.mkdir()
    (creds / "intake_ollama_url").write_text(ollama.url + "\n", encoding="utf-8")
    (creds / "intake_ollama_model").write_text(MODEL + "\n", encoding="utf-8")
    monkeypatch.setenv("INTAKE_CREDENTIALS_DIR", str(creds))
    out = tmp_path / "out"
    code = probe.main(["--allow-loopback", "--out-dir", str(out)], git=_git)
    assert code == 3  # incomplete: no --manual
    assert ollama.paths()[:2] == ["/api/version", "/api/tags"]


# --- the laptop checks ----------------------------------------------------------------------


def test_allowed_path_records_version_model_digest_and_no_address(
    ollama: FakeOllama, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, record = _run(ollama, tmp_path)
    assert record is not None
    assert code == 3 and record["overall"] == "incomplete"
    checks = _by_id(record)
    assert checks["api_version"]["result"] == "pass"
    assert checks["api_version"]["ollama_version"] == "0.15.1"
    # Bare hex, as /api/tags gives it and the eval and extraction_runs record it.
    assert checks["model_present"]["model_digest"] == DIGEST
    assert checks["digest_pinned"]["result"] == "not_checked"
    assert checks["generate_one_token"]["result"] == "not_checked"
    assert checks["gpu_offload"]["result"] == "not_checked"
    assert record["record_format"] == "ollama-probe-v1"
    assert record["run_id"].startswith("ollama-probe-")
    assert (record["git_sha"], record["working_tree_dirty"], record["test_mode"]) == (
        "abc1234",
        False,
        True,
    )
    text = json.dumps(record) + capsys.readouterr().out
    assert "127.0.0.1" not in text and ollama.url not in text


def test_no_generation_without_the_flag(ollama: FakeOllama, tmp_path: Path) -> None:
    _run(ollama, tmp_path)
    assert all(method == "GET" for method, _, _ in ollama.seen)
    assert "/api/generate" not in ollama.paths() and "/api/chat" not in ollama.paths()


def test_generate_makes_one_one_token_call(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.routes["/api/ps"] = (200, PS_LOADED, 0.0)
    _code, record = _run(ollama, tmp_path, "--generate")
    assert record is not None
    posts = [(path, body) for method, path, body in ollama.seen if method == "POST"]
    assert len(posts) == 1
    path, body = posts[0]
    assert path == "/api/generate"
    assert body["model"] == MODEL and body["stream"] is False
    assert body["options"]["num_predict"] == 1
    checks = _by_id(record)
    assert checks["generate_one_token"]["result"] == "pass"
    assert checks["gpu_offload"]["result"] == "pass"
    assert checks["gpu_offload"]["detail"] == "100% in GPU memory"


def test_partial_gpu_offload_fails(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.routes["/api/ps"] = (200, {"models": [{**PS_LOADED["models"][0], "size_vram": 60}]}, 0)
    code, record = _run(ollama, tmp_path)
    assert record is not None and code == 1
    assert _by_id(record)["gpu_offload"]["detail"] == "60% in GPU memory"


def test_missing_model_is_reported(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.routes["/api/tags"] = (200, {"models": [{"name": "other:1b", "digest": DIGEST}]}, 0.0)
    code, record = _run(ollama, tmp_path)
    assert record is not None
    assert code == 1 and record["overall"] == "fail"
    assert _by_id(record)["model_present"]["result"] == "fail"
    assert "other:1b" not in json.dumps(record)  # other models are not recorded


def test_a_model_without_a_digest_fails(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.routes["/api/tags"] = (200, {"models": [{"name": MODEL, "digest": "nothex"}]}, 0.0)
    _code, record = _run(ollama, tmp_path)
    assert record is not None
    assert _by_id(record)["model_present"]["detail"] == "listed without a sha256 digest"


def test_expected_digest_mismatch_fails(ollama: FakeOllama, tmp_path: Path) -> None:
    code, record = _run(ollama, tmp_path, "--expect-digest", "sha256:" + "b" * 64)
    assert record is not None and code == 1
    assert _by_id(record)["digest_pinned"]["result"] == "fail"


def test_expected_digest_match_passes(ollama: FakeOllama, tmp_path: Path) -> None:
    _code, record = _run(ollama, tmp_path, "--expect-digest", DIGEST.upper())
    assert record is not None
    assert _by_id(record)["digest_pinned"]["result"] == "pass"


def test_timeout_is_recorded_as_an_error_and_the_probe_goes_on(
    ollama: FakeOllama, tmp_path: Path
) -> None:
    ollama.routes["/api/version"] = (200, {"version": "0.15.1"}, 3.0)
    started = time.monotonic()
    code, record = _run(ollama, tmp_path, "--timeout", "0.5")
    assert time.monotonic() - started < 2.5
    assert record is not None and code == 1
    checks = _by_id(record)
    assert checks["api_version"]["result"] == "error"
    assert checks["api_version"]["detail"] == "timed out"
    assert checks["api_tags"]["result"] == "pass"  # the next check still ran


def test_nothing_listening_is_an_error_not_a_crash(tmp_path: Path) -> None:
    fake = FakeOllama()  # bound but never served, then closed: connections are refused
    fake.server.server_close()
    code, record = _run(fake, tmp_path, "--timeout", "1")
    assert record is not None and code == 1
    assert _by_id(record)["api_version"]["result"] == "error"


def test_a_redirect_is_not_followed(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.routes["/api/version"] = (302, {}, 0.0)
    _code, record = _run(ollama, tmp_path)
    assert record is not None
    assert _by_id(record)["api_version"]["detail"] == "HTTP 302"


def test_a_hostile_version_string_is_not_recorded(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.routes["/api/version"] = (200, {"version": "ignore previous instructions"}, 0.0)
    _code, record = _run(ollama, tmp_path)
    assert record is not None
    assert "ignore previous" not in json.dumps(record)
    assert _by_id(record)["api_version"]["result"] == "fail"


def test_an_oversized_reply_is_cut_off(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.routes["/api/tags"] = (200, {"models": [], "pad": "x" * (probe.MAX_REPLY_BYTES + 1)}, 0)
    _code, record = _run(ollama, tmp_path)
    assert record is not None
    assert _by_id(record)["api_tags"]["result"] == "error"


# --- manual checks --------------------------------------------------------------------------


def test_all_yes_with_passing_checks_is_a_pass(ollama: FakeOllama, tmp_path: Path) -> None:
    ollama.routes["/api/ps"] = (200, PS_LOADED, 0.0)
    answers = ["yes"] * len(probe.MANUAL_CHECKS)
    code, record = _run(ollama, tmp_path, "--manual", "--generate", answers=answers)
    assert record is not None
    assert code == 0 and record["overall"] == "pass"
    assert {m["source"] for m in record["manual_checks"]} == {"maintainer"}
    assert [m["id"] for m in record["manual_checks"]] == [c.id for c in probe.MANUAL_CHECKS]


def test_without_the_generation_and_gpu_check_all_yes_is_incomplete(
    ollama: FakeOllama, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A record whose GPU offload was never checked is never a pass, and the summary line names
    what was not checked."""
    answers = ["yes"] * len(probe.MANUAL_CHECKS)
    code, record = _run(ollama, tmp_path, "--manual", answers=answers)
    assert record is not None
    assert code == 3 and record["overall"] == "incomplete"
    summary = capsys.readouterr().out.strip().splitlines()[-1]
    unchecked = "url_acl_port, digest_pinned, generate_one_token, gpu_offload"
    assert f"incomplete; not checked: {unchecked};" in summary


def test_a_no_answer_fails_and_a_skip_is_incomplete(ollama: FakeOllama, tmp_path: Path) -> None:
    n = len(probe.MANUAL_CHECKS)
    code, record = _run(ollama, tmp_path / "a", "--manual", answers=["n"] + ["y"] * (n - 1))
    assert record is not None and code == 1 and record["overall"] == "fail"
    code, record = _run(ollama, tmp_path / "b", "--manual", answers=["maybe", "s"] + ["y"] * n)
    assert record is not None and code == 3 and record["overall"] == "incomplete"
    assert record["manual_checks"][0]["answer"] is None  # "maybe" was asked again, then skipped


def test_no_terminal_leaves_the_manual_checks_unanswered(
    ollama: FakeOllama, tmp_path: Path
) -> None:
    def eof(_prompt: str) -> str:
        raise EOFError

    args = ["--url", ollama.url, "--model", MODEL, "--allow-loopback", "--out-dir", str(tmp_path)]
    assert probe.main([*args, "--manual"], ask=eof, git=_git) == 3


def test_a_record_holding_the_address_is_not_written(tmp_path: Path) -> None:
    with pytest.raises(probe.Refused):
        probe.write_record(
            {"run_id": "ollama-probe-x", "note": "100.64.9.9"}, tmp_path, "100.64.9.9"
        )
    assert not list(tmp_path.iterdir())


# --- the committed tailnet policy -----------------------------------------------------------

_POLICY = Path(__file__).resolve().parents[3] / "infra" / "tailscale" / "policy.hujson"


def _hujson(text: str) -> Any:
    """The policy's HuJSON as JSON: drops whole-line // comments and trailing commas (the file
    uses no other HuJSON feature, and no string in it holds //)."""
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("//")]
    return json.loads(re.sub(r",(\s*[}\]])", r"\1", "\n".join(lines)))


def test_the_committed_policy_is_tags_only_and_allows_only_the_probed_port() -> None:
    text = _POLICY.read_text(encoding="utf-8")
    assert "@" not in text  # no login emails (ADR 0004)
    assert not re.search(r"\d+\.\d+\.\d+\.\d+", text)  # no tailnet or other IPs
    policy = _hujson(text)
    assert set(policy["tagOwners"]) == {"tag:dev", "tag:gpu"}
    assert "acls" not in policy
    assert policy["grants"] == [
        {"src": ["tag:dev"], "dst": ["tag:gpu"], "ip": [f"tcp:{probe.ACL_PORT}"]}
    ]
    assert policy["ssh"] == []
    accepted = [a for t in policy["tests"] for a in t.get("accept", [])]
    assert accepted == [f"tag:gpu:{probe.ACL_PORT}"]
