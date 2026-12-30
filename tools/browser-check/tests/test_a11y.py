"""Follow-up 115's checks (a11y_checks.py) and wave 27's accuracy panel check, against the
fixtures conftest.py serves. Each check has a passing fixture and at least one negative fixture
proving it fails; the negatives leave the other new checks passing, so one fault fails one
check. The last group ties the copy and markup the accuracy check reads to apps/web/src."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urljoin

import a11y_checks as a11y
import check_screens as cs
import pytest
from playwright.sync_api import Browser
from playwright.sync_api import Error as PlaywrightError

REPO = Path(__file__).resolve().parents[3]
WEB = REPO / "apps" / "web" / "src"
API = REPO / "apps" / "api" / "src" / "intake_api"

NEW_CHECKS = (
    a11y.TAB_START_CHECK,
    a11y.TAB_INDICATOR_CHECK,
    a11y.TAB_HIDDEN_CHECK,
    a11y.TAB_ORDER_CHECK,
    a11y.ROLES_CHECK,
    a11y.REFS_CHECK,
    a11y.NAMES_CHECK,
    a11y.contrast_check_name("light"),
    a11y.REFLOW_VIEWPORTS[0][2],
    a11y.REFLOW_VIEWPORTS[1][2],
)


def run_screen(browser: Browser, base_url: str, path: str, dark: bool = False) -> cs.Screen:
    light = cs.new_context(browser, "light")
    dark_ctx = cs.new_context(browser, "dark") if dark else None
    screen = cs.Screen(path, urljoin(base_url, path), "app")
    try:
        page = cs.check_screen(light, dark_ctx, screen, None)
        if page is not None:
            assert page.viewport_size == cs.VIEWPORT  # the reflow checks put it back
            page.close()
    finally:
        light.close()
        if dark_ctx is not None:
            dark_ctx.close()
    return screen


def status(screen: cs.Screen, name: str) -> str:
    found = [c.status for c in screen.checks if c.name == name]
    assert found, f"no check {name!r} in {[c.name for c in screen.checks]}"
    assert len(found) == 1, f"{name!r} recorded {len(found)} times"
    return found[0]


def detail(screen: cs.Screen, name: str) -> str:
    return next(c.detail for c in screen.checks if c.name == name)


def others_pass(screen: cs.Screen, *failing: str) -> None:
    """Every new check but `failing` passes or is a skip: one fault fails one check."""
    for name in NEW_CHECKS:
        if name not in failing:
            assert status(screen, name) in ("pass", "skip"), (name, detail(screen, name))


# --- the passing fixture ------------------------------------------------------------------------


def test_the_accessible_fixture_passes_every_new_check(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/a11y_good.html", dark=True)
    for name in (*NEW_CHECKS, a11y.contrast_check_name("dark")):
        assert status(screen, name) == "pass", (name, detail(screen, name))
    walk = screen.facts["tab_walk"]
    assert walk["stops_in_main"] == 5 and walk["stops"] == 7
    # Focus shown by a background only and by a wrapper's ring both count, and say which.
    assert walk["indicator_kinds_in_main"] == {
        "outline": 3,
        "background": 1,
        "box-shadow on an ancestor": 1,
    }
    # The positive tabindex makes one backward jump, onto a visible link: counted, not failed.
    assert walk["backward_jumps"] == 1 and walk["positive_tabindex"] == 1
    assert "1 backward jumps" in detail(screen, a11y.TAB_ORDER_CHECK)
    # Element descriptions only: tag, id, role and type, never text.
    assert all(
        re.fullmatch(r"[a-z0-9-]+(#[\w-]+)?(\[role=[\w-]+\])?(\[type=[\w-]+\])?", s["element"])
        for s in walk["main_stops"]
    ), walk["main_stops"]
    assert screen.facts["live_regions"]["count"] == 2
    assert "collapsed aria-controls" in detail(screen, a11y.REFS_CHECK)
    light = screen.facts["contrast"]["light"]
    # Large text at 3.54:1 passes (3:1); the gradient, the disabled button and the visually
    # hidden text are skipped and counted, never measured.
    assert light["min_ratio"] == 3.54 and light["below_aa"] == []
    assert light["skipped"] == {
        "over a background image or gradient": 1,
        "disabled control": 1,
        "visually hidden (for screen readers)": 1,
    }
    # The wide table scrolls inside its own box: no page scroll at either size.
    assert screen.facts["reflow"] == {
        "375x800": {"scroll_width": 375, "client_width": 375},
        "640x400 (200% zoom of 1280x800)": {"scroll_width": 640, "client_width": 640},
    }


def test_the_plain_good_page_still_passes_whole(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/good.html", dark=True)
    assert screen.ok, screen.failures()
    others_pass(screen)


# --- negatives, one fault each ------------------------------------------------------------------


def test_focus_removed_inside_main_fails(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/a11y_focus_none.html")
    assert status(screen, a11y.TAB_INDICATOR_CHECK) == "fail"
    words = detail(screen, a11y.TAB_INDICATOR_CHECK)
    # A colour change alone is recorded as such and not counted as an indicator.
    assert "button[type=button] (none)" in words
    assert "a (text colour or underline only)" in words
    others_pass(screen, a11y.TAB_INDICATOR_CHECK)


def test_a_backward_jump_onto_a_hidden_element_fails(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/a11y_hidden_stop.html")
    assert status(screen, a11y.TAB_HIDDEN_CHECK) == "fail"
    assert "zero size (0x0)" in detail(screen, a11y.TAB_HIDDEN_CHECK)
    assert status(screen, a11y.TAB_ORDER_CHECK) == "fail"
    assert "onto a hidden element" in detail(screen, a11y.TAB_ORDER_CHECK)
    assert screen.facts["tab_walk"]["backward_jumps"] == 2
    others_pass(screen, a11y.TAB_HIDDEN_CHECK, a11y.TAB_ORDER_CHECK)


def test_an_invalid_role_fails(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/a11y_bad_role.html")
    assert status(screen, a11y.ROLES_CHECK) == "fail"
    words = detail(screen, a11y.ROLES_CHECK)
    assert "div[role=buton]" in words and "div[role=widget]" in words  # misspelt and abstract
    assert "none presentation" not in words  # a list with a valid role is fine
    others_pass(screen, a11y.ROLES_CHECK)


def test_a_missing_labelledby_or_describedby_id_fails(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/a11y_bad_ref.html")
    assert status(screen, a11y.REFS_CHECK) == "fail"
    words = detail(screen, a11y.REFS_CHECK)
    assert "aria-labelledby -> #missing-heading" in words
    assert "aria-describedby -> #missing-hint" in words and "f-hint" not in words
    others_pass(screen, a11y.REFS_CHECK)


def test_a_nameless_button_and_link_fail(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/a11y_nameless.html")
    assert status(screen, a11y.NAMES_CHECK) == "fail"
    assert detail(screen, a11y.NAMES_CHECK) == "no accessible name: button[type=button]; a"
    others_pass(screen, a11y.NAMES_CHECK)


def test_a_wide_element_scrolls_at_375_px(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/a11y_wide.html")
    narrow, zoom = (v[2] for v in a11y.REFLOW_VIEWPORTS)
    assert status(screen, narrow) == "fail"
    assert "#wide (right edge 508 px)" in detail(screen, narrow)
    assert status(screen, zoom) == "pass"  # 500 px fits in 640
    assert screen.facts["reflow"]["375x800"] == {"scroll_width": 508, "client_width": 375}
    others_pass(screen, narrow)


def test_sr_only_text_escaping_an_unpositioned_scroll_box_fails_and_is_named(
    browser: Browser, base_url: str
) -> None:
    """Follow-up 910: the table scrolls in its box, but the cell's absolute sr-only text has no
    positioned ancestor, so its containing block is the page's: it escapes the box and widens
    the page. Containment by DOM ancestry named nothing; by containing block it is named."""
    screen = run_screen(browser, base_url, "/a11y_escape.html")
    for _, _, name in a11y.REFLOW_VIEWPORTS:
        assert status(screen, name) == "fail", detail(screen, name)
        words = detail(screen, name)
        assert "; sticking out: #escape (right edge " in words, words
        assert "table" not in words  # the table itself scrolls inside its box
    others_pass(screen, *(v[2] for v in a11y.REFLOW_VIEWPORTS))


def test_sr_only_text_in_a_positioned_scroll_box_passes(browser: Browser, base_url: str) -> None:
    """The same page with `position: relative` on the box: the box is the text's containing
    block and scrolls it with the table, so the page fits."""
    screen = run_screen(browser, base_url, "/a11y_escape_held.html")
    for _, _, name in a11y.REFLOW_VIEWPORTS:
        assert status(screen, name) == "pass", detail(screen, name)
    assert screen.facts["reflow"] == {
        "375x800": {"scroll_width": 375, "client_width": 375},
        "640x400 (200% zoom of 1280x800)": {"scroll_width": 640, "client_width": 640},
    }
    others_pass(screen)


BOX = '<div style="overflow-x:auto;width:200px">%s</div>'
ABS = '<span id="x" style="position:absolute;left:900px;width:5px">x</span>'
WIDE = '<div id="w" style="width:900px">w</div>'
OPEN_TOP_LAYER = """() => {
  const p = document.getElementById('p');
  if (p) p.showPopover();
  const d = document.getElementById('d');
  if (d) d.showModal();
}"""

# (body, named): the element named when something escapes its scroll box, else None. Chrome's
# own layout decides: the page without WIDE scrolls exactly when something escapes.
CONTAINING_BLOCKS: dict[str, tuple[str, str | None]] = {
    "a positioned box": (
        '<div style="position:relative;overflow-x:auto;width:200px">' + ABS + "</div>",
        None,
    ),
    "no positioned ancestor": (BOX % ABS, "#x"),
    "a transformed box": (
        '<div style="transform:translateZ(0);overflow-x:auto;width:200px">' + ABS + "</div>",
        None,
    ),
    "transform-style preserve-3d": (
        BOX % ('<div style="transform-style:preserve-3d">' + ABS + "</div>"),
        None,
    ),
    "will-change translate": (BOX % ('<div style="will-change:translate">' + ABS + "</div>"), None),
    "will-change contain": (BOX % ('<div style="will-change:contain">' + ABS + "</div>"), None),
    "container-type size (no layout containment)": (
        BOX % ('<div style="container-type:size;height:20px">' + ABS + "</div>"),
        "#x",
    ),
    "container-type inline-size": (
        BOX % ('<div style="container-type:inline-size">' + ABS + "</div>"),
        "#x",
    ),
    "container-type scroll-state": (
        BOX % ('<div style="container-type:scroll-state">' + ABS + "</div>"),
        "#x",
    ),
    "a transform on an inline box (ignored)": (
        BOX % ('<span style="transform:scale(1)">' + ABS + "</span>"),
        "#x",
    ),
    "contain paint": (BOX % ('<div style="contain:paint">' + ABS + "</div>"), None),
    "contain layout on an inline box (ignored)": (
        BOX % ('<span style="contain:layout">' + ABS + "</span>"),
        "#x",
    ),
    "content-visibility auto": (
        BOX % ('<div style="content-visibility:auto">' + ABS + "</div>"),
        None,
    ),
    "a filter": (BOX % ('<div style="filter:blur(0)">' + ABS + "</div>"), None),
    "a filter on an inline box": (BOX % ('<span style="filter:blur(0)">' + ABS + "</span>"), None),
    "an absolute wrapper": (
        BOX % '<div id="x" style="position:absolute;left:900px;width:5px">x</div>',
        "#x",
    ),
    "a relative wrapper in the box": (
        BOX
        % (
            '<div style="position:relative;width:900px">'
            '<span style="position:absolute;right:0;width:5px">x</span></div>'
        ),
        None,
    ),
    # The top layer: no ancestor holds it. Fixed (the default), Chrome leaves it out of
    # scrollWidth; absolute, it counts and is named (its child is held by it).
    "a fixed popover": (
        BOX
        % '<div id="p" popover style="inset:auto;top:0;left:300px;width:300px;margin:0">p</div>',
        None,
    ),
    "an absolute popover": (
        '<div style="position:relative;overflow-x:auto;width:200px"><div id="p" popover'
        ' style="position:absolute;inset:auto;top:0;left:400px;width:100px;margin:0">'
        "<span>p</span></div></div>",
        "#p",
    ),
    "an absolute modal dialog": (
        '<div style="position:relative;overflow-x:auto;width:200px"><dialog id="d"'
        ' style="position:absolute;left:400px;width:100px;margin:0"><span>d</span>'
        "</dialog></div>",
        "#d",
    ),
}


def _reflow(browser: Browser, body: str, scroll_x: int = 0) -> dict:
    page = browser.new_page(viewport={"width": 375, "height": 800})
    try:
        page.set_content(f"<!doctype html><html><body style='margin:0'>{body}</body></html>")
        page.evaluate(OPEN_TOP_LAYER)
        if scroll_x:
            page.evaluate(f"() => window.scrollTo({scroll_x}, 0)")
        return page.evaluate(a11y.REFLOW_JS)
    finally:
        page.close()


def _named(got: dict) -> list[str]:
    return [w.split(" (")[0] for w in got["wide"]]


@pytest.mark.parametrize(
    ("body", "named"), list(CONTAINING_BLOCKS.values()), ids=list(CONTAINING_BLOCKS)
)
def test_reflow_names_by_containing_block(browser: Browser, body: str, named: str | None) -> None:
    """Follow-up 910 and review L1: each containing-block rule against Chrome's own layout.
    Alone, the page scrolls exactly when something escapes, and that is what is named; beside
    a plain wide element (so the reader looks at every element) the same holds."""
    alone = _reflow(browser, body)
    assert (alone["scroll_width"] > alone["client_width"] + 1) is (named is not None), alone
    if named is not None:
        assert _named(alone) == [named], alone
    both = _reflow(browser, WIDE + body)
    assert _named(both) == ["#w", *([named] if named else [])], both


def test_a_fixed_element_is_never_named(browser: Browser) -> None:
    """Review M3: Chrome leaves fixed boxes out of scrollWidth, so a fixed element past the
    window never widens the page and is never named, scrolled or not."""
    fixed = (
        '<div id="in" style="position:fixed;right:0;width:100px">in</div>'
        '<div id="past" style="position:fixed;left:400px;width:100px">past'
        '<span id="inside" style="display:inline-block;width:300px">x</span></div>'
    )
    alone = _reflow(browser, fixed)
    assert alone["scroll_width"] == alone["client_width"] == 375, alone
    assert _named(_reflow(browser, WIDE + fixed)) == ["#w"]
    assert _named(_reflow(browser, WIDE + fixed, scroll_x=300)) == ["#w"]


def test_low_contrast_text_fails(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/a11y_low_contrast.html")
    name = a11y.contrast_check_name("light")
    assert status(screen, name) == "fail"
    light = screen.facts["contrast"]["light"]
    assert light["below_aa_count"] == 2 and light["min_ratio"] == 1.92
    assert light["below_aa"][0] == {
        "element": "main > p:nth-of-type(2)",
        "ratio": 1.92,
        "large": True,  # 24 px: 3:1 needed, still under
        "source": "text",
        "text_length": len("Pale large text"),
    }
    pale = light["below_aa"][1]
    assert pale["element"] == "#pale" and pale["ratio"] == 2.32
    # Review M2: no page text in the record or the detail, only its length.
    assert "text" not in pale and pale["text_length"] == len(
        "Pale text on white, well under four and a half to one"
    )
    assert "Pale" not in detail(screen, name) and "(text, 15 characters)" in detail(screen, name)
    others_pass(screen, name)


def test_the_walk_starts_at_the_first_stop_after_the_8_stop_check(
    browser: Browser, base_url: str
) -> None:
    """Review H1: the 8-stop check runs first and leaves Chrome's focus starting point about 10
    stops in; the walk must begin at the first stop and so find the hidden second stop of main
    (no backward jump: the hidden-stop check alone fails)."""
    screen = run_screen(browser, base_url, "/a11y_late_hidden.html")
    walk = screen.facts["tab_walk"]
    assert status(screen, a11y.TAB_START_CHECK) == "pass", detail(screen, a11y.TAB_START_CHECK)
    assert walk["first_stop"] == walk["first_stop_expected"] == "a"
    assert walk["stops"] == 14 and walk["stops_in_main"] == 11
    assert status(screen, a11y.TAB_HIDDEN_CHECK) == "fail"
    assert detail(screen, a11y.TAB_HIDDEN_CHECK) == "button[type=button]: zero size (0x0)"
    assert walk["backward_jumps"] == 0
    others_pass(screen, a11y.TAB_HIDDEN_CHECK)


def test_a_walk_that_starts_past_the_first_stop_fails(
    browser: Browser, base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard on H1: without the reset (the starting point left where the 8-stop check put
    it), the start check fails with its reason, and the hidden stop goes unseen."""
    no_reset = a11y.TAB_INIT_JS.replace("mark.focus({preventScroll: true});", "")
    assert no_reset != a11y.TAB_INIT_JS
    monkeypatch.setattr(a11y, "TAB_INIT_JS", no_reset)
    screen = run_screen(browser, base_url, "/a11y_late_hidden.html")
    assert status(screen, a11y.TAB_START_CHECK) == "fail"
    assert "the first Tab stop is a: earlier stops skipped" in detail(screen, a11y.TAB_START_CHECK)
    assert status(screen, a11y.TAB_HIDDEN_CHECK) == "pass"  # what H1 hid


def test_off_page_and_clipped_stops_fail(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/a11y_offpage.html")
    assert status(screen, a11y.TAB_HIDDEN_CHECK) == "fail"
    assert detail(screen, a11y.TAB_HIDDEN_CHECK) == (
        "button[type=button]: off the page; button[type=button]: clipped by an overflow box"
    )
    others_pass(screen, a11y.TAB_HIDDEN_CHECK)


def test_nameless_switch_tab_menuitem_and_toggle_buttons_fail(
    browser: Browser, base_url: str
) -> None:
    """Chrome reports aria-pressed and aria-haspopup buttons as `button`; switch, tab and
    menuitem are asked for by role."""
    screen = run_screen(browser, base_url, "/a11y_named_roles.html")
    assert status(screen, a11y.NAMES_CHECK) == "fail"
    assert detail(screen, a11y.NAMES_CHECK) == (
        "no accessible name: button[type=button]; button[type=button]; div[role=switch];"
        " div[role=tab]; div[role=menuitem]"
    )
    assert screen.facts["named_controls"]["switch"] == 1
    others_pass(screen, a11y.NAMES_CHECK)


def test_a_dark_only_contrast_failure_fails_only_dark(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/a11y_dark_only.html", dark=True)
    assert status(screen, a11y.contrast_check_name("light")) == "pass"
    assert status(screen, a11y.contrast_check_name("dark")) == "fail"
    others_pass(screen)


def test_a_box_too_wide_at_200_percent_zoom_only_fails(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/a11y_zoom_only.html")
    narrow, zoom = (v[2] for v in a11y.REFLOW_VIEWPORTS)
    assert status(screen, narrow) == "pass"
    assert status(screen, zoom) == "fail"
    assert "#w (right edge" in detail(screen, zoom)
    others_pass(screen, zoom)


def test_a_pale_placeholder_fails(browser: Browser, base_url: str) -> None:
    screen = run_screen(browser, base_url, "/a11y_placeholder.html")
    name = a11y.contrast_check_name("light")
    assert status(screen, name) == "fail"
    (below,) = screen.facts["contrast"]["light"]["below_aa"]
    assert below["source"] == "placeholder" and below["text_length"] == len("Search receipts")
    assert below["element"] == "#x"
    others_pass(screen, name)


def test_text_on_the_canvas_is_measured_and_counted(browser: Browser, base_url: str) -> None:
    """No background anywhere: the dark canvas (color-scheme dark) is assumed and counted."""
    screen = run_screen(browser, base_url, "/a11y_canvas.html")
    name = a11y.contrast_check_name("light")
    assert status(screen, name) == "fail"
    light = screen.facts["contrast"]["light"]
    assert light["canvas_assumed"] == light["measured"] == 3
    (below,) = light["below_aa"]
    assert below["element"] == "main > p:nth-of-type(2)" and below["ratio"] < 2
    others_pass(screen, name)


def test_the_new_checks_run_on_app_screens_only(browser: Browser, base_url: str) -> None:
    light = cs.new_context(browser, "light")
    screen = cs.Screen("/a11y_wide.html", urljoin(base_url, "/a11y_wide.html"), "showcase")
    try:
        page = cs.check_screen(light, None, screen, None)
        assert page is not None
        page.close()
    finally:
        light.close()
    assert not {c.name for c in screen.checks} & set(NEW_CHECKS)


def test_one_failing_new_check_does_not_stop_the_others(
    browser: Browser, base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(page: object, screen: object) -> None:
        raise TypeError("odd page")

    monkeypatch.setattr(a11y, "tab_walk", broken)
    screen = run_screen(browser, base_url, "/good.html")
    assert status(screen, a11y.TAB_INDICATOR_CHECK) == "fail"
    assert next(c for c in screen.checks if c.name == a11y.TAB_INDICATOR_CHECK).tool_fault
    for name in (a11y.TAB_START_CHECK, a11y.TAB_HIDDEN_CHECK, a11y.TAB_ORDER_CHECK):
        assert status(screen, name) == "skip"
        assert detail(screen, name) == "not reached: the Tab walk failed"
    for name in NEW_CHECKS[4:]:  # never missing above: a named skip each
        assert status(screen, name) == "pass", name


def test_a_devtools_failure_fails_only_the_name_check(
    browser: Browser, base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(page: object) -> None:
        raise PlaywrightError("Protocol error (Accessibility.queryAXTree): not supported")

    monkeypatch.setattr(a11y, "nameless_controls", broken)
    screen = run_screen(browser, base_url, "/good.html")
    assert status(screen, a11y.NAMES_CHECK) == "fail"
    assert "queryAXTree" in detail(screen, a11y.NAMES_CHECK)
    others_pass(screen, a11y.NAMES_CHECK)


# --- the accuracy panel against GET /runs/evals ------------------------------------------------


def _accuracy(
    browser: Browser, base_url: str, api_variant: str, page: str, given: bool = True
) -> cs.Screen:
    context = cs.new_context(browser, "light")
    screen = cs.Screen("/runs", urljoin(base_url, "/runs"), "interaction")
    api = urljoin(base_url, f"/api-evals-{api_variant}/")
    try:
        cs.check_accuracy_panel(
            context, base_url, api, screen, given, f"/accuracy.html?evals={page}"
        )
    finally:
        context.close()
    return screen


def test_the_accuracy_panel_agreeing_with_the_api_passes(browser: Browser, base_url: str) -> None:
    screen = _accuracy(browser, base_url, "two", "good")
    assert status(screen, cs.ACCURACY_CHECK) == "pass", screen.checks
    assert screen.facts["accuracy_panel"] == {
        "run_ids_seen": ["eval-fixture-a", "eval-fixture-b"],
        "unlisted_cards": 0,
        "field_accuracy_matched": {"eval-fixture-a": "66.7%", "eval-fixture-b": None},
        "withdrawn_run_ids_seen": [],
    }


@pytest.mark.parametrize("page", ["good", "withdrawn-marked"])
def test_a_withdrawn_result_hidden_or_marked_passes(
    browser: Browser, base_url: str, page: str
) -> None:
    screen = _accuracy(browser, base_url, "with-withdrawn", page)
    assert status(screen, cs.ACCURACY_CHECK) == "pass", screen.checks
    assert screen.facts["accuracy_panel"]["withdrawn_run_ids_seen"] == ["eval-fixture-w"]


@pytest.mark.parametrize(
    ("api_variant", "page", "words"),
    [
        ("two", "missing", "eval-fixture-a: not shown"),
        ("two", "wrong", "eval-fixture-a: Field accuracy mean is not '66.7%'"),
        # Review M1: "6.7%" inside "66.7%", and only in the repeats, must not match.
        ("fifteenth", "f-66", "eval-fixture-f: Field accuracy mean is not '6.7%'"),
        ("fifteenth", "f-repeats", "eval-fixture-f: Field accuracy mean is not '6.7%'"),
        ("two", "dup", "eval-fixture-a: shown 2 times (default view)"),
        ("two", "nomark", "labels unaudited, but no visible 'Labels unaudited' mark"),
        ("two", "hiddenmark", "labels unaudited, but no visible 'Labels unaudited' mark"),
        ("two", "extra", "1 cards shown that the API does not list"),
        ("with-withdrawn", "withdrawn-unmarked", "eval-fixture-w: withdrawn, but shown without"),
        ("with-withdrawn", "w-unmarked", "eval-fixture-w: withdrawn, but shown without"),
        ("empty", "good", "2 cards shown that the API does not list"),
    ],
)
def test_an_accuracy_panel_that_disagrees_fails(
    browser: Browser, base_url: str, api_variant: str, page: str, words: str
) -> None:
    screen = _accuracy(browser, base_url, api_variant, page)
    assert status(screen, cs.ACCURACY_CHECK) == "fail", screen.checks
    assert words in detail(screen, cs.ACCURACY_CHECK)
    panel = screen.facts["accuracy_panel"]
    if page == "extra":  # a card the API doesn't list is counted; its text isn't recorded
        assert panel["unlisted_cards"] == 1
        assert "eval-fixture-x" not in str(screen.facts) + detail(screen, cs.ACCURACY_CHECK)
    if page in ("wrong", "f-66", "f-repeats"):  # review M3: a run that failed isn't "matched"
        assert panel["field_accuracy_matched"] == (
            {"eval-fixture-b": None} if page == "wrong" else {}
        )


def test_the_accuracy_check_is_a_named_skip_without_the_api(
    browser: Browser, base_url: str
) -> None:
    unnamed = _accuracy(browser, base_url, "two", "good", given=False)
    assert status(unnamed, cs.ACCURACY_CHECK) == "skip"
    assert "no --api-url given" in detail(unnamed, cs.ACCURACY_CHECK)
    odd = _accuracy(browser, base_url, "odd", "good")
    assert status(odd, cs.ACCURACY_CHECK) == "skip"
    assert "items not readable" in detail(odd, cs.ACCURACY_CHECK)
    context = cs.new_context(browser, "light")
    closed = cs.Screen("/runs", urljoin(base_url, "/runs"), "interaction")
    try:
        cs.check_accuracy_panel(context, base_url, "http://127.0.0.1:9/", closed, True)
    finally:
        context.close()
    assert status(closed, cs.ACCURACY_CHECK) == "skip"
    assert "did not answer" in detail(closed, cs.ACCURACY_CHECK)
    # Review L2: --api-url was given, so no hint to pass it.
    assert "pass --api-url" not in detail(closed, cs.ACCURACY_CHECK)


def test_a_one_in_fifteen_figure_shown_right_passes(browser: Browser, base_url: str) -> None:
    screen = _accuracy(browser, base_url, "fifteenth", "f-good")
    assert status(screen, cs.ACCURACY_CHECK) == "pass", screen.checks
    assert screen.facts["accuracy_panel"]["field_accuracy_matched"] == {"eval-fixture-f": "6.7%"}


def test_the_provider_hint_only_without_api_url(browser: Browser, base_url: str) -> None:
    for given, hinted in ((False, True), (True, False)):
        context = cs.new_context(browser, "light")
        screen = cs.Screen("/runs", urljoin(base_url, "/runs"), "interaction")
        try:
            cs.check_provider_line(
                context, base_url, "http://127.0.0.1:9/", screen, "/runs", api_given=given
            )
        finally:
            context.close()
        assert status(screen, cs.PROVIDER_CHECK) == "skip"
        assert ("pass --api-url" in detail(screen, cs.PROVIDER_CHECK)) is hinted


def test_the_panel_with_nothing_published_passes(browser: Browser, base_url: str) -> None:
    screen = _accuracy(browser, base_url, "empty", "empty")
    assert status(screen, cs.ACCURACY_CHECK) == "pass", screen.checks


def test_api_url_given_is_recorded(tmp_path: Path) -> None:
    assert cs.parse_args(["--record-dir", str(tmp_path)]).api_url_given is False
    assert cs.parse_args(["--record-dir", str(tmp_path)]).api_url == cs.DEFAULT_API_URL
    given = cs.parse_args(["--api-url", "http://127.0.0.1:8010", "--record-dir", str(tmp_path)])
    assert given.api_url_given is True and given.api_url == "http://127.0.0.1:8010"


@pytest.mark.parametrize(
    ("value", "text"),
    [(2 / 3, "66.7%"), (0.8552, "85.5%"), (0.0005, "0.1%"), (1.0, "100.0%"), (0.0, "0.0%")],
)
def test_percent_text_matches_the_panel_format(value: float, text: str) -> None:
    assert cs.percent_text(value) == text


def test_source_accuracy_copy_in_apps_web_src() -> None:
    """The words and markup the accuracy check reads, tied to apps/web/src and the API."""
    runs = (WEB / "lib" / "runs.ts").read_text(encoding="utf-8")
    assert f"export const EVAL_PAGE_SIZE = {cs.EVAL_PAGE_SIZE};" in runs
    assert "`/runs/evals?${params}`" in runs
    assert 'params.set("include_withdrawn", "true")' in runs
    evals = (WEB / "app" / "runs" / "evals.ts").read_text(encoding="utf-8")
    assert f'label: "{cs.LABELS_UNAUDITED_WORDS}"' in evals
    assert f'label: "{cs.LABELS_AUDITED_WORDS}"' in evals
    assert f'label: "{cs.WITHDRAWN_WORDS}"' in evals
    assert 'style: "percent"' in evals and "maximumFractionDigits: 1" in evals
    assert 'new Intl.NumberFormat("en-GB"' in evals
    panel = (WEB / "app" / "runs" / "accuracy-panel.tsx").read_text(encoding="utf-8")
    assert "const headingId = `eval-${result.id}`;" in panel
    assert "aria-labelledby={headingId}" in panel
    assert 'aria-label="What this result is"' in panel
    assert '<Row term="Field accuracy">' in panel
    assert "(mean {fractionText(rate.mean)})" in panel
    assert cs.UNDEFINED_RATE in panel
    page = (WEB / "app" / "runs" / "page.tsx").read_text(encoding="utf-8")
    assert 'id="accuracy-heading"' in page
    api = (API / "eval_results.py").read_text(encoding="utf-8")
    assert 'router = APIRouter(prefix="/runs"' in api and '@router.get("/evals"' in api
