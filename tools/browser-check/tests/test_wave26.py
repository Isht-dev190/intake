"""Wave 26's checks against the stand-ins (conftest.py serves them): the command palette's focus
return and one navigation command, and `g r` (follow-up 92); the superseded review task after a
reprocess (95, the stand-ins only: the live flow needs --allow-writes); the sign-out failed page
(132, in test_sign_in_page.py); the per-check guard for errors outside Playwright and the record's
`web_build` (382). Each has its negative tests; the last group ties the copy and markup the
checks read to apps/web/src."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urljoin, urlparse

import check_screens as cs
import pytest
import sign_in as si
from playwright.sync_api import Browser

REPO = Path(__file__).resolve().parents[3]
WEB = REPO / "apps" / "web" / "src"


@pytest.fixture(autouse=True)
def quick_moves(monkeypatch: pytest.MonkeyPatch) -> None:
    """A move that never comes fails after 1 s here, not the run's 8 s (the stand-ins move at
    once)."""
    monkeypatch.setattr(cs, "GO_WAIT_MS", 1_000)


def status(screen: cs.Screen, name: str) -> str:
    found = [c.status for c in screen.checks if c.name == name]
    assert found, f"no check {name!r} in {[c.name for c in screen.checks]}"
    assert len(found) == 1, f"{name!r} recorded {len(found)} times: {screen.checks}"
    return found[0]


def detail(screen: cs.Screen, name: str) -> str:
    return next(c.detail for c in screen.checks if c.name == name)


def _run(browser: Browser, base_url: str, path: str, check: object) -> tuple[cs.Screen, str]:
    context = cs.new_context(browser, "light")
    screen = cs.Screen(path, urljoin(base_url, path), "interaction")
    page = context.new_page()
    cs.Watch(page, screen)
    try:
        assert cs.open_screen(page, screen)
        cs._blur(page)
        cs.guarded(screen, "the check", check, page, screen)
        where = urlparse(page.url).path
    finally:
        context.close()
    return screen, where


# --- the palette's focus return (follow-up 92) --------------------------------------------------


def test_focus_comes_back_from_the_palette_both_ways(browser: Browser, base_url: str) -> None:
    screen, _ = _run(browser, base_url, "/documents", cs.check_palette_focus_return)
    assert status(screen, cs.PALETTE_RETURN_CHECK) == "pass", screen.checks
    words = detail(screen, cs.PALETTE_RETURN_CHECK)
    assert "Ctrl+K from a row's link: focus back" in words
    assert "the Commands button clicked: focus back" in words


@pytest.mark.parametrize(
    ("path", "words"),
    [
        ("/documents?palette-loses-focus", "focus went to the page body"),
        ("/documents?broken", "did not open"),  # no handlers: Ctrl+K opens nothing
        ("/good.html", "no command palette dialog"),
    ],
)
def test_a_palette_that_drops_focus_or_is_missing_fails(
    browser: Browser, base_url: str, path: str, words: str
) -> None:
    screen, _ = _run(browser, base_url, path, cs.check_palette_focus_return)
    assert status(screen, cs.PALETTE_RETURN_CHECK) == "fail", screen.checks
    assert words in detail(screen, cs.PALETTE_RETURN_CHECK)


def test_no_row_and_no_commands_button_is_a_skip(browser: Browser, base_url: str) -> None:
    """A palette with nothing focusable to start from: nothing to check, never a pass."""
    context = cs.new_context(browser, "light")
    screen = cs.Screen("/x", "", "interaction")
    page = context.new_page()
    try:
        page.set_content('<main><dialog aria-label="Command palette"><input></dialog></main>')
        cs.check_palette_focus_return(page, screen)
    finally:
        context.close()
    assert status(screen, cs.PALETTE_RETURN_CHECK) == "skip"


# --- one navigation command from the palette (follow-up 92) -------------------------------------


def test_the_palette_runs_go_to_runs(browser: Browser, base_url: str) -> None:
    screen, where = _run(browser, base_url, "/documents", cs.check_palette_command)
    assert status(screen, cs.PALETTE_RUN_CHECK) == "pass", screen.checks
    assert where == "/runs"
    assert "one option, Enter -> /runs; palette closed" in detail(screen, cs.PALETTE_RUN_CHECK)


@pytest.mark.parametrize(
    ("query", "words", "lands"),
    [
        ("?palette-inert", "still on /documents", "/documents"),
        ("?palette-wrong", "still on /review", "/review"),  # ran another command
        ("?palette-ambiguous", "left 2 options", "/documents"),  # Enter never pressed
        ("?palette-lookalike", "label is not it", "/documents"),  # "Go to runs now"
        ("?broken", "did not open", "/documents"),
    ],
)
def test_a_palette_command_that_goes_nowhere_or_elsewhere_fails(
    browser: Browser, base_url: str, query: str, words: str, lands: str
) -> None:
    screen, where = _run(browser, base_url, "/documents" + query, cs.check_palette_command)
    assert status(screen, cs.PALETTE_RUN_CHECK) == "fail", screen.checks
    assert words in detail(screen, cs.PALETTE_RUN_CHECK)
    assert where == lands


def test_the_palette_command_is_a_navigation_command() -> None:
    """Read only: the one command run is a "Go to" whose target is a screen, not an action."""
    label, path = cs.PALETTE_COMMAND
    assert label.startswith("Go to ") and path in cs.APP_SCREENS
    palette = (WEB / "components" / "command-palette.tsx").read_text("utf-8")
    assert f'label: "{label}",' in palette
    assert f'action: {{ kind: "go", href: "{path}" }},' in palette


# --- g r (follow-up 92) -------------------------------------------------------------------------


def test_g_r_goes_to_the_review_queue(browser: Browser, base_url: str) -> None:
    screen, where = _run(browser, base_url, "/documents", cs.check_go_review)
    assert status(screen, cs.GO_REVIEW_CHECK) == "pass", screen.checks
    assert where == "/review"


@pytest.mark.parametrize("query", ["?gr-inert", "?broken"])
def test_g_r_that_goes_nowhere_fails(browser: Browser, base_url: str, query: str) -> None:
    screen, _ = _run(browser, base_url, "/documents" + query, cs.check_go_review)
    assert status(screen, cs.GO_REVIEW_CHECK) == "fail", screen.checks


def test_the_palette_checks_run_on_fresh_inboxes_and_post_nothing(
    browser: Browser, base_url: str
) -> None:
    from conftest import POSTS

    before = len(POSTS)
    context = cs.new_context(browser, "light")
    screen = cs.Screen("/documents", urljoin(base_url, "/documents"), "interaction")
    try:
        cs.run_palette_checks(context, screen)
    finally:
        context.close()
    for name in (cs.PALETTE_RETURN_CHECK, cs.PALETTE_RUN_CHECK, cs.GO_REVIEW_CHECK):
        assert status(screen, name) == "pass", (name, screen.checks)
    assert len(POSTS) == before


def test_an_inbox_not_reached_records_the_palette_checks_as_skips(
    browser: Browser, base_url: str
) -> None:
    context = cs.new_context(browser, "light")
    screen = cs.Screen("/private", urljoin(base_url, "/private"), "interaction")
    try:
        cs.run_palette_checks(context, screen)  # /private redirects to /sign-in
    finally:
        context.close()
    for name in (cs.PALETTE_RETURN_CHECK, cs.PALETTE_RUN_CHECK, cs.GO_REVIEW_CHECK):
        assert status(screen, name) == "skip", (name, screen.checks)


# --- the superseded task (follow-up 95; stand-ins only) -----------------------------------------


def _supersede(
    browser: Browser, base_url: str, query: str = "", own: str = "/documents/s1"
) -> tuple[cs.Screen, dict]:
    context = cs.new_context(browser, "light")
    path = "/supersede.html" + query
    screen = cs.Screen(path, urljoin(base_url, path), "interaction")
    page = context.new_page()
    cs.Watch(page, screen)
    try:
        assert cs.open_screen(page, screen)
        cs.guarded(
            screen, cs.REPROCESS_CHECK, cs.check_superseded, context, page, screen, base_url, own
        )
        stored = page.evaluate(
            "() => ({approved: localStorage.getItem('fixture-approved'),"
            " generation: localStorage.getItem('fixture-generation')})"
        )
    finally:
        context.close()
    return screen, stored


def _once_each(screen: cs.Screen) -> None:
    names = [c.name for c in screen.checks if c.name in cs.SUPERSEDE_CHECKS]
    assert sorted(names) == sorted(cs.SUPERSEDE_CHECKS), names


def test_a_superseded_task_is_refused_then_reloaded_as_superseded(
    browser: Browser, base_url: str
) -> None:
    screen, stored = _supersede(browser, base_url)
    for name in cs.SUPERSEDE_CHECKS:
        assert status(screen, name) == "pass", (name, screen.checks)
    assert stored == {"approved": None, "generation": "2"}
    assert screen.facts["superseded_flow"] == {
        "document": "/documents/s1",
        "task_generation": 1,
        "reprocess_choice": "Reprocess: extract again",
        "reprocess_pressed": True,
        "new_generation": 2,
    }
    assert "Reload task offered" in detail(screen, cs.REFUSED_CHECK)
    assert screen.ok, screen.failures()
    _once_each(screen)


@pytest.mark.parametrize("own", ["/documents/another", "/documents/s1x", ""])
def test_a_task_for_another_document_is_refused_and_reprocess_never_pressed(
    browser: Browser, base_url: str, own: str
) -> None:
    """M1: only the run's own upload is reprocessed; a task for any other document is left."""
    screen, stored = _supersede(browser, base_url, own=own)
    for name in cs.SUPERSEDE_CHECKS:
        assert status(screen, name) == "skip"
        assert "another document" in detail(screen, name)
    assert stored == {"approved": None, "generation": None}
    assert "superseded_flow" not in screen.facts  # the confirm was never reached
    _once_each(screen)


@pytest.mark.parametrize("query", ["?refused", "?moved", "?no-button"])
def test_no_confirmed_reprocess_means_approve_is_never_pressed(
    browser: Browser, base_url: str, query: str
) -> None:
    """The guard: without the next generation queued, Approve would decide an open task."""
    screen, stored = _supersede(browser, base_url, query)
    assert status(screen, cs.REPROCESS_CHECK) == "fail", screen.checks
    for name in (cs.REFUSED_CHECK, cs.RELOAD_CHECK):
        assert status(screen, name) == "skip"
        assert "Approve not pressed" in detail(screen, name)
    assert stored["approved"] is None
    pressed = (screen.facts.get("superseded_flow") or {}).get("reprocess_pressed")
    assert pressed is (True if query == "?refused" else None)
    if query == "?moved":
        assert stored["generation"] is None  # cancelled: nothing sent
        assert "cancelled, nothing sent" in detail(screen, cs.REPROCESS_CHECK)
    _once_each(screen)


@pytest.mark.parametrize(
    ("query", "failed", "words"),
    [
        ("?approve-wins", cs.REFUSED_CHECK, "Approve went through"),
        ("?stale", cs.REFUSED_CHECK, "reprocessed since this task was shown"),
        ("?colour-only", cs.RELOAD_CHECK, "outcome heading ''"),
    ],
)
def test_a_refusal_or_outcome_that_is_wrong_fails(
    browser: Browser, base_url: str, query: str, failed: str, words: str
) -> None:
    screen, _ = _supersede(browser, base_url, query)
    assert status(screen, cs.REPROCESS_CHECK) == "pass", screen.checks
    assert status(screen, failed) == "fail", screen.checks
    assert words in detail(screen, failed)
    _once_each(screen)


def test_an_error_after_the_reprocess_lands_on_its_own_step_once(
    browser: Browser, base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M2: Approve gone once the reprocess is stored; the click's error is the refusal check's
    failure, said to come after a reprocess, and Reload is one skip; no name twice."""
    monkeypatch.setattr(cs, "ACTION_TIMEOUT_MS", 500)
    screen, stored = _supersede(browser, base_url, "?approve-gone")
    assert stored["generation"] == "2"
    assert status(screen, cs.REPROCESS_CHECK) == "pass", screen.checks
    assert status(screen, cs.REFUSED_CHECK) == "fail"
    assert "after a reprocess was sent" in detail(screen, cs.REFUSED_CHECK)
    assert status(screen, cs.RELOAD_CHECK) == "skip"
    assert screen.facts["superseded_flow"]["reprocess_pressed"] is True
    _once_each(screen)


def test_a_notice_without_reload_fails_and_records_the_reload_as_not_reached(
    browser: Browser, base_url: str
) -> None:
    screen, _ = _supersede(browser, base_url, "?no-reload")
    assert status(screen, cs.REFUSED_CHECK) == "fail"
    assert status(screen, cs.RELOAD_CHECK) == "skip"
    assert "no Reload task" in detail(screen, cs.RELOAD_CHECK)
    _once_each(screen)


@pytest.mark.parametrize(
    ("path", "words"), [("/supersede.html?decided", "is Approved"), ("/good.html", "no task")]
)
def test_no_open_task_is_three_skips_and_nothing_written(
    browser: Browser, base_url: str, path: str, words: str
) -> None:
    context = cs.new_context(browser, "light")
    screen = cs.Screen(path, urljoin(base_url, path), "interaction")
    page = context.new_page()
    try:
        assert cs.open_screen(page, screen)
        cs.check_superseded(context, page, screen, base_url, "/documents/s1")
        stored = page.evaluate("() => localStorage.getItem('fixture-generation')")
    finally:
        context.close()
    for name in cs.SUPERSEDE_CHECKS:
        assert status(screen, name) == "skip"
    assert words in detail(screen, cs.REPROCESS_CHECK)
    assert stored is None


def _writes(
    browser: Browser, base_url: str, facts: dict, monkeypatch: pytest.MonkeyPatch
) -> tuple[cs.Screen, str | None]:
    """run_write_checks with the upload stubbed to leave `facts` (as check_upload_write does)
    and /review served by the stand-in."""

    def upload(context: object, base: str, screen: cs.Screen, timeout: float) -> None:
        screen.add("upload: one CORD dev PNG", True, "stubbed")
        screen.facts.update(facts)

    monkeypatch.setattr(cs, "check_upload_write", upload)
    original = cs.run_superseded
    monkeypatch.setattr(
        cs, "run_superseded", lambda c, b, s: original(c, b, s, review_path="/supersede.html")
    )
    context = cs.new_context(browser, "light")
    screen = cs.Screen("/documents", urljoin(base_url, "/documents"), "interaction")
    try:
        cs.run_write_checks(context, base_url, screen, True, 1.0)
        probe = context.new_page()
        probe.goto(urljoin(base_url, "/good.html"))
        generation = probe.evaluate("() => localStorage.getItem('fixture-generation')")
    finally:
        context.close()
    return screen, generation


def test_the_flow_runs_on_the_runs_own_upload_after_it_reached_review(
    browser: Browser, base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    facts = {
        "uploaded_document": "/documents/s1",
        "upload_status_words": ["Received", "Needs review"],
    }
    screen, generation = _writes(browser, base_url, facts, monkeypatch)
    for name in cs.SUPERSEDE_CHECKS:
        assert status(screen, name) == "pass", (name, screen.checks)
    assert generation == "2"
    _once_each(screen)


@pytest.mark.parametrize(
    ("facts", "words"),
    [
        (
            {"uploaded_document": "/documents/s1", "upload_status_words": ["Received"]},
            cs.NO_OWN_TASK,
        ),
        ({"uploaded_document": "/documents/s1", "upload_status_words": []}, cs.NO_OWN_TASK),
        ({"uploaded_document": "/documents/s1", "upload_status_words": ["Delivered"]}, "Delivered"),
        ({}, "did not happen"),
    ],
)
def test_without_a_review_task_of_its_own_the_flow_is_three_skips(
    browser: Browser, base_url: str, monkeypatch: pytest.MonkeyPatch, facts: dict, words: str
) -> None:
    screen, generation = _writes(browser, base_url, facts, monkeypatch)
    for name in cs.SUPERSEDE_CHECKS:
        assert status(screen, name) == "skip"
        assert words in detail(screen, name)
    assert generation is None
    _once_each(screen)


def test_without_allow_writes_the_flow_is_three_named_skips(
    browser: Browser, base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[object] = []
    monkeypatch.setattr(cs, "check_superseded", lambda *a: called.append(a))
    monkeypatch.setattr(cs, "check_upload_write", lambda *a: called.append(a))
    context = cs.new_context(browser, "light")
    screen = cs.Screen("/documents", urljoin(base_url, "/documents"), "interaction")
    try:
        cs.run_write_checks(context, base_url, screen, False, 1.0)
    finally:
        context.close()
    assert called == []
    for name in cs.SUPERSEDE_CHECKS:
        assert status(screen, name) == "skip"
        assert "--allow-writes" in detail(screen, name)
    assert status(screen, "upload: one CORD dev PNG") == "skip"


# --- the guard and the record (follow-up 382) ---------------------------------------------------


@pytest.mark.parametrize("error", [KeyError("rows"), TypeError("x"), AttributeError("y")])
def test_an_odd_page_shape_fails_one_check_and_the_next_still_runs(error: Exception) -> None:
    screen = cs.Screen("/x", "", "interaction")

    def odd() -> None:
        raise error

    cs.guarded(screen, "odd", odd)
    cs.guarded(screen, "next", lambda: screen.add("next", True))
    assert [c.status for c in screen.checks] == ["fail", "pass"]
    assert type(error).__name__ in screen.checks[0].detail
    assert "unexpected page shape, or a fault in this tool" in screen.checks[0].detail
    assert screen.checks[0].as_dict()["tool_fault"] is True
    assert "tool_fault" not in screen.checks[1].as_dict()  # only on a shape error


def test_other_errors_still_end_the_run() -> None:
    """Negative: only the shape errors are caught; anything else still writes a partial record."""

    def broken() -> None:
        raise RuntimeError("the tool broke")

    with pytest.raises(RuntimeError):
        cs.guarded(cs.Screen("/x", "", "interaction"), "broken", broken)


@pytest.mark.parametrize(
    "code",
    [
        "ERR_CONNECTION_REFUSED",
        "ERR_CONNECTION_RESET",
        "ERR_CONNECTION_CLOSED",
        "ERR_CONNECTION_FAILED",
        "ERR_CONNECTION_TIMED_OUT",
        "ERR_ADDRESS_UNREACHABLE",
        "ERR_NAME_NOT_RESOLVED",
        "ERR_EMPTY_RESPONSE",
    ],
)
def test_each_unreachable_app_error_is_a_setup_error(code: str) -> None:
    assert cs._CONNECTION_ERROR.search(f"Page.goto: net::{code} at http://127.0.0.1:3000/")


@pytest.mark.parametrize("code", ["ERR_ABORTED", "ERR_CERT_AUTHORITY_INVALID", "ERR_FAILED"])
def test_other_navigation_errors_are_not_a_setup_error(code: str) -> None:
    assert cs._CONNECTION_ERROR.search(f"Page.goto: net::{code} at http://x/") is None


@pytest.mark.parametrize(
    ("scripts", "seen"),
    [
        (
            [
                "/_next/static/chunks/%5Bturbopack%5D_browser_dev_hmr-client_hmr-client_ts_0e27i7.js",
                "/_next/static/chunks/1lzn_next_dist_compiled_react-dom-client_development_1xjt.js",
            ],
            "next dev",
        ),
        (
            # Names as `next build` (16.5.3, Turbopack) wrote them on 2026-12-30.
            [
                "/_next/static/chunks/0_2outj5pif5x.js",
                "/_next/static/chunks/turbopack-2lihmh2pdnr2x.js",
            ],
            "next build",
        ),
        (
            # Negative: one name that isn't a bare hash (a webpack build's) is not a claim.
            [
                "/_next/static/chunks/0_2outj5pif5x.js",
                "/_next/static/chunks/framework-0a1b2c3d4e5f6a7b.js",
            ],
            "unknown",
        ),
        ([], "not Next.js"),
    ],
)
def test_the_web_build_is_read_from_the_script_paths(
    browser: Browser, scripts: list[str], seen: str
) -> None:
    page = browser.new_page()
    try:
        page.route(
            "**/_next/**", lambda route: route.fulfill(body="", content_type="text/javascript")
        )
        tags = "".join(f'<script src="http://app.test{s}"></script>' for s in scripts)
        page.set_content(f"<main>{tags}</main>")
        assert page.evaluate(cs.WEB_BUILD_JS) == seen
    finally:
        page.close()


def test_the_record_says_which_web_build_answered() -> None:
    def app(fact: str | None, build: str = "app") -> cs.Screen:
        screen = cs.Screen("/", "", build)
        if fact is not None:
            screen.facts["web_build"] = fact
        return screen

    assert cs.web_build([app("next build"), app("next build")])["verdict"] == (
        "a production build (next start)"
    )
    assert cs.web_build([app("next dev")])["verdict"] == "next dev"
    assert cs.web_build([app("next dev"), app("next build")])["verdict"] == "mixed"
    # Negative: no app screen read, or only the showcase's, is unknown, never a production build.
    assert cs.web_build([app(None), app("next build", "showcase")])["verdict"].startswith("unknown")
    args = cs.parse_args(["--record-dir", "x"])
    record = cs.build_record(
        args, "r", cs.datetime.now(cs.UTC), None, [app("next dev")], {}, None, None
    )
    assert record["record_version"] == 10
    assert record["web_build"] == {"verdict": "next dev", "screens": {"next dev": 1}}


def test_app_screens_record_their_web_build(browser: Browser, base_url: str) -> None:
    screens = cs.check_build(browser, base_url, "app", ["/good.html"], False, 0, None, {})
    assert screens[0].facts["web_build"] == "not Next.js"  # the stand-in has no Next.js chunks


# --- source checks: the app copy and markup these checks read, grepped from apps/web/src -----


def _src(*parts: str) -> str:
    return WEB.joinpath(*parts).read_text(encoding="utf-8")


def test_source_check_palette_and_go_to_in_apps_web_src() -> None:
    palette = _src("components", "command-palette.tsx")
    assert 'aria-label="Command palette"' in palette
    assert 'role="option"' in palette and "aria-selected={selected}" in palette
    assert "Commands <kbd" in palette  # the header button COMMANDS_BUTTON names
    assert "dialog.showModal();" in palette  # a native modal: the browser returns focus
    assert 'command.action.kind === "go") router.push(command.action.href)' in palette
    # The palette's commands: navigation, the help and the theme; none sends anything.
    assert "fetch(" not in palette and "Action(" not in palette
    shortcuts = _src("lib", "shortcuts.ts")
    assert 'r: { href: "/review", label: "Go to the review queue" },' in shortcuts
    assert 'u: { href: "/runs", label: "Go to runs" },' in shortcuts


def test_source_check_superseded_copy_in_apps_web_src() -> None:
    workbench = _src("app", "review", "review-workbench.tsx")
    for fragment in (
        'title = "This task can\u2019t be changed";',
        "if (decided) return `This task was already ${decided[1]}.`;",
        f'"{cs.SUPERSEDED_OUTCOME}"',
        'id="task-heading"',
        'section aria-labelledby="outcome-heading"',
        'id="outcome-heading"',
        'aria-labelledby="notice-heading"',
        'role="alert"',
        "Reload task",
        "Approve <Kbd>a</Kbd>",
        f"{cs.RESULT_LINK}</Link>",
        '<dt className="text-muted">Generation</dt>',
        'setNotice({ tone: "ok", text: "Approved." });',
    ):
        assert fragment in workbench, fragment
    assert cs.CONFLICT_TITLE == "This task can\u2019t be changed"
    status_ts = _src("lib", "status.ts")
    assert (
        f'superseded: {{ symbol: "\u2933", label: "{cs.SUPERSEDED_WORD}", tone: "muted" }},'
        in status_ts
    )
    actions = _src("app", "documents", "[id]", "result-actions.tsx")
    for fragment in (
        "Reprocess\u2026",
        "Reprocess: {FROM_TEXT[from].label.toLowerCase()}",
        "This starts generation {confirming + 1}.",
        "`Reprocess queued: generation ${g} starts with"
        ' ${chosen === "received" ? "parse" : "extraction"}.`',
        'label: "Not done"',
        'role="group"',
    ):
        assert fragment in actions, fragment
    review_api = (REPO / "apps" / "api" / "src" / "intake_api" / "review.py").read_text("utf-8")
    # The status is checked before the generation, so a superseded task's 409 says so.
    assert review_api.index('f"review task already {task.status}"') < review_api.index(
        '"stale generation: the document changed since this review was shown"'
    )


def test_source_check_sign_out_failed_copy_in_apps_web_src() -> None:
    page = _src("app", "sign-in", "page.tsx")
    assert 'signedOut === "failed"' in page
    assert si.SIGN_OUT_FAILED_TEXT in " ".join(page.split())
    actions = _src("app", "sign-in", "actions.ts")
    assert f'"{si.SIGN_OUT_FAILED_PATH}"' in actions


def test_an_approve_still_settling_is_waited_for(browser: Browser, base_url: str) -> None:
    """Approve disabled while the claim settles, then enabled: the flow goes on (seen live)."""
    screen, _ = _supersede(browser, base_url, "?approve-late")
    assert status(screen, cs.REPROCESS_CHECK) == "pass"
    _once_each(screen)


def test_an_approve_that_stays_disabled_is_three_skips_after_the_wait(
    browser: Browser, base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cs, "APPROVE_SETTLE_S", 2)
    screen, _ = _supersede(browser, base_url, "?approve-never")
    for name in cs.SUPERSEDE_CHECKS:
        assert status(screen, name) == "skip"
    assert "not enabled" in detail(screen, cs.REPROCESS_CHECK)
