"""main(): the record, the exit code and the interactions, against the fixture server.

A separate module: main() starts its own Playwright, so the module-scoped browser of the other
tests must be closed first.
"""

from __future__ import annotations

import json
import socket
from pathlib import Path

import check_screens as cs
import pytest
from playwright.sync_api import Error as PlaywrightError


@pytest.fixture(autouse=True)
def _no_api_and_a_short_hidden_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """main() runs every interaction: no API stands behind the fixture server (the provider
    check is a skip, whatever runs on this machine's port 8000), and the hidden-tab check waits
    past the stand-in's 1 s poll, not the app's 15 s."""
    monkeypatch.setattr(cs, "_ready", lambda api, hint=True: (None, "no API in these tests"))
    monkeypatch.setattr(cs, "HIDDEN_WAIT_MS", 2_000)
    monkeypatch.setattr(cs, "SHOWN_WAIT_MS", 3_000)


def _record(folder: Path) -> dict:
    files = list(folder.glob("browser-check-*.json"))
    assert len(files) == 1
    return json.loads(files[0].read_text(encoding="utf-8"))


def test_main_writes_a_record_and_exits_0(base_url: str, tmp_path: Path) -> None:
    code = cs.main(
        [
            "--web-url",
            base_url,
            "--screens",
            "/good.html",
            "--no-interactions",
            "--record-dir",
            str(tmp_path / "runs"),
            "--screenshot-dir",
            str(tmp_path / "shots"),
        ]
    )
    assert code == 0
    record = _record(tmp_path / "runs")
    assert record["label"] == "browser smoke, not an accessibility audit"
    assert record["ok"] is True and record["error"] is None
    assert record["summary"] == {
        "screens": 1,
        "passed": 1,
        "failed": 0,
        "not_checked": 0,
        "skipped_checks": 0,
    }
    assert record["chrome_version"]
    assert record["viewport"] == {"width": 1280, "height": 800}
    assert isinstance(record["dirty"], bool) and len(record["commit"]) == 40
    # Follow-ups 523 and 612: tracked changes and untracked paths kept apart, by the shared rule.
    assert record["record_version"] == 10
    assert record["tree_verified"] is True and isinstance(record["dirty_tracked"], bool)
    assert isinstance(record["untracked_count"], int)
    assert "untracked" not in record  # no untracked path that is not a record is named
    assert "untracked_run_records" not in record
    assert all(cs.shared_tree.is_record(p) for p in record["untracked_records"])
    shots = list((tmp_path / "shots").rglob("*.png"))
    assert sorted(p.name for p in shots) == ["app-good-html-dark.png", "app-good-html-light.png"]


def test_a_screen_redirected_to_sign_in_is_not_a_pass(
    base_url: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """M2: a sign-in redirect is no failure, but nothing on it was checked: ok is false, it is
    counted as not checked, the skip is named on the console, and the exit code is 3."""
    code = cs.main(
        [
            "--web-url",
            base_url,
            "--screens",
            "/good.html",
            "/private",
            "--no-interactions",
            "--no-screenshots",
            "--record-dir",
            str(tmp_path),
        ]
    )
    assert code == 3
    record = _record(tmp_path)
    assert record["ok"] is False
    assert record["summary"] == {
        "screens": 2,
        "passed": 1,
        "failed": 0,
        "not_checked": 1,
        "skipped_checks": 1,
    }
    private = record["screens"][1]
    assert private["sign_in_required"] is True and private["not_checked"] is True
    assert private["ok"] is True  # not a failure: the exit code says "not checked" instead
    out = capsys.readouterr().out
    assert "SKIP app         /private" in out
    assert "~ skipped reachable without sign-in: redirected to /sign-in" in out


def test_a_run_where_every_screen_redirects_never_exits_0(base_url: str, tmp_path: Path) -> None:
    """M2: zero real checks is not a pass."""
    code = cs.main(
        [
            "--web-url",
            base_url,
            "--screens",
            "/private",
            "--no-interactions",
            "--no-screenshots",
            "--record-dir",
            str(tmp_path),
        ]
    )
    record = _record(tmp_path)
    assert (code, record["ok"], record["summary"]["passed"]) == (3, False, 0)


def test_main_exits_1_on_a_failing_screen(base_url: str, tmp_path: Path) -> None:
    code = cs.main(
        [
            "--web-url",
            base_url,
            "--screens",
            "/good.html",
            "/console_error.html",
            "--no-interactions",
            "--no-screenshots",
            "--record-dir",
            str(tmp_path),
        ]
    )
    assert code == 1
    record = _record(tmp_path)
    assert record["ok"] is False
    assert record["summary"] == {
        "screens": 2,
        "passed": 1,
        "failed": 1,
        "not_checked": 0,
        "skipped_checks": 0,
    }
    assert record["screenshot_dir"] is None


def test_main_runs_interactions_against_the_stand_in(base_url: str, tmp_path: Path) -> None:
    code = cs.main(
        [
            "--web-url",
            base_url,
            "--screens",
            "/good.html",
            "--no-screenshots",
            "--record-dir",
            str(tmp_path),
        ]
    )
    record = _record(tmp_path)
    interaction = [s for s in record["screens"] if s["build"] == "interaction"]
    assert len(interaction) == 1
    names = {c["name"]: c["status"] for c in interaction[0]["checks"]}
    assert names["inbox j/k"] == "pass" and names["g u goes to /runs"] == "pass"
    assert names["upload: one CORD dev PNG"] == "skip"
    assert code == 0, record["screens"]


def test_a_playwright_error_in_one_interaction_fails_that_check_and_the_rest_run(
    base_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M3: a click that times out (here: a fake raising Playwright's error) fails its own check;
    the checks after it still run and the record is written."""

    def broken(page: object, screen: object) -> None:
        raise PlaywrightError("Timeout 30000ms exceeded.\n=== logs ===\nwaiting for locator")

    monkeypatch.setattr(cs, "check_palette", broken)
    code = cs.main(
        [
            "--web-url",
            base_url,
            "--screens",
            "/good.html",
            "--no-screenshots",
            "--record-dir",
            str(tmp_path),
        ]
    )
    assert code == 1
    [interaction] = [s for s in _record(tmp_path)["screens"] if s["build"] == "interaction"]
    checks = {c["name"]: c for c in interaction["checks"]}
    assert checks["Ctrl+K palette"]["status"] == "fail"
    assert checks["Ctrl+K palette"]["detail"] == "Error: Timeout 30000ms exceeded."
    assert checks["g u goes to /runs"]["status"] == "pass"


def test_a_playwright_error_on_one_screen_fails_it_and_the_next_is_checked(
    base_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M3, per screen in check_build."""
    real = cs.static_checks

    def static(page: object, screen: cs.Screen) -> dict:
        if screen.path == "/console_error.html":
            raise PlaywrightError("Target page, context or browser has been closed")
        return real(page, screen)  # type: ignore[arg-type]

    monkeypatch.setattr(cs, "static_checks", static)
    code = cs.main(
        [
            "--web-url",
            base_url,
            "--screens",
            "/console_error.html",
            "/good.html",
            "--no-interactions",
            "--no-screenshots",
            "--record-dir",
            str(tmp_path),
        ]
    )
    record = _record(tmp_path)
    first, second = record["screens"]
    assert code == 1 and first["ok"] is False and second["ok"] is True
    assert {
        "name": "screen checks completed",
        "status": "fail",
        "detail": "Error: Target page, context or browser has been closed",
    } in first["checks"]


def test_an_unexpected_error_writes_a_partial_record_and_exits_2(
    base_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M3: anything else breaking the run keeps the screens already checked, with `error`."""

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("interactions broke")

    monkeypatch.setattr(cs, "run_interactions", boom)
    code = cs.main(
        [
            "--web-url",
            base_url,
            "--screens",
            "/good.html",
            "--no-screenshots",
            "--record-dir",
            str(tmp_path),
        ]
    )
    record = _record(tmp_path)
    assert code == 2 and record["ok"] is False
    assert record["error"] == "RuntimeError: interactions broke"
    assert [s["path"] for s in record["screens"]] == ["/good.html"]
    assert record["screens"][0]["ok"] is True


def test_an_unreachable_web_app_is_a_setup_error_without_a_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """L7: the first navigation refused (nothing listens on the port) is exit 2, no record."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    code = cs.main(
        [
            "--web-url",
            f"http://127.0.0.1:{port}",
            "--screens",
            "/",
            "/runs",
            "--no-screenshots",
            "--record-dir",
            str(tmp_path),
        ]
    )
    assert code == 2
    assert not list(tmp_path.glob("browser-check-*.json"))
    assert "ERR_CONNECTION_REFUSED" in capsys.readouterr().err


def test_exit_codes() -> None:
    def record(failed: int = 0, not_checked: int = 0, error: str | None = None) -> dict:
        return {"error": error, "summary": {"failed": failed, "not_checked": not_checked}}

    assert cs.exit_code(record()) == 0
    assert cs.exit_code(record(not_checked=1)) == 3
    assert cs.exit_code(record(failed=1, not_checked=1)) == 1
    assert cs.exit_code(record(failed=1, error="RuntimeError: x")) == 2
