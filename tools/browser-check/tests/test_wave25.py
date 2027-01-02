"""Wave 25's checks against the stand-ins (conftest.py serves them): the theme switch, Enter and
`/` on the inbox (follow-up 92), the home page's review queue line (340), the provider pause line
on /runs against /healthz/ready (105), a hidden tab's polling (313, simulated), the review
outlines (299, 411) and the showcase's keys (561). Each has its negative tests; the last group
ties the copy and markup the checks read to apps/web/src."""

from __future__ import annotations

import contextlib
import re
import socket
import threading
from pathlib import Path
from urllib.parse import urljoin

import check_screens as cs
import pytest
from playwright.sync_api import Browser

REPO = Path(__file__).resolve().parents[3]
WEB = REPO / "apps" / "web" / "src"


def status(screen: cs.Screen, name: str) -> str:
    found = [c.status for c in screen.checks if c.name == name]
    assert found, f"no check {name!r} in {[c.name for c in screen.checks]}"
    return found[0]


def detail(screen: cs.Screen, name: str) -> str:
    return next(c.detail for c in screen.checks if c.name == name)


def _open(browser: Browser, base_url: str, path: str):
    context = cs.new_context(browser, "light")
    screen = cs.Screen(path, urljoin(base_url, path), "interaction")
    page = context.new_page()
    cs.Watch(page, screen)
    assert cs.open_screen(page, screen)
    cs._blur(page)
    return context, page, screen


# --- theme switch, Enter, / (follow-up 92) ------------------------------------------------------


def test_theme_switch_goes_round_every_theme(browser: Browser, base_url: str) -> None:
    context, page, screen = _open(browser, base_url, "/documents")
    try:
        cs.check_theme_switch(page, screen)
        after = page.evaluate(cs.THEME_STATE_JS, cs.THEME_BUTTON)
    finally:
        context.close()
    assert status(screen, cs.THEME_CHECK) == "pass", screen.checks
    assert "Light -> Dark -> System -> Light" in detail(screen, cs.THEME_CHECK)
    assert after["text"] == "Theme: Light"  # back where it started


@pytest.mark.parametrize("path", ["/documents?theme-broken", "/good.html"])
def test_a_theme_switch_that_changes_nothing_or_none_fails(
    browser: Browser, base_url: str, path: str
) -> None:
    context, page, screen = _open(browser, base_url, path)
    try:
        cs.check_theme_switch(page, screen)
    finally:
        context.close()
    assert status(screen, cs.THEME_CHECK) == "fail", screen.checks


def test_enter_opens_the_chosen_row_both_ways(browser: Browser, base_url: str) -> None:
    context, page, screen = _open(browser, base_url, "/documents")
    try:
        cs.check_inbox_enter(page, screen)
        back = page.url
    finally:
        context.close()
    assert status(screen, cs.ENTER_CHECK) == "pass", screen.checks
    assert detail(screen, cs.ENTER_CHECK) == (
        "opened row 1 with focused link and with focus on the page"
    )
    assert back.endswith("/documents")  # left on the inbox for the next check


@pytest.mark.parametrize("query", ["?enter-broken", "?broken"])
def test_enter_that_opens_nothing_fails(browser: Browser, base_url: str, query: str) -> None:
    context, page, screen = _open(browser, base_url, "/documents" + query)
    try:
        cs.check_inbox_enter(page, screen)
    finally:
        context.close()
    assert status(screen, cs.ENTER_CHECK) == "fail", screen.checks


def test_enter_on_an_empty_inbox_is_a_skip(browser: Browser, base_url: str) -> None:
    context, page, screen = _open(browser, base_url, "/good.html")
    try:
        cs.check_inbox_enter(page, screen)
    finally:
        context.close()
    assert status(screen, cs.ENTER_CHECK) == "skip"


def test_slash_focuses_find_without_typing(browser: Browser, base_url: str) -> None:
    context, page, screen = _open(browser, base_url, "/documents")
    try:
        cs.check_find_key(page, screen)
    finally:
        context.close()
    assert status(screen, cs.FIND_CHECK) == "pass", screen.checks


@pytest.mark.parametrize("query", ["?slash-types", "?broken"])
def test_slash_that_types_or_does_nothing_fails(
    browser: Browser, base_url: str, query: str
) -> None:
    context, page, screen = _open(browser, base_url, "/documents" + query)
    try:
        cs.check_find_key(page, screen)
    finally:
        context.close()
    assert status(screen, cs.FIND_CHECK) == "fail", screen.checks


# --- the home page's review queue line (follow-up 340) -----------------------------------------


def _queue(browser: Browser, base_url: str, state: str) -> cs.Screen:
    context = cs.new_context(browser, "light")
    screen = cs.Screen("/", urljoin(base_url, "/"), "interaction")
    try:
        cs.check_review_queue_line(context, base_url, screen, f"/home.html?state={state}")
    finally:
        context.close()
    return screen


@pytest.mark.parametrize(
    ("state", "words"),
    [
        ("free", "state free, 3 open; 2 documents"),
        ("claimed", "state claimed, 2 open; 3 documents"),
        ("empty", "state no task open; 4 documents"),
        ("unknown", "state API without task counts; 0 documents"),
    ],
)
def test_each_review_queue_state_passes_and_is_recorded(
    browser: Browser, base_url: str, state: str, words: str
) -> None:
    screen = _queue(browser, base_url, state)
    assert status(screen, cs.REVIEW_QUEUE_CHECK) == "pass", screen.checks
    assert detail(screen, cs.REVIEW_QUEUE_CHECK).startswith(words)
    assert screen.facts["review_queue_state"] == state


@pytest.mark.parametrize("state", ["wrong", "nolink", "odd"])
def test_a_review_queue_line_that_disagrees_fails(
    browser: Browser, base_url: str, state: str
) -> None:
    screen = _queue(browser, base_url, state)
    assert status(screen, cs.REVIEW_QUEUE_CHECK) == "fail", screen.checks


def test_an_en_dash_for_the_needs_review_figure_is_a_skip(browser: Browser, base_url: str) -> None:
    screen = _queue(browser, base_url, "dash")
    assert status(screen, cs.REVIEW_QUEUE_CHECK) == "skip", screen.checks
    assert "no Needs review count" in detail(screen, cs.REVIEW_QUEUE_CHECK)


def test_the_review_queue_patterns_take_ascii_digits_only() -> None:
    # Negative: Arabic-Indic digits are not a count.
    free = "\u0663 tasks open, all free to claim now."
    untasked = "\u0662 documents at Needs review have no task the queue offers"
    assert cs.REVIEW_QUEUE_STATES["free"].search(free) is None
    assert cs.UNTASKED.search(untasked) is None


def test_no_review_queue_line_without_documents_is_a_skip(browser: Browser, base_url: str) -> None:
    screen = _queue(browser, base_url, "none")
    assert status(screen, cs.REVIEW_QUEUE_CHECK) == "skip"
    assert "no documents yet" in detail(screen, cs.REVIEW_QUEUE_CHECK)


# --- the provider pause line (follow-up 105) ----------------------------------------------------


def _providers(browser: Browser, base_url: str, api: str, runs: str) -> cs.Screen:
    context = cs.new_context(browser, "light")
    screen = cs.Screen("/runs", urljoin(base_url, "/runs"), "interaction")
    try:
        cs.check_provider_line(context, base_url, api, screen, f"/runs.html?providers={runs}")
    finally:
        context.close()
    return screen


@pytest.mark.parametrize(
    ("ready", "runs", "seen"),
    [
        ("none", "none", []),
        ("paused", "paused", ["paused"]),
        ("probing", "probing", ["probing"]),
        ("ended", "ended", ["pause_ended"]),
    ],
)
def test_the_provider_line_agrees_with_readiness(
    browser: Browser, base_url: str, ready: str, runs: str, seen: list[str]
) -> None:
    screen = _providers(browser, base_url, urljoin(base_url, f"/api-{ready}/"), runs)
    assert status(screen, cs.PROVIDER_CHECK) == "pass", screen.checks
    assert screen.facts["provider_states_seen"] == seen


@pytest.mark.parametrize(
    ("ready", "runs"),
    [
        ("paused", "none"),  # the API has a pause /runs doesn't show
        ("none", "paused"),  # /runs shows a pause the API doesn't have
        ("paused", "wrong"),  # the state in colour only, no words
        ("paused", "absent"),  # no line at all
        ("probing", "paused"),  # another state
        ("paused-ok", "paused"),  # readiness not degraded by a paused provider
    ],
)
def test_a_provider_line_that_disagrees_fails(
    browser: Browser, base_url: str, ready: str, runs: str
) -> None:
    screen = _providers(browser, base_url, urljoin(base_url, f"/api-{ready}/"), runs)
    assert status(screen, cs.PROVIDER_CHECK) == "fail", screen.checks


def test_an_api_not_there_or_without_provider_state_is_a_skip(
    browser: Browser, base_url: str
) -> None:
    closed = _providers(browser, base_url, "http://127.0.0.1:9/", "none")
    assert status(closed, cs.PROVIDER_CHECK) == "skip"
    assert "pass --api-url" in detail(closed, cs.PROVIDER_CHECK)
    unread = _providers(browser, base_url, urljoin(base_url, "/api-null/"), "none")
    assert status(unread, cs.PROVIDER_CHECK) == "skip"


def _banner_server(banner: bytes) -> tuple[str, threading.Thread, socket.socket]:
    """A listener that isn't HTTP: it sends a banner (an SSH server's) and closes."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)

    def serve() -> None:
        with contextlib.suppress(OSError):
            conn, _ = server.accept()
            with conn:
                conn.sendall(banner)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{server.getsockname()[1]}/", thread, server


def test_a_listener_that_is_not_http_is_a_skip_not_an_escape() -> None:
    api, thread, server = _banner_server(b"SSH-2.0-OpenSSH_9.9\r\n")
    try:
        body, why = cs._ready(api)
    finally:
        thread.join(5)
        server.close()
    assert body is None and "did not answer" in why


@pytest.mark.parametrize(
    ("variant", "words"),
    [("nested", "readable JSON"), ("redirect", "redirect (HTTP 302), not followed")],
)
def test_a_body_too_deep_or_a_redirect_is_a_reason(base_url: str, variant: str, words: str) -> None:
    body, why = cs._ready(urljoin(base_url, f"/api-{variant}/"))
    assert body is None and words in why, why


def test_a_proxy_in_the_environment_is_not_used(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    body, _ = cs._ready(urljoin(base_url, "/api-none/"))
    assert body is not None and body["providers"] == []


@pytest.mark.parametrize(
    "api",
    [
        "http://user:secret@127.0.0.1:8000",
        "http://user@127.0.0.1:8000",
        "http://127.0.0.1:8000/?x=1",
        "http://127.0.0.1:8000/?",
        "http://127.0.0.1:8000/#top",
        "ftp://127.0.0.1:8000",
        "http://127.0.0.1:99999",
    ],
)
def test_an_api_url_the_web_would_refuse_is_refused(api: str, tmp_path: Path) -> None:
    assert cs.api_url_problem(api) is not None
    body, why = cs._ready(api)
    assert body is None and why == cs.api_url_problem(api)
    assert "secret" not in why
    with pytest.raises(SystemExit) as exc:
        cs.parse_args(["--api-url", api, "--record-dir", str(tmp_path)])
    assert exc.value.code == 2


def test_the_provider_check_records_which_api_it_read(browser: Browser, base_url: str) -> None:
    api = urljoin(base_url, "/api-none/")
    screen = _providers(browser, base_url, api, "none")
    assert screen.facts["provider_api"] == api


# --- a hidden tab's polling (follow-up 313, simulated) ------------------------------------------


@pytest.fixture
def quick_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cs, "HIDDEN_WAIT_MS", 2_000)  # past the stand-in's 1 s interval
    monkeypatch.setattr(cs, "SHOWN_WAIT_MS", 3_000)


def _hidden(browser: Browser, base_url: str, path: str) -> cs.Screen:
    context = cs.new_context(browser, "light")
    screen = cs.Screen("/documents", urljoin(base_url, "/documents"), "interaction")
    try:
        cs.check_hidden_tab(context, base_url, screen, path)
    finally:
        context.close()
    return screen


def test_a_hidden_tab_sends_no_poll_and_catches_up_when_shown(
    browser: Browser, base_url: str, quick_wait: None
) -> None:
    screen = _hidden(browser, base_url, "/documents")
    assert status(screen, cs.HIDDEN_CHECK) == "pass", screen.checks
    assert "polls sent 0" in detail(screen, cs.HIDDEN_CHECK)
    assert "visibility stubbed" in detail(screen, cs.HIDDEN_CHECK)  # says it is simulated


def test_a_tab_that_polls_while_hidden_fails(
    browser: Browser, base_url: str, quick_wait: None
) -> None:
    screen = _hidden(browser, base_url, "/documents?poll-ignores-hidden")
    assert status(screen, cs.HIDDEN_CHECK) == "fail", screen.checks


def test_a_page_without_the_polling_line_fails(
    browser: Browser, base_url: str, quick_wait: None
) -> None:
    screen = _hidden(browser, base_url, "/good.html")
    assert status(screen, cs.HIDDEN_CHECK) == "fail", screen.checks


# --- the review outlines (follow-ups 299, 411) --------------------------------------------------


def _outlines(browser: Browser, base_url: str, query: str, shots: Path | None = None):
    context, page, screen = _open(browser, base_url, "/review.html" + query)
    try:
        cs.check_review_image(page, screen, allow_writes=True, shots=shots)
    finally:
        context.close()
    return screen


def test_outlines_drawn_for_the_named_lines_pass(
    browser: Browser, base_url: str, tmp_path: Path
) -> None:
    screen = _outlines(browser, base_url, "", tmp_path)
    assert status(screen, "review image loads") == "pass", screen.checks
    assert status(screen, cs.OUTLINES_CHECK) == "pass", screen.checks
    assert screen.facts["review_outlines"]["boxes"] == 1
    assert (tmp_path / "review-outlines.png").is_file()


def test_no_outline_for_a_misfit_image_passes_with_its_reason(
    browser: Browser, base_url: str
) -> None:
    screen = _outlines(browser, base_url, "?misfit")
    assert status(screen, cs.OUTLINES_CHECK) == "pass", screen.checks
    assert "not outlined" in detail(screen, cs.OUTLINES_CHECK)


def test_a_value_on_no_line_is_a_skip_not_a_pass(browser: Browser, base_url: str) -> None:
    screen = _outlines(browser, base_url, "?nowhere")
    assert status(screen, cs.OUTLINES_CHECK) == "skip", screen.checks
    assert "on no line" in detail(screen, cs.OUTLINES_CHECK)


@pytest.mark.parametrize(
    ("query", "words"),
    [("?noselect", "not aria-pressed"), ("?unpressed", "not aria-pressed")],
)
def test_a_press_that_selects_nothing_fails(
    browser: Browser, base_url: str, query: str, words: str
) -> None:
    screen = _outlines(browser, base_url, query)
    assert status(screen, cs.OUTLINES_CHECK) == "fail", screen.checks
    assert words in detail(screen, cs.OUTLINES_CHECK)


def test_a_summary_still_on_its_prompt_fails() -> None:
    """The pressed button alone isn't enough: the viewer must have left its prompt."""

    class Page:
        def __init__(self, state: dict) -> None:
            self.state = state

        def locator(self, *args: object, **kwargs: object) -> Page:
            return self

        def count(self) -> int:
            return 1

        @property
        def first(self) -> Page:
            return self

        def element_handle(self) -> Page:
            return self

        def click(self) -> None:
            pass

        def get_attribute(self, name: str) -> str:
            return "true"

        def evaluate(self, js: str) -> dict:
            return self.state

        def wait_for_timeout(self, ms: int) -> None:
            pass

    base = {
        "summary": True,
        "loading": False,
        "boxes": 0,
        "listed": 0,
        "outside": 0,
        "refused": False,
        "absent": False,
        "failed": False,
        "nowhere": False,
        "prompt": False,
        "not_printed": False,
    }
    for flag in ("prompt", "not_printed"):
        screen = cs.Screen("/review", "", "interaction")
        cs.check_review_outlines(Page(dict(base, **{flag: True})), screen)  # type: ignore[arg-type]
        assert status(screen, cs.OUTLINES_CHECK) == "fail", (flag, screen.checks)
        assert "selection did not reach it" in detail(screen, cs.OUTLINES_CHECK)


@pytest.mark.parametrize("query", ["?stray", "?outside"])
def test_outlines_that_disagree_with_the_summary_or_leave_the_image_fail(
    browser: Browser, base_url: str, query: str
) -> None:
    screen = _outlines(browser, base_url, query)
    assert status(screen, cs.OUTLINES_CHECK) == "fail", screen.checks


def test_no_layout_is_a_skip_and_no_claim_records_the_outlines_as_not_reached(
    browser: Browser, base_url: str
) -> None:
    screen = _outlines(browser, base_url, "?absent")
    assert status(screen, cs.OUTLINES_CHECK) == "skip"
    context, page, plain = _open(browser, base_url, "/review.html")
    try:
        cs.check_review_image(page, plain, allow_writes=False)
    finally:
        context.close()
    cs._ensure(plain, cs.OUTLINES_CHECK, "claiming a review task is a write")
    assert status(plain, cs.OUTLINES_CHECK) == "skip"


# --- the showcase's keys (follow-up 561) --------------------------------------------------------


def test_showcase_keys_pass_on_the_stand_in(browser: Browser, base_url: str) -> None:
    context = cs.new_context(browser, "light")
    try:
        screen = cs.run_showcase_interactions(context, base_url)
    finally:
        context.close()
    assert screen.build == "showcase-interaction"
    for name in ("inbox j/k", cs.ENTER_CHECK, cs.FIND_CHECK, cs.THEME_CHECK):
        assert status(screen, name) == "pass", (name, screen.checks)
    assert screen.ok, screen.failures()


def test_showcase_keys_fail_on_a_page_without_them(
    browser: Browser, base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cs, "SHOWCASE_INBOX", "/documents/?broken&theme-broken")
    context = cs.new_context(browser, "light")
    try:
        screen = cs.run_showcase_interactions(context, base_url)
    finally:
        context.close()
    for name in ("inbox j/k", cs.ENTER_CHECK, cs.FIND_CHECK, cs.THEME_CHECK):
        assert status(screen, name) == "fail", (name, screen.checks)


def test_a_showcase_inbox_not_there_records_skips_not_nothing(
    browser: Browser, base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cs, "SHOWCASE_INBOX", "/private")  # redirects to /sign-in
    context = cs.new_context(browser, "light")
    try:
        screen = cs.run_showcase_interactions(context, base_url)
    finally:
        context.close()
    for name in ("inbox j/k", cs.ENTER_CHECK, cs.FIND_CHECK, cs.THEME_CHECK):
        assert status(screen, name) == "skip", (name, screen.checks)


# --- source checks: the app copy and markup these checks read, grepped from apps/web/src -----


def _src(*parts: str) -> str:
    return WEB.joinpath(*parts).read_text(encoding="utf-8")


def test_source_check_theme_copy_in_apps_web_src() -> None:
    switch = _src("components", "theme-switch.tsx")
    assert "aria-label={`Theme: ${THEME_LABEL[theme]}. Switch to ${THEME_LABEL[next]}`}" in switch
    assert "Theme: {THEME_LABEL[theme]}" in switch
    theme = _src("lib", "theme.ts")
    assert 'export const THEMES: readonly Theme[] = ["system", "light", "dark"];' in theme
    for value, label in (("system", "System"), ("light", "Light"), ("dark", "Dark")):
        assert f'{value}: "{label}",' in theme
    assert cs.THEME_CYCLE == {"System": "Light", "Light": "Dark", "Dark": "System"}
    assert 'const STORAGE_KEY = "intake-theme";' in theme
    layout = _src("app", "layout.tsx") + _src("app", "layout.showcase.tsx")
    assert layout.count("<ThemeSwitch />") == 2


def test_source_check_inbox_keys_in_apps_web_src() -> None:
    inbox = _src("app", "documents", "inbox-table.tsx")
    assert "Find on this page" in inbox and 'type="search"' in inbox
    assert 'event.key === "/"' in inbox and "event.preventDefault();\n      findRef" in inbox
    assert 'event.key === "Enter" && event.target === document.body && current >= 0' in inbox
    assert cs.SHOWCASE_INBOX == "/documents/"


def test_source_check_review_queue_copy_in_apps_web_src() -> None:
    home = _src("app", "page.tsx")
    for fragment in (
        'section aria-labelledby="review-queue-heading"',
        "This Intake API doesn\u2019t count review tasks",
        "No review task is open.",
        '{plural(queue.open, "task is", "tasks are")} open, all held by reviewers now',
        '{plural(queue.open, "task", "tasks")} open,'
        ' {queue.free === queue.open ? "all" : queue.free}',
        "free to claim now. {claim}",
        '<Link href="/review" className="whitespace-nowrap">',
        '{plural(untasked, "document", "documents")} at Needs review',
        '{untasked === 1 ? "has" : "have"} no task the queue offers',
    ):
        assert fragment in home, fragment
    inbox = _src("lib", "inbox.ts")
    assert 'if (filter.position) params.set("position", filter.position);' in inbox
    assert 'id="documents-heading"' in home


def test_source_check_provider_copy_in_apps_web_src() -> None:
    evals = _src("app", "runs", "evals.ts")
    for state, words in cs.PROVIDER_WORDS.items():
        assert f"label: `${{status.provider}}{words}`" in evals, state
    runs = _src("app", "runs", "page.tsx")
    assert f'label: "{cs.NONE_PAUSED}"' in runs
    assert 'aria-label="Model providers with a pause not yet cleared"' in runs
    assert 'id="summary-heading"' in runs
    assert "<Timestamp iso={s.pausedUntil} />" in runs
    timestamp = _src("components", "timestamp.tsx")
    assert "<time" in timestamp
    health = (REPO / "apps" / "api" / "src" / "intake_api" / "health.py").read_text("utf-8")
    assert '@router.get("/ready"' in health and 'prefix="/healthz"' in health


def test_source_check_polling_copy_and_route_in_apps_web_src() -> None:
    refresh = _src("app", "documents", "auto-refresh.tsx")
    assert f'text = "{cs.PAUSED_TEXT}";' in refresh
    assert "text = `Checks for changes every ${seconds(intervalMs)}.`;" in refresh
    assert 'hidden: () => document.visibilityState === "hidden",' in refresh
    poll = _src("lib", "poll.ts")
    assert f"export const INBOX_POLL_MS = {cs.INBOX_POLL_MS};" in poll
    request = _src("lib", "poll-request.ts")
    assert f'export const POLL_PATH = "{cs.POLL_ROUTE}";' in request


def test_source_check_outline_markup_in_apps_web_src() -> None:
    viewer = _src("app", "review", "page-viewer.tsx")
    for hook in (
        'data-field-boxes=""',
        'data-field-box=""',
        'data-outline-summary=""',
        'data-outline-refused=""',
        'aria-label="Outlined lines, by their number on the image"',
        "Loading the page layout for field outlines…",
        "No field outlines:",
        "on no line of the layout a person can see",
    ):
        assert hook in viewer, hook
    panel = _src("app", "review", "receipt-panel.tsx")
    # "Show" and "on page" may wrap apart in a narrow cell; the text the checks find is the same.
    assert re.search(r'Show\s*</span>\{" "\}\s*<span[^>]*>on page</span>', panel)
    assert "aria-pressed={pressed}" in panel
    assert "Choose <q>Show on page</q>" in viewer
    assert "not printed, so there is nothing to outline." in viewer
    # Both the outlined and the not-outlined summaries offer the other pages (review L5).
    assert viewer.count("<Elsewhere elsewhere={elsewhere} onPage={onPage} />") == 2
