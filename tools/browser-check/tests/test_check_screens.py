"""The harness against fixture pages with known failures (conftest.py serves them)."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from urllib.parse import urljoin

import check_screens as cs
import pytest
from playwright.sync_api import Browser


def run_screen(browser: Browser, base_url: str, path: str, dark: bool = True) -> cs.Screen:
    light = cs.new_context(browser, "light")
    dark_ctx = cs.new_context(browser, "dark") if dark else None
    screen = cs.Screen(path, urljoin(base_url, path), "app")
    try:
        page = cs.check_screen(light, dark_ctx, screen, None)
        if page is not None:
            page.close()
    finally:
        light.close()
        if dark_ctx is not None:
            dark_ctx.close()
    return screen


def status(screen: cs.Screen, name: str) -> str:
    found = [c.status for c in screen.checks if c.name == name]
    assert found, f"no check {name!r} in {[c.name for c in screen.checks]}"
    return found[0]


def test_good_page_passes(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/good.html")
    assert screen.ok, screen.failures()
    assert screen.http_status == 200
    for name in (
        "one h1",
        "main landmark",
        "inputs have an accessible name",
        "images have alt",
        "images load",
        "status not colour-only",
        "Tab moves focus",
        "visible focus indicator",
        "dark mode applies",
    ):
        assert status(screen, name) == "pass", name
    assert len(screen.facts["focus_order"]) >= 3
    # L5: tag, id, role and type only; never the element's text or label.
    assert all(
        re.fullmatch(r"[a-z0-9-]+(#[\w-]+)?(\[role=[\w-]+\])?(\[type=[\w-]+\])?", e)
        for e in screen.facts["focus_order"]
    ), screen.facts["focus_order"]


def test_console_error_fails(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/console_error.html", dark=False)
    assert not screen.ok
    assert any("boom from the fixture" in m for m in screen.console_errors)


def test_page_error_fails(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/page_error.html", dark=False)
    assert not screen.ok
    assert any("uncaught in the fixture" in m for m in screen.page_errors)


def test_unlabeled_input_fails(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/unlabeled.html", dark=False)
    assert status(screen, "inputs have an accessible name") == "fail"
    assert not screen.ok
    detail = next(c.detail for c in screen.checks if c.name == "inputs have an accessible name")
    assert "nolabel" in detail and "input#q" not in detail  # the labelled one passes


def test_no_focus_indicator_fails(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/no_focus.html", dark=False)
    assert status(screen, "Tab moves focus") == "pass"
    assert status(screen, "visible focus indicator") == "fail"
    assert not screen.ok


def test_missing_alt_fails(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/no_alt.html", dark=False)
    assert status(screen, "images have alt") == "fail"


@pytest.mark.parametrize(
    ("page", "check"), [("/two_h1.html", "one h1"), ("/no_main.html", "main landmark")]
)
def test_landmarks_fail(browser: Browser, base_url: str, page: str, check: str) -> None:
    screen = run_screen(browser, base_url, page, dark=False)
    assert status(screen, check) == "fail"
    assert not screen.ok


def test_colour_only_status_fails(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/colour_only.html", dark=False)
    assert status(screen, "status not colour-only") == "fail"
    detail = next(c.detail for c in screen.checks if c.name == "status not colour-only")
    assert "text-danger" in detail and "empty status cell" in detail


def test_5xx_subrequest_fails(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/server_error.html", dark=False)
    assert any(r["status"] == 500 for r in screen.error_responses)
    assert any("500" in f for f in screen.failures())


def test_5xx_page_fails(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/boom", dark=False)
    assert screen.http_status == 500
    assert status(screen, "http status") == "fail"


def test_broken_image_fails(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/broken_image.html", dark=False)
    assert status(screen, "images load") == "fail"
    assert any(r["status"] == 404 for r in screen.error_responses)


def test_dark_mode_without_change_fails(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/no_dark.html")
    assert status(screen, "dark mode applies") == "fail"


def test_sign_in_redirect_is_recorded_not_checked(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/private")
    assert screen.sign_in_required
    assert screen.ok  # recorded and moved on: not a failure
    assert screen.not_checked  # and not a pass either (M2)
    assert [c.name for c in screen.checks] == ["reachable without sign-in"]


def test_a_screen_with_only_skipped_checks_is_not_checked() -> None:
    """M2: skip-only interactions count as not checked; one real result is enough."""
    screen = cs.Screen("/documents", "http://127.0.0.1/documents", "interaction")
    assert screen.not_checked  # nothing at all
    screen.add("inbox j/k", None, "no inbox rows to move through")
    screen.add("review image loads", None, "the review queue is empty")
    assert screen.ok and screen.not_checked
    assert screen.skipped() == [
        "inbox j/k: no inbox rows to move through",
        "review image loads: the review queue is empty",
    ]
    screen.add("Ctrl+K palette", True)
    assert not screen.not_checked


def _inbox(browser: Browser, base_url: str, query: str = ""):
    context = cs.new_context(browser, "light")
    screen = cs.Screen("/documents", urljoin(base_url, "/documents" + query), "interaction")
    page = context.new_page()
    cs.Watch(page, screen)
    assert cs.open_screen(page, screen)
    cs._blur(page)
    return context, page, screen


def test_interactions_pass_on_a_working_inbox(browser: Browser, base_url: str) -> None:
    context, page, screen = _inbox(browser, base_url)
    try:
        cs.check_inbox_jk(page, screen)
        cs._blur(page)
        cs.check_palette(page, screen)
        cs.check_help(page, screen)
        cs.check_upload_zone(page, screen)
        cs.check_review_image(page, screen, allow_writes=False)
        cs.check_go_runs(page, screen)
    finally:
        context.close()
    for name in (
        "inbox j/k",
        "Ctrl+K palette",
        "? opens help",
        "upload: Choose files button",
        "upload: drop zone",
        "g u goes to /runs",
    ):
        assert status(screen, name) == "pass", (name, screen.checks)
    assert status(screen, "review image loads") == "skip"  # a claim is a write
    assert screen.ok, screen.failures()


def test_interactions_fail_without_handlers(browser: Browser, base_url: str) -> None:
    context, page, screen = _inbox(browser, base_url, "?broken")
    try:
        cs.check_inbox_jk(page, screen)
        cs.check_palette(page, screen)
        cs.check_help(page, screen)
        cs.check_go_runs(page, screen)
    finally:
        context.close()
    for name in ("inbox j/k", "Ctrl+K palette", "? opens help", "g u goes to /runs"):
        assert status(screen, name) == "fail", (name, screen.checks)


def test_missing_upload_button_fails(browser: Browser, base_url: str) -> None:
    context = cs.new_context(browser, "light")
    screen = cs.Screen("/good.html", urljoin(base_url, "/good.html"), "interaction")
    page = context.new_page()
    try:
        assert cs.open_screen(page, screen)
        cs.check_upload_zone(page, screen)
        cs.check_palette(page, screen)
    finally:
        context.close()
    assert status(screen, "upload: Choose files button") == "fail"
    assert status(screen, "Ctrl+K palette") == "fail"


def test_document_links_and_data_note(browser: Browser, base_url: str) -> None:
    context, page, _ = _inbox(browser, base_url)
    try:
        assert cs.document_links(page, 2) == ["/documents/a1", "/documents/a2"]
        assert cs.inbox_data_note(page) == {
            "inbox_rows_first_page": 3,
            "cord_named_rows": 2,
            "all_cord_named": False,
        }
    finally:
        context.close()


def test_cord_upload_file_matches_the_committed_hash() -> None:
    if not cs.CORD_RAW.exists() and "INTAKE_EVALS_CORD_DIR" not in os.environ:
        pytest.skip("CORD v2 snapshot not fetched on this machine")
    path = cs.cord_upload_file()
    assert cs.CORD_NAME.match(path.name)


def test_cord_upload_file_refuses_unlisted_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    revision = json.loads(cs.CORD_HASHES.read_text(encoding="utf-8"))["revision"]
    images = tmp_path / revision / "dev" / "images"
    images.mkdir(parents=True)
    (images / "cord-v2-dev-0000.png").write_bytes(b"not the dataset's bytes")
    monkeypatch.setenv("INTAKE_EVALS_CORD_DIR", str(tmp_path / revision))
    with pytest.raises(FileNotFoundError):
        cs.cord_upload_file()
