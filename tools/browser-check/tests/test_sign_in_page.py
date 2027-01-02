"""The sign-in mode's in-page reads against markup shaped like the app's (components/
account-menu.tsx, account-header.tsx, app/sign-in/sign-in-form.tsx), in the local Chrome."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import check_screens as cs
import pytest
import sign_in as si
from playwright.sync_api import Browser

# What AccountMenu renders, signed in, with a workspace name.
SIGNED_IN_HEADER = """
<header><nav><a href="/">Intake</a></nav>
  <div class="relative">
    <button type="button" aria-expanded="false" aria-controls="p">
      <span class="sr-only">Account: </span>
      <span class="truncate">first@example.test</span>
      <span class="truncate text-muted"><span aria-hidden="true">· </span><span
        class="sr-only">, workspace </span>Local development</span>
      <span aria-hidden="true">▾</span>
    </button>
    <div id="p" hidden><form><button type="submit">Sign out</button></form></div>
  </div>
</header><main><h1>Documents</h1></main>
"""

ENDED_HEADER = """
<header><span class="flex"><span class="text-small text-muted">Your session ended.</span>
  <a href="/sign-in">Sign in</a></span></header><main><h1>Something went wrong</h1></main>
"""

FORM = """
<main><h1>Sign in</h1><form>
  <label for="workspace">Workspace ID</label><input id="workspace" name="workspace">
  <label for="email">Email</label><input id="email" name="email" type="email">
  <label for="password">Password</label><input id="password" name="password" type="password">
  <button type="submit">Sign in</button>
</form></main>
"""


def _account(tenant_name: str | None = "Local development") -> si.Account:
    return si.Account(
        "first",
        str(si.LOCAL_DEV_TENANT_ID),
        "local-dev",
        tenant_name,
        "first@example.test",
        "x" * 32,
    )


def _run() -> si.SignInRun:
    w = si.Withheld()
    return si.SignInRun(
        "browser-check-20261229-153000-ab12", cs.parse_args(["--sign-in"]), si.Admin(w), w
    )


def test_header_check_reads_the_account_and_workspace(browser: Browser) -> None:
    page = browser.new_page()
    try:
        page.set_content(SIGNED_IN_HEADER)
        screen = cs.Screen("/documents", "", "app")
        _run().header_check(_account())(page, screen)
        assert screen.checks[-1].status == "pass", screen.checks[-1].detail
        # Negative: another workspace name, another account.
        _run().header_check(_account("Someone else"))(page, screen)
        assert screen.checks[-1].status == "fail"
        other = _account()
        other.email = "second@example.test"
        _run().header_check(other)(page, screen)
        assert screen.checks[-1].status == "fail"
    finally:
        page.close()


def test_header_check_fails_with_no_workspace_name(browser: Browser) -> None:
    page = browser.new_page()
    try:
        page.set_content(SIGNED_IN_HEADER.replace("Local development", ""))
        screen = cs.Screen("/documents", "", "app")
        _run().header_check(_account(None))(page, screen)
        assert screen.checks[-1].status == "fail"  # follow-up 298: a name must be shown
    finally:
        page.close()


def test_header_reads_an_ended_session(browser: Browser) -> None:
    page = browser.new_page()
    try:
        page.set_content(ENDED_HEADER)
        seen = page.evaluate(si.HEADER_JS)
        assert seen["ended"] is True and seen["sign_in_link"] is True
        assert seen["account"] is None
        assert si.ended_outcome("/documents", seen, 0)[0] is True
        page.set_content(SIGNED_IN_HEADER)
        assert si.ended_outcome("/documents", page.evaluate(si.HEADER_JS), 0)[0] is False
    finally:
        page.close()


def test_form_read_and_a_screenshot_never_shows_a_typed_password(
    browser: Browser, tmp_path: Path
) -> None:
    page = browser.new_page()
    try:
        page.set_content(FORM)
        form = page.evaluate(si.FORM_JS)
        assert all(form[k]["present"] and form[k]["labelled"] for k in ("email", "password"))
        assert form["password"]["type"] == "password" and form["submit"] == 1
        page.fill("#password", "typed-password-value")
        screen = cs.Screen("/sign-in (wrong password)", "", si.BUILD)
        si.safe_screenshot(page, screen, "wrong-password", tmp_path)
        assert page.input_value("#password") == ""
        assert screen.facts["password_fields_cleared_before_screenshot"] == 1
        assert list(tmp_path.glob("*.png"))
        # Negative: an unlabelled field is seen.
        page.set_content(FORM.replace('<label for="password">Password</label>', ""))
        assert page.evaluate(si.FORM_JS)["password"]["labelled"] is False
    finally:
        page.close()


# --- the cases against a stand-in app (routes in the browser; no server, no API) -------------

APP = "http://app.test/"
DOC = "/documents/0d6f7a8e-1c2b-4f3a-9e8d-7c6b5a4f3e2d"
ROWS = (
    '<table><tbody><tr><th scope="row"><a href="{href}">cord-v2-dev-0001.png</a></th>'
    "<td>Needs review</td></tr></tbody></table>"
)


def _page(header: str, body: str) -> str:
    return f"<html><body>{header}<main>{body}</main></body></html>"


def _serve(context: Any, pages: dict[str, Any]) -> None:
    """Answers every request to APP from `pages`: path (with query) -> (status, html, headers)
    or a callable of the request returning that."""

    def handle(route: Any) -> None:
        parts = urlparse(route.request.url)
        key = parts.path + (f"?{parts.query}" if parts.query else "")
        answer = pages.get(key, pages.get(parts.path))
        if callable(answer):
            answer = answer(route.request)
        status, html, *more = answer if answer else (404, "<h1>none</h1>")
        headers = {"content-type": "text/html; charset=utf-8", **(more[0] if more else {})}
        route.fulfill(status=status, body=html, headers=headers)

    context.route(f"{APP}**", handle)


def test_review_refusal_needs_the_ended_session_alert_with_sign_in(browser: Browser) -> None:
    def workbench(title: str, button: str) -> str:
        alert = (
            "<section role=alert><h2><span aria-hidden=true>✗ </span>"
            + title
            + "</h2>"
            + button
            + "</section>"
        )
        return (
            "<main><button onclick=\"document.querySelector('main').insertAdjacentHTML("
            f"'beforeend', '{alert}')\">Next task</button></main>"
        )

    sign_in = "<form><button type=submit>Sign in</button></form>"
    page = browser.new_page()
    try:
        run = _run()
        screen = cs.Screen("/review (ended session)", "", si.BUILD)
        page.set_content(workbench("Your session ended", sign_in))
        run._review_refuses(page, screen, "ended session", False)
        assert screen.checks[-1].status == "pass", screen.checks[-1].detail
        # Negative: an "unreachable" alert, even with a button, is not the session refused.
        page.set_content(workbench("Can\u2019t reach the Intake API", sign_in))
        run._review_refuses(page, screen, "ended session", False)
        assert screen.checks[-1].status == "fail"
        # Negative: the right heading without Sign in.
        page.set_content(workbench("Your session ended", ""))
        run._review_refuses(page, screen, "ended session", False)
        assert screen.checks[-1].status == "fail"
        # Negative: with a junk cookie and sign-in required, only /sign-in passes.
        page.set_content(workbench("Your session ended", sign_in))
        run._review_refuses(page, screen, "junk cookie", True)
        assert screen.checks[-1].status == "fail"
    finally:
        page.close()


def _cross(browser: Browser, doc_page: tuple[int, str], listed: bool) -> cs.Screen:
    context = browser.new_context()
    try:
        _serve(
            context,
            {
                "/documents": (200, _page("", ROWS.format(href=DOC) if listed else "")),
                DOC: (doc_page[0], _page("", doc_page[1])),
            },
        )
        page = context.new_page()
        page.goto(APP + "documents")
        run = _run()
        run.first_documents = [DOC]
        screen = cs.Screen("cross", "", si.BUILD)
        run._cross_tenant(context, APP, page, screen)
        return screen
    finally:
        context.close()


def test_cross_tenant_passes_on_not_found(browser: Browser) -> None:
    screen = _cross(browser, (404, "<h1>Document not found</h1>"), listed=False)
    assert [c.status for c in screen.checks] == ["pass", "pass"]


def test_cross_tenant_fails_when_the_other_tenants_document_shows(browser: Browser) -> None:
    screen = _cross(browser, (200, "<h1>cord-v2-dev-0001.png</h1>"), listed=True)
    assert [c.status for c in screen.checks] == ["fail", "fail"]


def test_cross_tenant_with_no_documents_is_not_checked(browser: Browser) -> None:
    run = _run()
    screen = cs.Screen("cross", "", si.BUILD)
    run._cross_tenant(None, APP, None, screen)  # type: ignore[arg-type]
    assert screen.not_checked and screen.ok  # exit 3, never a pass


def _sign_out_app(
    context: Any, revokes: bool, state: dict[str, bool], failed_alert: str = "live"
) -> None:
    """A stand-in /sign-in; `state` is shared by every context, like the API's sessions.
    `failed_alert` is when /sign-in?signed-out=failed says the sign-out failed: "live" (with a
    live session only, as the app does), "never" or "always" (signed out too)."""
    signed_in = _page(
        "<header></header>",
        '<section aria-labelledby="signed-in"><h2 id="signed-in">Signed in</h2>'
        "<p>second@example.test</p><form method=get action=/sign-in>"
        "<input type=hidden name=signed-out value=1><button type=submit>Sign out</button>"
        "</form></section>",
    )
    form = '<label for="password">Password</label><input id="password" type="password">'
    ended = '<header>Your session ended. <a href="/sign-in">Sign in</a></header>'

    def sign_in(request: Any) -> Any:
        cookie = request.headers.get("cookie", "")
        if "intake_session=" in cookie and not state["revoked"]:
            return (200, signed_in, {})
        return (200, _page(ended if "intake_session=" in cookie else "", form), {})

    def signed_out(request: Any) -> Any:
        state["revoked"] = revokes
        gone = {"set-cookie": "intake_session=; Max-Age=0; Path=/"}
        return (200, _page("", "<p role=status>You\u2019re signed out.</p>" + form), gone)

    alert = f"<p role=alert>{si.SIGN_OUT_FAILED_TEXT}</p>"

    def failed(request: Any) -> Any:
        status, html, headers = sign_in(request)
        live = "Signed in" in html
        if failed_alert == "always" or (failed_alert == "live" and live):
            html = html.replace("<main>", "<main>" + alert, 1)
        return (status, html, headers)

    _serve(
        context,
        {
            "/sign-in": sign_in,
            "/sign-in?signed-out=1": signed_out,
            "/sign-in?signed-out=failed": failed,
        },
    )


def _sign_out_case(browser: Browser, revokes: bool, failed_alert: str = "live") -> dict[str, str]:
    holder = browser.new_context()
    cookie = {"name": "intake_session", "value": "ises_" + "a" * 26 + "_" + "b" * 52, "url": APP}
    holder.add_cookies([cookie])  # type: ignore[list-item]
    state = {"revoked": False}
    _sign_out_app(holder, revokes, state, failed_alert)
    run = _run()
    run.accounts["second"] = _account()
    run.accounts["second"].email = "second@example.test"
    original = run._context

    def context(browser_: Browser, cookies: Any = ()) -> Any:
        made = original(browser_, cookies)
        _sign_out_app(made, revokes, state, failed_alert)
        return made

    run._context = context  # type: ignore[method-assign]
    try:
        screen = run._sign_out(browser, APP, cookie, holder, None)
    finally:
        holder.close()
    return {c.name: c.status for c in screen.checks}


@pytest.mark.parametrize("revokes", [True, False])
def test_sign_out_and_the_ended_token(browser: Browser, revokes: bool) -> None:
    by_name = _sign_out_case(browser, revokes)
    assert by_name["sign out forgets the cookie"] == "pass"
    assert by_name["sign-out failed state"] == "skip"
    assert by_name[si.FAILED_PAGE_CHECK] == "pass"
    # Negative: a sign-out that forgets the cookie but leaves the session live.
    assert by_name["the signed-out token is refused"] == ("pass" if revokes else "fail")


@pytest.mark.parametrize("failed_alert", ["never", "always"])
def test_a_sign_out_failed_page_that_says_nothing_or_says_it_signed_out_fails(
    browser: Browser, failed_alert: str
) -> None:
    """Follow-up 132, negatives: no alert with the session live, or an alert with none."""
    by_name = _sign_out_case(browser, True, failed_alert)
    assert by_name[si.FAILED_PAGE_CHECK] == "fail"
    assert by_name["sign out forgets the cookie"] == "pass"


def test_a_sign_out_failed_page_that_cannot_be_read_skips_no_sign_out_check(
    browser: Browser, monkeypatch: pytest.MonkeyPatch
) -> None:
    """L5: the page's error is that check's failure; the sign-out checks around it still run."""
    monkeypatch.setattr(si, "FAILED_PAGE_JS", "() => { throw new Error('odd page'); }")
    by_name = _sign_out_case(browser, True)
    assert by_name[si.FAILED_PAGE_CHECK] == "fail"
    assert by_name["sign out forgets the cookie"] == "pass"
    assert by_name["the signed-out token is refused"] == "pass"
    assert by_name["sign-out failed state"] == "skip"
    assert "checks completed" not in by_name


def test_failed_page_outcome_needs_the_session_kept_and_sign_out_offered() -> None:
    live = {"alert": True, "signed_in": True, "button": True, "form": False}
    gone = {"alert": False, "signed_in": False, "button": False, "form": True}
    assert si.failed_page_outcome(live, gone)[0]
    for key in ("signed_in", "button"):
        assert not si.failed_page_outcome(dict(live, **{key: False}), gone)[0], key
    assert not si.failed_page_outcome(live, dict(gone, form=False))[0]
    assert "not exercised" in si.failed_page_outcome(live, gone)[1]


def test_ended_probe_fails_on_data_and_passes_on_refusal(browser: Browser) -> None:
    ended = '<header>Your session ended. <a href="/sign-in">Sign in</a></header>'
    live = "<header><button aria-expanded=false>Account: x</button></header>"
    for header, rows, doc, want in (
        (ended, "", "<h1>Can\u2019t reach the Intake API</h1>", "pass"),
        (live, ROWS.format(href=DOC), "<h1>cord-v2-dev-0001.png</h1>", "fail"),
    ):
        context = browser.new_context()
        try:
            pages = {p: (200, _page(header, "<h1>x</h1>" + rows)) for p in si.pages_to_probe()}
            pages[DOC] = (200, _page(header, doc))
            _serve(context, {k: (*v, {}) for k, v in pages.items()})
            run = _run()
            run.first_documents = [DOC]
            run._probe_images = lambda *a, **k: None  # type: ignore[method-assign]
            screen = cs.Screen("ended", "", si.BUILD)
            run._probe_ended(context, APP, screen)
            assert [c.status for c in screen.checks] == [want, want], screen.checks
        finally:
            context.close()


def test_ended_probe_without_documents_fails() -> None:
    run = _run()
    screen = cs.Screen("ended", "", si.BUILD)
    run.first_documents = []

    class Page:
        url = APP + "sign-in"

        def goto(self, *a: Any, **k: Any) -> None:
            return None

        def locator(self, *a: Any) -> Any:
            class Rows:
                def count(self) -> int:
                    return 0

            return Rows()

        def evaluate(self, *a: Any) -> Any:
            return {}

        def wait_for_load_state(self, *a: Any, **k: Any) -> None:
            return None

        def add_style_tag(self, *a: Any, **k: Any) -> None:
            return None

    class Context:
        def new_page(self) -> Page:
            return Page()

    run._probe_ended(Context(), APP, screen)  # type: ignore[arg-type]
    assert screen.checks[-1].name == "no document with an ended session"
    assert screen.checks[-1].status == "fail"
