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
        "tables fit their box",
        "no word broken inside a table cell",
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
        cs.check_inbox_row_in_view(page, screen)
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
        "inbox j keeps the row in view",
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


def test_a_table_wider_than_its_box_fails(browser: Browser, base_url: str) -> None:
    """Follow-up 332's /design row: the SHA-256 column clipped by the table's scroll box."""
    screen = run_screen(browser, base_url, "/table_clipped.html", dark=False)
    assert status(screen, "tables fit their box") == "fail"
    detail = next(c.detail for c in screen.checks if c.name == "tables fit their box")
    assert detail.startswith("table 1 (") and "200px box" in detail
    assert "0123456789ab" not in detail  # places, never cell text
    assert status(screen, "no word broken inside a table cell") == "pass"


def test_a_word_broken_inside_a_cell_fails(browser: Browser, base_url: str) -> None:
    """Follow-up 522's /runs model name split mid-word; a break at the name's own hyphen (table
    2) and visually hidden text don't count."""
    screen = run_screen(browser, base_url, "/word_broken.html", dark=False)
    assert status(screen, "no word broken inside a table cell") == "fail"
    detail = next(c.detail for c in screen.checks if c.name == "no word broken inside a table cell")
    assert detail == 'broken across lines: table 1 row 1 column "Model"', detail
    assert "baseline" not in detail


def test_j_walk_passes_when_the_row_is_scrolled_clear_of_the_panel(
    browser: Browser, base_url: str
) -> None:
    context, page, screen = _inbox(browser, base_url, "?long")
    try:
        cs.check_inbox_row_in_view(page, screen)
    finally:
        context.close()
    assert status(screen, "inbox j keeps the row in view") == "pass", screen.checks
    assert "rows 1 to 60 of 60" in screen.checks[-1].detail


def test_j_walk_fails_when_the_row_ends_under_a_sticky_panel(
    browser: Browser, base_url: str
) -> None:
    """Follow-up 521: focus() alone scrolls the row to the window's bottom, under the panel."""
    context, page, screen = _inbox(browser, base_url, "?long&covered")
    try:
        cs.check_inbox_row_in_view(page, screen)
    finally:
        context.close()
    assert status(screen, "inbox j keeps the row in view") == "fail"
    assert "under aside (sticky)" in screen.checks[-1].detail


def test_j_walk_fails_without_handlers(browser: Browser, base_url: str) -> None:
    context, page, screen = _inbox(browser, base_url, "?broken")
    try:
        cs.check_inbox_row_in_view(page, screen)
    finally:
        context.close()
    assert status(screen, "inbox j keeps the row in view") == "fail"


def test_tree_state_keeps_tracked_changes_and_untracked_paths_apart() -> None:
    """Follow-up 523: an earlier run's untracked record alone doesn't make a clean tree dirty."""
    record_only = "?? docs/runs/browser-check-20261228-071506-935c.json\0"
    assert cs.tree_state(record_only) == {
        "tree_verified": True,
        "dirty": False,
        "dirty_tracked": False,
        "untracked_count": 1,
        "untracked_other_count": 0,
        "untracked_run_records": ["docs/runs/browser-check-20261228-071506-935c.json"],
    }
    assert cs.tree_state("") == {
        "tree_verified": True,
        "dirty": False,
        "dirty_tracked": False,
        "untracked_count": 0,
        "untracked_other_count": 0,
        "untracked_run_records": [],
    }
    # A modified tracked file (leading space kept), and a rename whose source path follows.
    modified = " M apps/web/src/app/runs/tables.tsx\0R  new.py\0old.py\0?? docs/runs/r.json\0"
    state = cs.tree_state(modified)
    assert state["dirty"] is True and state["dirty_tracked"] is True
    assert state["untracked_count"] == 1  # old.py is a rename source, not a path
    # An untracked file outside docs/runs/ is new code or data: dirty, but not dirty_tracked.
    stray = cs.tree_state("?? tools/browser-check/new_check.py\0?? docs/runs/r.json\0")
    assert stray["dirty"] is True and stray["dirty_tracked"] is False
    assert stray["untracked_run_records"] == ["docs/runs/r.json"]
    assert stray["untracked_other_count"] == 1


def test_tree_state_names_no_untracked_path_outside_run_records() -> None:
    """Negative: a stray local file name (a note, a document-derived name) never reaches a
    record that may be published; only its count does."""
    state = cs.tree_state("?? notes/private receipt 2026.txt\0?? docs/runs/r.json\0")
    assert "private receipt" not in json.dumps(state)
    assert state["untracked_other_count"] == 1 and state["dirty"] is True


def test_tree_state_when_git_fails_is_unknown_not_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative: with git missing the record says the tree was not checked, never `dirty: false`."""

    def no_git(*_args: object, **_kwargs: object) -> object:
        raise FileNotFoundError("git")

    monkeypatch.setattr(cs.subprocess, "run", no_git)
    assert cs.git_status() is None
    state = cs.tree_state(None)
    assert state["tree_verified"] is False
    assert state["dirty"] is None and state["dirty_tracked"] is None


def test_tree_state_caps_the_run_record_list() -> None:
    many = "".join(f"?? docs/runs/r{i:03}.json\0" for i in range(cs.MAX_UNTRACKED + 5))
    state = cs.tree_state(many)
    assert state["untracked_count"] == cs.MAX_UNTRACKED + 5
    assert len(state["untracked_run_records"]) == cs.MAX_UNTRACKED
    assert state["dirty"] is False


def test_an_unreadable_key_hint_fails_in_each_theme(browser: Browser, base_url: str) -> None:
    """Follow-up 520: a <kbd> drawn in its button's text colour on its own background."""
    screen = run_screen(browser, base_url, "/kbd_unreadable.html")
    for theme in ("light", "dark"):
        name = f"key hints readable ({theme})"
        assert status(screen, name) == "fail"
        detail = next(c.detail for c in screen.checks if c.name == name)
        assert detail.startswith("below 3:1: kbd in button[type=button] 1.0")
        assert ";" not in detail  # the hint with its own colour passes


def test_the_good_page_has_readable_key_hints(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/good.html")
    assert status(screen, "key hints readable (light)") == "pass"
    assert status(screen, "key hints readable (dark)") == "pass"
