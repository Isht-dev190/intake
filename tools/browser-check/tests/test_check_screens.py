"""The harness against fixture pages with known failures (conftest.py serves them)."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from urllib.parse import urljoin

import a11y_checks as a11y
import check_screens as cs
import conftest
import pytest
from playwright.sync_api import Browser

REPO = Path(__file__).resolve().parents[3]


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
    assert set(screen.facts["focus_indicators"]) == {"none"}


@pytest.mark.parametrize(
    ("page", "kind"), [("/focus_border.html", "border"), ("/focus_background.html", "background")]
)
def test_a_border_or_background_focus_style_passes_the_8_stop_check(
    browser: Browser, base_url: str, page: str, kind: str
) -> None:
    """The 8-stop check judges by the Tab walk's rule (a11y_checks.INDICATOR_JS): a border or a
    background change counts, and its kind is recorded per stop."""
    screen = run_screen(browser, base_url, page, dark=False)
    assert status(screen, "visible focus indicator") == "pass", screen.checks
    order, kinds = screen.facts["focus_order"], screen.facts["focus_indicators"]
    assert len(order) == len(kinds) == 5  # 2 header links, the field, the button, the link
    assert set(kinds) == {kind}, kinds
    words = next(c.detail for c in screen.checks if c.name == "visible focus indicator")
    assert words == f"5 of 5 show one; {kind} 5"


@pytest.mark.parametrize(
    ("page", "kind"),
    [
        ("/focus_colour.html", "text colour or underline only"),
        ("/focus_faint_background.html", "background (1.00:1)"),  # review M1: #fff to #fefefe
        ("/focus_faint_border.html", "border (1.00:1)"),  # review M1: a 1 px border, the same
        ("/focus_clear_outline.html", "none"),  # review M2: outline 2px solid transparent
        ("/focus_clear_shadow.html", "none"),  # review M2: box-shadow in rgba(0,0,0,0)
        ("/focus_current_border.html", "text colour or underline only"),  # review L2
    ],
)
def test_a_focus_style_that_shows_nothing_fails_both_focus_checks(
    browser: Browser, base_url: str, page: str, kind: str
) -> None:
    """Negatives for the shared rule: a text colour or underline alone, a border or background
    change under 3:1 (named with its ratio), a transparent outline or box-shadow, and a
    currentColor border that only follows the text colour. Both the 8-stop check and the Tab
    walk fail, with the same kind."""
    screen = run_screen(browser, base_url, page, dark=False)
    assert status(screen, "visible focus indicator") == "fail"
    assert set(screen.facts["focus_indicators"]) == {kind}, screen.facts["focus_indicators"]
    words = next(c.detail for c in screen.checks if c.name == "visible focus indicator")
    assert f"button[type=button] ({kind})" in words, words
    assert status(screen, a11y.TAB_INDICATOR_CHECK) == "fail"
    walked = {s["indicator"] for s in screen.facts["tab_walk"]["main_stops"]}
    assert walked == {kind}, walked


def test_a_stop_removed_once_focus_moved_on_fails_as_removed(
    browser: Browser, base_url: str
) -> None:
    """Review L3: a stop the page replaced after focus left it (a re-render) can't be compared;
    the 8-stop check says so, as the Tab walk does, and fails."""
    screen = run_screen(browser, base_url, "/focus_replaced.html", dark=False)
    assert status(screen, "visible focus indicator") == "fail"
    kinds = screen.facts["focus_indicators"]
    assert kinds[:2] == ["outline", "outline"], kinds  # the header's links stay
    # The field and the button, replaced when focus landed on the next stop (the last link
    # stays: focus leaves the page from it, landing on nothing in main).
    assert kinds[2:4] == ["element removed after focus"] * 2, kinds
    words = next(c.detail for c in screen.checks if c.name == "visible focus indicator")
    assert "input#q[type=search] (element removed after focus)" in words


def test_the_focus_checks_start_with_the_pointer_out_of_the_way(
    browser: Browser, base_url: str
) -> None:
    """Review L4: a hover style left by an earlier check's pointer would be read as focused
    and unfocused alike; both focus checks first move the mouse to (0, 0)."""
    moves: list[tuple[float, float]] = []
    context = cs.new_context(browser, "light")
    try:
        page = context.new_page()
        page.goto(urljoin(base_url, "/focus_border.html"))
        original = page.mouse.move
        page.mouse.move = lambda x, y, **kw: (moves.append((x, y)), original(x, y, **kw))[1]  # type: ignore[method-assign]
        screen = cs.Screen("/focus_border.html", page.url, "app")
        cs.focus_checks(page, screen)
        a11y.tab_walk(page, screen)
    finally:
        context.close()
    assert moves == [(0, 0), (0, 0)]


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


REC = "docs/runs/browser-check-20261228-071506-935c.json"
REC2 = "docs/runs/e2e-20261227-195555-911-ff1b.json"


def test_tree_state_keeps_tracked_changes_and_untracked_paths_apart() -> None:
    """Follow-up 523: an earlier run's untracked record alone doesn't make a clean tree dirty."""
    assert cs.tree_state(f"?? {REC}\0") == {
        "tree_verified": True,
        "dirty": False,
        "dirty_tracked": False,
        "untracked_count": 1,
        "untracked_other_count": 0,
        "untracked_records": [REC],
    }
    assert cs.tree_state("") == {
        "tree_verified": True,
        "dirty": False,
        "dirty_tracked": False,
        "untracked_count": 0,
        "untracked_other_count": 0,
        "untracked_records": [],
    }
    # A modified tracked file (leading space kept), and a rename whose source path follows.
    modified = f" M apps/web/src/app/runs/tables.tsx\0R  new.py\0old.py\0?? {REC}\0"
    state = cs.tree_state(modified)
    assert state["dirty"] is True and state["dirty_tracked"] is True
    assert state["untracked_count"] == 1  # old.py is a rename source, not a path
    # An untracked file outside the record folders is new code or data: dirty, not tracked.
    stray = cs.tree_state(f"?? tools/browser-check/new_check.py\0?? {REC}\0")
    assert stray["dirty"] is True and stray["dirty_tracked"] is False
    assert stray["untracked_records"] == [REC]
    assert stray["untracked_other_count"] == 1


def test_tree_state_is_the_shared_rule_of_intake_evals() -> None:
    """Follow-up 612: the browser check reads the tree by `intake_evals.tree_state`, the rule
    every other recorder uses, so the two can't drift apart again."""
    samples = [
        "",
        f"?? {REC}\0?? {REC2}\0",
        "?? docs/incidents/fault-drill-20261225-062043.md\0",
        "?? docs/runs/notes.json\0?? docs/runs/sub/eval-20261227-161641-598-2228.json\0",
        f" M README.md\0R  a.py\0b.py\0?? {REC}\0",
        None,
    ]
    for sample in samples:
        block = cs.shared_tree.tree_state(sample)
        state = cs.tree_state(sample)
        assert state == {
            "tree_verified": block["verified"],
            "dirty": block["dirty"],
            "dirty_tracked": block["dirty_tracked"],
            "untracked_count": block["untracked_count"],
            "untracked_other_count": block["untracked_other_count"],
            "untracked_records": block["untracked_records"],
        }
    assert cs.TREE_STATE_FILE.is_file()
    assert cs.MAX_UNTRACKED == cs.shared_tree.MAX_NAMED
    assert cs.RECORD_VERSION == 10


def test_tree_state_counts_a_stray_file_in_docs_runs_as_dirty() -> None:
    """Negative (follow-up 612): only a recorder-named file directly in docs/runs/ or
    docs/incidents/ is a record. A stray file there (notes, a script, a copied config, a file in
    a subfolder) makes the tree dirty, and its name is not written to the record."""
    for stray in (
        "docs/runs/notes.json",
        "docs/runs/r.json",
        "docs/runs/fix.py",
        "docs/runs/old/browser-check-20261228-071506-935c.json",
        "docs/runs/browser-check-latest.json",
        "docs/incidents/draft.md",
    ):
        state = cs.tree_state(f"?? {stray}\0?? {REC}\0")
        assert state["dirty"] is True and state["dirty_tracked"] is False, stray
        assert state["untracked_other_count"] == 1, stray
        assert state["untracked_records"] == [REC], stray
        assert stray not in json.dumps(state), stray
    # A postmortem beside a drill record is a record too.
    postmortem = "docs/incidents/fault-drill-20261225-062043.md"
    state = cs.tree_state(f"?? {postmortem}\0")
    assert state["dirty"] is False and state["untracked_records"] == [postmortem]


def test_tree_state_names_no_untracked_path_outside_run_records() -> None:
    """Negative: a stray local file name (a note, a document-derived name) never reaches a
    record that may be published; only its count does."""
    state = cs.tree_state(f"?? notes/private receipt 2026.txt\0?? {REC}\0")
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
    assert state["untracked_count"] is None and state["untracked_records"] == []


def test_tree_state_git_status_takes_no_optional_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Follow-up 612: `git status` runs with `--no-optional-locks`, so it never takes
    `index.lock` and can't make a git command running at the same moment fail."""
    seen: list[list[str]] = []

    class Done:
        stdout = f"?? {REC}\0"

    def fake_run(args: list[str], **_kwargs: object) -> Done:
        seen.append(list(args))
        return Done()

    monkeypatch.setattr(cs.subprocess, "run", fake_run)
    assert cs.git_status() == f"?? {REC}\0"
    assert seen and seen[0][:3] == ["git", "--no-optional-locks", "status"]
    assert "-z" in seen[0] and "--untracked-files=all" in seen[0]


def test_tree_state_caps_the_run_record_list() -> None:
    many = "".join(
        f"?? docs/runs/browser-check-20261228-0715{i // 60:02}-{i % 60:02}aa.json\0"
        for i in range(cs.MAX_UNTRACKED + 5)
    )
    state = cs.tree_state(many)
    assert state["untracked_count"] == cs.MAX_UNTRACKED + 5
    assert state["untracked_other_count"] == 0
    assert len(state["untracked_records"]) == cs.MAX_UNTRACKED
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


# --- wave 23: keyboard help focus, saved views, paging, upload rows (follow-ups 91, 302, 316,
# 332, 334) ---------------------------------------------------------------------------------


def test_help_focus_passes_on_a_working_dialog(browser: Browser, base_url: str) -> None:
    context, page, screen = _inbox(browser, base_url)
    try:
        cs.check_help_focus(page, screen)
    finally:
        context.close()
    assert status(screen, "keyboard help: focus kept and returned") == "pass", screen.checks
    assert status(screen, "keyboard help: keys go no further") == "pass", screen.checks


def test_help_keys_behind_are_checked_from_the_first_row(browser: Browser, base_url: str) -> None:
    """M2 of the wave 23 review: after the j walk leaves the last row active, a j with the help
    open can't move it anyway; the check first puts the active row on row 1."""
    context, page, screen = _inbox(browser, base_url)
    try:
        for _ in range(3):
            page.keyboard.press("j")
        cs.check_help_focus(page, screen)
    finally:
        context.close()
    detail = next(c.detail for c in screen.checks if c.name == "keyboard help: keys go no further")
    assert detail == "j with the help open: active row 1 -> 1"


def test_help_focus_fails_without_handlers(browser: Browser, base_url: str) -> None:
    context, page, screen = _inbox(browser, base_url, "?broken")
    try:
        cs.check_help_focus(page, screen)
    finally:
        context.close()
    assert status(screen, "keyboard help: focus kept and returned") == "fail", screen.checks
    assert status(screen, "keyboard help: keys go no further") == "skip"  # not reached


def _views(browser: Browser, base_url: str, query: str = ""):
    context = cs.new_context(browser, "light")
    screen = cs.Screen("/views.html", urljoin(base_url, "/views.html" + query), "interaction")
    page = context.new_page()
    cs.Watch(page, screen)
    assert cs.open_screen(page, screen)
    return context, page, screen


def test_views_and_paging_pass_on_a_working_inbox(browser: Browser, base_url: str) -> None:
    context, page, screen = _views(browser, base_url)
    try:
        cs.check_views(page, screen)
        cs.check_paging(page, screen)
    finally:
        context.close()
    assert status(screen, "inbox saved views") == "pass", screen.checks
    assert status(screen, "inbox Older and Newer") == "pass", screen.checks
    detail = next(c.detail for c in screen.checks if c.name == "inbox saved views")
    assert detail == "All documents 3 rows, Needs review 1 rows, Rejected empty"


def test_a_view_listing_another_status_fails(browser: Browser, base_url: str) -> None:
    context, page, screen = _views(browser, base_url, "?wrong")
    try:
        cs.check_views(page, screen)
    finally:
        context.close()
    assert status(screen, "inbox saved views") == "fail", screen.checks


def test_a_page_without_views_fails(browser: Browser, base_url: str) -> None:
    context = cs.new_context(browser, "light")
    screen = cs.Screen("/good.html", urljoin(base_url, "/good.html"), "interaction")
    page = context.new_page()
    assert cs.open_screen(page, screen)
    try:
        cs.check_views(page, screen)
    finally:
        context.close()
    assert status(screen, "inbox saved views") == "fail"  # no Views links


def test_upload_rows_check_fails_without_handlers(
    browser: Browser, base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cs, "ROW_WAIT_MS", 500)
    context = cs.new_context(browser, "light")
    screen = cs.Screen("/documents", urljoin(base_url, "/documents?broken"), "interaction")
    try:
        cs.check_upload_rows_kept(context, base_url, screen)
    finally:
        context.close()
    assert status(screen, "upload rows kept across a move") == "fail", screen.checks
    for name in (cs.SIGN_OUT_CHECK, cs.ACCOUNT_CHECK):  # not reached, never left out
        assert status(screen, name) == "skip", screen.checks


def test_sign_out_warning_is_a_skip_when_not_signed_in(browser: Browser, base_url: str) -> None:
    context, page, screen = _inbox(browser, base_url)
    try:
        cs.check_sign_out_warning(page, screen)
    finally:
        context.close()
    assert status(screen, "sign-out warns about unsent rows") == "skip"


def test_upload_rows_kept_and_views_pass_on_the_stand_in(browser: Browser, base_url: str) -> None:
    """The stand-in inbox keeps its upload rows across `g u` and the Documents link (an in-app
    move, as the app's store does); the aborted request never leaves the browser."""
    context = cs.new_context(browser, "light")
    screen = cs.Screen("/documents", urljoin(base_url, "/documents"), "interaction")
    try:
        cs.check_upload_rows_kept(context, base_url, screen)
        page = context.new_page()
        assert cs.open_screen(page, screen)
        cs.check_views(page, screen)
        cs.check_paging(page, screen)
    finally:
        context.close()
    assert status(screen, "upload rows kept across a move") == "pass", screen.checks
    assert status(screen, "sign-out warns about unsent rows") == "skip"  # not signed in
    assert status(screen, cs.ACCOUNT_CHECK) == "skip"
    assert status(screen, cs.NOTHING_SENT_CHECK) == "pass", screen.checks
    assert status(screen, "inbox saved views") == "pass", screen.checks
    assert status(screen, "inbox Older and Newer") == "skip"  # one page


def test_only_the_aborted_upload_is_left_out_of_the_errors() -> None:
    scratch = cs.Screen("/documents", "http://x/documents", "interaction")
    scratch.failed_requests = [
        {"url": "http://x/documents/upload", "failure": "net::ERR_FAILED"},
        {"url": "http://x/other", "failure": "net::ERR_FAILED"},
    ]
    scratch.console_errors = [
        "Failed to load resource: net::ERR_FAILED (http://x/documents/upload)",
        "Failed to load resource: net::ERR_FAILED (http://x/other)",
        "TypeError: boom",
    ]
    scratch.page_errors = ["Error: page"]
    screen = cs.Screen("/documents", "http://x/documents", "interaction")
    cs._keep_errors(scratch, screen)
    assert screen.failed_requests == [{"url": "http://x/other", "failure": "net::ERR_FAILED"}]
    assert screen.console_errors == scratch.console_errors[1:]
    assert screen.page_errors == ["Error: page"]

    # Nothing aborted: an upload route's failure is kept (negative).
    none = cs.Screen("/documents", "http://x/documents", "interaction")
    none.console_errors = ["Failed to load resource: net::ERR_FAILED (http://x/documents/upload)"]
    kept = cs.Screen("/documents", "http://x/documents", "interaction")
    cs._keep_errors(none, kept)
    assert kept.console_errors == none.console_errors


def _result(browser: Browser, base_url: str, query: str = "") -> cs.Screen:
    context = cs.new_context(browser, "light")
    screen = cs.Screen("/documents/r1", urljoin(base_url, "/documents/r1" + query), "app")
    try:
        page = context.new_page()
        assert cs.open_screen(page, screen)
        cs.field_state_check(page, screen)
    finally:
        context.close()
    return screen


def test_field_states_pass_when_each_cell_names_one_state(browser: Browser, base_url: str) -> None:
    screen = _result(browser, base_url)
    assert status(screen, "field states shown in words") == "pass", screen.checks
    detail = next(c.detail for c in screen.checks if c.name == "field states shown in words")
    assert detail == "4 cells: Absent 1, Check 1, Not validated 1, Trusted 1"


def test_field_states_fail_on_a_missing_or_contradicting_mark(
    browser: Browser, base_url: str
) -> None:
    screen = _result(browser, base_url, "?bad")
    check = next(c for c in screen.checks if c.name == "field states shown in words")
    assert check.status == "fail"
    assert "Tax: Absent with a printed value" in check.detail
    assert "line 1 Price: 0 field states" in check.detail
    assert "18.000" not in check.detail and "TEA" not in check.detail  # no value in the record


def test_field_states_skip_pages_without_a_receipt(browser: Browser, base_url: str) -> None:
    context, page, screen = _inbox(browser, base_url)
    try:
        cs.field_state_check(page, screen)
    finally:
        context.close()
    assert all(c.name != "field states shown in words" for c in screen.checks)


def _rows_signed_in(browser: Browser, base_url: str, query: str) -> cs.Screen:
    conftest.POSTS.clear()
    context = cs.new_context(browser, "light")
    screen = cs.Screen("/documents", urljoin(base_url, "/documents?" + query), "interaction")
    try:
        cs.check_upload_rows_kept(context, base_url, screen)
    finally:
        context.close()
    assert conftest.POSTS == [], "a POST reached the fixture server"
    return screen


def test_sign_out_warning_and_account_panel_pass_signed_in(browser: Browser, base_url: str) -> None:
    screen = _rows_signed_in(browser, base_url, "signed-in")
    for name in (
        "upload rows kept across a move",
        cs.SIGN_OUT_CHECK,
        cs.ACCOUNT_CHECK,
        cs.NOTHING_SENT_CHECK,
    ):
        assert status(screen, name) == "pass", (name, screen.checks)
    assert screen.ok, screen.failures()


def test_an_escape_that_closes_the_whole_panel_fails(browser: Browser, base_url: str) -> None:
    """M1 of the wave 23 review: the panel's document listener ignoring a handled Escape."""
    screen = _rows_signed_in(browser, base_url, "signed-in&leaky")
    assert status(screen, cs.SIGN_OUT_CHECK) == "fail", screen.checks
    assert status(screen, cs.ACCOUNT_CHECK) == "skip"  # not reached


def test_a_panel_that_keeps_focus_on_escape_fails(browser: Browser, base_url: str) -> None:
    screen = _rows_signed_in(browser, base_url, "signed-in&sticky")
    assert status(screen, cs.SIGN_OUT_CHECK) == "pass", screen.checks
    assert status(screen, cs.ACCOUNT_CHECK) == "fail", screen.checks


def test_an_open_panel_over_the_heading_still_closes_on_an_outside_click(
    browser: Browser, base_url: str
) -> None:
    """The 2026-12-30 live run: the open account panel covered the inbox's h1, which the check
    clicked as "outside", so the click timed out (and was recorded under the upload check)."""
    screen = _rows_signed_in(browser, base_url, "signed-in&covering")
    assert status(screen, cs.ACCOUNT_CHECK) == "pass", screen.checks
    assert status(screen, "upload rows kept across a move") == "pass", screen.checks
    assert screen.ok, screen.failures()


def test_a_second_post_is_aborted_and_fails_the_no_write_check(
    browser: Browser, base_url: str
) -> None:
    screen = _rows_signed_in(browser, base_url, "extra-post")
    check = next(c for c in screen.checks if c.name == cs.NOTHING_SENT_CHECK)
    assert check.status == "fail" and "POSTs aborted in the browser: 2" in check.detail


def test_the_upload_route_is_the_apps() -> None:
    upload = (REPO / "apps" / "web" / "src" / "lib" / "upload.ts").read_text(encoding="utf-8")
    assert f'export const UPLOAD_PATH = "{cs.UPLOAD_ROUTE}";' in upload


def test_the_field_state_words_are_the_apps() -> None:
    web = REPO / "apps" / "web" / "src"
    status_ts = (web / "lib" / "status.ts").read_text(encoding="utf-8")
    for state, words in cs.FIELD_STATE_WORDS.items():
        if state == "not_validated":
            assert f'NOT_VALIDATED_MARK: Mark = {{ symbol: "·", label: "{words}"' in status_ts
        else:
            assert re.search(rf'{state}: {{ symbol: "[^"]+", label: "{words}"', status_ts), state
    result = (web / "components" / "document-result.tsx").read_text(encoding="utf-8")
    assert 'data-field-state={state ?? "not_validated"}' in result
    assert 'data-printed={text === null ? "false" : "true"}' in result


def test_help_that_lets_keys_through_fails(browser: Browser, base_url: str) -> None:
    context, page, screen = _inbox(browser, base_url, "?help-leaks")
    try:
        cs.check_help_focus(page, screen)
    finally:
        context.close()
    assert status(screen, "keyboard help: keys go no further") == "fail", screen.checks
