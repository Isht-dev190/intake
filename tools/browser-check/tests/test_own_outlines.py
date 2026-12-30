"""Follow-up 299 on a real CORD photo: after the superseded flow in the run's own tenant
(`--sign-in --allow-writes`), the run waits for the reprocessed generation of its upload to reach
Needs review, takes that task on /review and checks the "Show on page" outlines there. Stand-ins
only: the result page is tests/fixtures/reprocess.html (its Status section), the review page
tests/fixtures/own_review.html; a pass, the skips (slow pipeline, another document, another
generation, nothing to show) and the failures (an outline outside the image, a Show on page that
draws nothing for a value the layout holds)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import check_screens as cs
import pytest
from playwright.sync_api import Browser

REPO = Path(__file__).resolve().parents[3]
WEB = REPO / "apps" / "web" / "src"


def status(screen: cs.Screen, name: str) -> str:
    found = [c.status for c in screen.checks if c.name == name]
    assert len(found) == 1, (name, screen.checks)
    return found[0]


def detail(screen: cs.Screen, name: str) -> str:
    return next(c.detail for c in screen.checks if c.name == name)


@pytest.fixture
def quick_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cs, "OWN_POLL_S", 0.2)


def _after_supersede(own: str = "/documents/s1?g2") -> cs.Screen:
    """The interaction screen as the superseded flow leaves it: the upload, and generation 2
    queued by a passing reprocess."""
    screen = cs.Screen("/documents", "", "interaction")
    screen.facts.update(
        uploaded_document=own,
        upload_status_words=["Needs review"],
        superseded_flow={"document": "/documents/s1", "task_generation": 1, "new_generation": 2},
    )
    screen.add(cs.REPROCESS_CHECK, True, "stand-in")
    return screen


def _run(
    browser: Browser,
    base_url: str,
    screen: cs.Screen,
    review: str = "/own_review.html",
    timeout: float = 5.0,
    shots: Path | None = None,
) -> cs.Screen:
    context = cs.new_context(browser, "light")
    try:
        cs.run_own_outlines(context, base_url, screen, timeout, shots, review_path=review)
    finally:
        context.close()
    return screen


def test_outlines_on_the_runs_own_reprocessed_upload_pass(
    browser: Browser, base_url: str, tmp_path: Path, quick_poll: None
) -> None:
    screen = _run(browser, base_url, _after_supersede(), shots=tmp_path)
    assert status(screen, cs.OWN_OUTLINES_CHECK) == "pass", screen.checks
    assert "1 outline drawn inside the image" in detail(screen, cs.OWN_OUTLINES_CHECK)
    # Store name (not printed) and Date (on no line) were passed over; Total was outlined.
    assert "field 3 of 3" in detail(screen, cs.OWN_OUTLINES_CHECK)
    facts = screen.facts["own_outlines"]
    assert facts == {
        "document": "/documents/s1",  # the path only
        "generation": 2,
        "status_seen": ["generation 2: Needs review"],
        "fields_tried": 3,
        "outlines": 1,
        "lines_named": 1,
        "outside": 0,
        "screenshot": facts["screenshot"],
    }
    assert (tmp_path / cs.OWN_OUTLINES_SHOT).is_file()
    assert facts["screenshot"].endswith(cs.OWN_OUTLINES_SHOT)
    # No receipt text in the record: neither the value nor the line.
    assert "4.50" not in repr(screen.as_dict()) and "TOTAL" not in repr(screen.as_dict())


@pytest.mark.parametrize(
    ("own", "words"),
    [
        ("/documents/s1?g2&slow", "did not reach Needs review within 1 s"),
        ("/documents/s1", "did not reach Needs review within 1 s"),  # still generation 1
        ("/documents/s1?g2&accepted", "reached Accepted, not Needs review"),
        ("/documents/s1?g2&dead", "failed at a stage (Failed at extract)"),
    ],
)
def test_a_generation_not_at_review_in_time_is_a_skip_not_a_fail(
    browser: Browser, base_url: str, quick_poll: None, own: str, words: str
) -> None:
    requested: list[str] = []
    screen = _after_supersede(own)
    context = cs.new_context(browser, "light")
    context.on("request", lambda r: requested.append(r.url))
    try:
        cs.run_own_outlines(context, base_url, screen, 1.0, None, review_path="/own_review.html")
    finally:
        context.close()
    assert status(screen, cs.OWN_OUTLINES_CHECK) == "skip", screen.checks
    assert words in detail(screen, cs.OWN_OUTLINES_CHECK)
    assert requested and not any("own_review" in u for u in requested)  # no claim was made
    assert screen.facts["own_outlines"]["status_seen"]
    assert "outlines" not in screen.facts["own_outlines"]


@pytest.mark.parametrize(
    ("query", "words"),
    [
        ("?other", "another document"),
        ("?gen1", "at generation 1, not 2"),
        ("?empty", "no task on the review page"),
    ],
)
def test_a_task_not_the_runs_own_at_the_new_generation_is_a_skip(
    browser: Browser, base_url: str, quick_poll: None, query: str, words: str
) -> None:
    screen = _run(browser, base_url, _after_supersede(), review="/own_review.html" + query)
    assert status(screen, cs.OWN_OUTLINES_CHECK) == "skip", screen.checks
    assert words in detail(screen, cs.OWN_OUTLINES_CHECK)
    assert "outlines" not in screen.facts["own_outlines"]  # nothing was pressed


def test_nothing_with_a_value_on_the_page_is_a_skip(
    browser: Browser, base_url: str, quick_poll: None
) -> None:
    screen = _run(browser, base_url, _after_supersede(), review="/own_review.html?novalue")
    assert status(screen, cs.OWN_OUTLINES_CHECK) == "skip", screen.checks
    assert "no field's value is on a line of this page (2 fields tried)" in detail(
        screen, cs.OWN_OUTLINES_CHECK
    )


def test_an_outline_outside_the_image_fails(
    browser: Browser, base_url: str, quick_poll: None
) -> None:
    screen = _run(browser, base_url, _after_supersede(), review="/own_review.html?outside")
    assert status(screen, cs.OWN_OUTLINES_CHECK) == "fail", screen.checks
    assert "1 outside the image" in detail(screen, cs.OWN_OUTLINES_CHECK)
    assert screen.facts["own_outlines"]["outside"] == 1


def test_a_show_on_page_that_draws_nothing_for_a_named_line_fails(
    browser: Browser, base_url: str, quick_poll: None
) -> None:
    screen = _run(browser, base_url, _after_supersede(), review="/own_review.html?blank")
    assert status(screen, cs.OWN_OUTLINES_CHECK) == "fail", screen.checks
    assert "drew nothing for a value the layout holds" in detail(screen, cs.OWN_OUTLINES_CHECK)
    assert screen.facts["own_outlines"]["outlines"] == 0
    assert screen.facts["own_outlines"]["lines_named"] == 1


@pytest.mark.parametrize(
    ("facts", "reprocessed", "words"),
    [
        ({}, False, "the run's upload did not happen"),
        ({"uploaded_document": "/documents/s1"}, False, "queued no new generation"),
        (
            {"uploaded_document": "/documents/s1", "superseded_flow": {"new_generation": None}},
            True,
            "queued no new generation",
        ),
    ],
)
def test_no_reprocessed_generation_means_not_reached(
    facts: dict, reprocessed: bool, words: str
) -> None:
    """No browser needed: nothing is opened when the superseded flow queued nothing."""
    screen = cs.Screen("/documents", "", "interaction")
    screen.facts.update(facts)
    if reprocessed:
        screen.add(cs.REPROCESS_CHECK, True)
    cs.run_own_outlines(None, "http://127.0.0.1:9/", screen, 1.0)  # type: ignore[arg-type]
    assert status(screen, cs.OWN_OUTLINES_CHECK) == "skip"
    assert words in detail(screen, cs.OWN_OUTLINES_CHECK)


def test_outside_the_runs_own_tenant_it_is_a_named_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without --allow-writes, and with --allow-writes but no --sign-in (the dev tenant), the
    check is a skip naming both flags; the outline step never runs."""
    ran: list[Any] = []
    monkeypatch.setattr(cs, "run_own_outlines", lambda *a: ran.append(a))
    monkeypatch.setattr(cs, "check_upload_write", lambda *a: None)
    monkeypatch.setattr(cs, "run_superseded", lambda *a: None)
    for allow in (False, True):
        screen = cs.Screen("/documents", "", "interaction")
        cs.run_write_checks(None, "http://x/", screen, allow, 1.0)  # type: ignore[arg-type]
        assert status(screen, cs.OWN_OUTLINES_CHECK) == "skip"
        assert "--sign-in --allow-writes" in detail(screen, cs.OWN_OUTLINES_CHECK)
    assert ran == []
    screen = cs.Screen("/documents", "", "interaction")
    cs.run_write_checks(None, "http://x/", screen, True, 3.0, own_tenant=True)  # type: ignore[arg-type]
    assert len(ran) == 1 and ran[0][3] == 3.0  # waits at most --write-timeout
    assert status(screen, cs.OWN_OUTLINES_CHECK) == "skip"  # the stub recorded nothing
    assert cs.OWN_OUTLINES_CHECK in cs.WRITE_CHECKS


def _state(**kw: Any) -> dict[str, Any]:
    base = {
        "summary": True,
        "loading": False,
        "boxes": 1,
        "listed": 1,
        "outside": 0,
        "refused": False,
        "absent": False,
        "failed": False,
        "nowhere": False,
        "prompt": False,
        "not_printed": False,
    }
    return {**base, **kw}


@pytest.mark.parametrize(
    ("state", "pressed", "want"),
    [
        (_state(), True, True),
        (_state(), False, False),
        (_state(prompt=True, boxes=0, listed=0), True, False),
        (_state(failed=True, boxes=0, listed=0), True, False),
        (_state(absent=True, boxes=0, listed=0), True, None),
        (_state(refused=True, boxes=0), True, None),  # the shape differs: honestly not drawn
        (_state(refused=True, boxes=1), True, False),
        (_state(boxes=2, listed=1), True, False),
        (_state(boxes=0, listed=0), True, False),
    ],
)
def test_the_verdict_fails_only_for_outlines_drawn_wrongly(
    state: dict[str, Any], pressed: bool, want: bool | None
) -> None:
    assert cs.own_outline_verdict(state, pressed)[0] is want


def test_source_check_result_status_markup_in_apps_web_src() -> None:
    """The result page's Status rows the wait reads, and the position words it compares."""
    view = WEB.joinpath("components", "document-result.tsx").read_text(encoding="utf-8")
    assert 'aria-labelledby="status-heading"' in view
    for row in ("Position", "Stage status", "Generation"):
        assert f'<dt className="text-muted">{row}</dt>' in view, row
    labels = WEB.joinpath("lib", "status.ts").read_text(encoding="utf-8")
    for word in (cs.NEEDS_REVIEW, *cs.OWN_SETTLED_ELSEWHERE):
        assert re.search(rf':\s*"{word}",', labels), word
    assert 'dead: { symbol: "✗", label: "Failed"' in labels
    mark = WEB.joinpath("components", "status-mark.tsx").read_text(encoding="utf-8")
    assert '<span aria-hidden="true" className="font-mono">' in mark
