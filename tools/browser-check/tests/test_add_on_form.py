"""Add-ons in the review form (follow-ups 974, 995): `check_add_on_form` adds, tabs through and
removes add-ons on the claimed task and discards them, sending nothing; `check_add_on_save` saves
to the run's own upload only: a refused price stays beside its add-on when another is removed,
and the "Edited in review" marks move up with their line. Stand-in:
tests/fixtures/add_on_form.html, one fault per query; the last test reads apps/web's source for
the ids and words both rely on."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import check_screens as cs
import pytest
from playwright.sync_api import Browser, Page

WEB = Path(__file__).resolve().parents[3] / "apps" / "web" / "src"
OWN = "/documents/s1"


@pytest.fixture
def page(browser: Browser) -> Iterator[Page]:
    context = cs.new_context(browser, "light")
    try:
        yield context.new_page()
    finally:
        context.close()


def _only(screen: cs.Screen, name: str) -> cs.Check:
    [check] = [c for c in screen.checks if c.name == name]
    return check


def _form(page: Page, base_url: str, query: str = "") -> tuple[cs.Check, cs.Screen]:
    page.goto(f"{base_url}add_on_form.html{query}")
    screen = cs.Screen("/review", page.url, "interaction")
    cs.check_add_on_form(page, screen)
    return _only(screen, cs.ADD_ON_FORM_CHECK), screen


def _save(
    page: Page, base_url: str, query: str = "", shots: Path | None = None
) -> tuple[cs.Check, cs.Screen]:
    page.goto(f"{base_url}add_on_form.html{query}")
    screen = cs.Screen("/documents", page.url, "interaction")
    cs.check_add_on_save(page, screen, OWN, 2, shots)
    return _only(screen, cs.ADD_ON_SAVE_CHECK), screen


@pytest.mark.parametrize(
    ("query", "facts"),
    [("", {"lines": 1, "add_ons_of_line_1": 1}), ("?bare", {"lines": 0, "add_ons_of_line_1": 0})],
)
def test_the_form_check_passes_and_saves_nothing(
    page: Page, base_url: str, query: str, facts: dict[str, int]
) -> None:
    check, screen = _form(page, base_url, query)
    assert check.status == "pass", check.detail
    assert screen.facts["add_on_form"] == facts
    assert page.evaluate("window.saves") == 0
    assert page.viewport_size == cs.VIEWPORT  # put back after the 375 px look
    assert "Tea" not in repr(screen.as_dict())  # no receipt text in the record


@pytest.mark.parametrize(
    ("query", "words"),
    [
        ("?nolabel", "inputs without their own label: line-0-add-on-0-price"),
        ("?order", "Tab through an add-on goes"),
        ("?wide", "px wider than its panel while editing"),
        ("?wide375", "px wider than a 375 px window while editing"),
        ("?drop", "after a removal the focus is on the page"),
        ("?drop", "after the last add-on's removal the focus is on the page"),
        ("?dropdiscard", "after Discard the focus is not on Edit fields"),
        ("?sends", "request(s) that could write, unsaved"),
        ("?keeps&bare", "Discard did not leave the receipt's rows as they were"),
    ],
)
def test_each_fault_of_the_form_fails_by_name(
    page: Page, base_url: str, query: str, words: str
) -> None:
    check, _ = _form(page, base_url, query)
    assert check.status == "fail"
    assert words in check.detail


def test_a_task_that_cannot_be_edited_is_a_skip(page: Page, base_url: str) -> None:
    for run in (_form, _save):
        check, _ = run(page, base_url, "?decided")
        assert check.status == "skip"
        assert "no enabled Edit fields button" in check.detail


@pytest.mark.parametrize("query", ["", "?bare"])
def test_the_save_check_passes_on_the_runs_own_task(
    page: Page, base_url: str, query: str, tmp_path: Path
) -> None:
    check, screen = _save(page, base_url, query, tmp_path)
    assert check.status == "pass", check.detail
    assert page.evaluate("window.saves") == (2 if query else 3)
    facts = screen.facts["add_on_save"]
    assert facts["document"] == OWN
    # The stand-in marks a line's name and price; an added add-on's price.
    line = {"line": 2, "add_on": None, "which": "line", "edited": ["name", "price"]}
    kept = {"line": 1, "add_on": 1 if query else 2, "which": "third", "edited": ["price"]}
    assert [r for r in facts["rows"] if r["which"] != ""] == [kept, line]
    if query:  # every line was added, so no mark's move could be judged, and the record says so
        assert "was not checked" in check.detail and "rows_after_line_removal" not in facts
    else:
        assert "the Edited mark moves up with its line" in check.detail
        assert facts["rows_after_line_removal"] == [{**line, "line": 1}]
    assert (tmp_path / cs.ADD_ON_SAVE_SHOT).is_file()


@pytest.mark.parametrize(
    ("query", "words"),
    [
        ("?wrongrow", "not beside the add-on it is about"),
        ("?silent", "the refused input has no message in its own cell"),
        ("?wrongmark", "did not move up with the added line"),
        ("?dropline", "after a line's removal the focus is not on the next line's Remove"),
        ("?dropsave", "after the first save the focus is not on Edit fields"),
    ],
)
def test_each_fault_of_a_save_fails_by_name(
    page: Page, base_url: str, query: str, words: str
) -> None:
    check, _ = _save(page, base_url, query)
    assert check.status == "fail"
    assert words in check.detail


def test_a_price_the_api_takes_fails_and_stops_there(
    page: Page, base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cs, "ACTION_TIMEOUT_MS", 500)
    check, _ = _save(page, base_url, "?accepts")
    assert check.status == "fail"
    assert "was not refused" in check.detail
    assert page.evaluate("window.saves") == 1


@pytest.mark.parametrize("query", ["?other", "?gen1"])
def test_nothing_is_typed_or_saved_on_another_task(page: Page, base_url: str, query: str) -> None:
    check, screen = _save(page, base_url, query)
    assert check.status == "skip"
    assert "not the run's own upload" in check.detail
    assert page.evaluate("window.saves") == 0
    assert page.locator("#field-total").count() == 0  # the form was never opened
    assert "add_on_save" not in screen.facts


def test_without_writes_or_the_runs_own_tenant_the_checks_are_named_skips(
    monkeypatch: pytest.MonkeyPatch, browser: Browser, base_url: str
) -> None:
    monkeypatch.setattr(cs, "check_upload_write", lambda *a: None)
    monkeypatch.setattr(cs, "run_superseded", lambda *a: None)
    ran: list[Any] = []
    monkeypatch.setattr(cs, "check_add_on_save", lambda *a: ran.append(a))
    for allow in (False, True):
        screen = cs.Screen("/documents", "", "interaction")
        cs.run_write_checks(None, "http://x/", screen, allow, 1.0)  # type: ignore[arg-type]
        assert _only(screen, cs.ADD_ON_SAVE_CHECK).status == "skip"
        assert "--sign-in --allow-writes" in _only(screen, cs.ADD_ON_SAVE_CHECK).detail
    assert ran == [] and cs.ADD_ON_SAVE_CHECK in cs.WRITE_CHECKS
    context = cs.new_context(browser, "light")
    try:
        review = cs.run_review_checks(context, base_url, False, path="/add_on_form.html")
    finally:
        context.close()
    assert _only(review, cs.ADD_ON_FORM_CHECK).status == "skip"


def test_source_check_the_ids_and_words_in_apps_web_src() -> None:
    draft = WEB.joinpath("app", "review", "draft.ts").read_text(encoding="utf-8")
    panel = WEB.joinpath("app", "review", "receipt-panel.tsx").read_text(encoding="utf-8")
    bench = WEB.joinpath("app", "review", "review-workbench.tsx").read_text(encoding="utf-8")
    status = WEB.joinpath("lib", "status.ts").read_text(encoding="utf-8")
    assert 'ADD_LINE_ID = "add-line-item"' in draft
    for made in (
        "`line-${line}-add-add-on`",
        "`line-${line}-remove`",
        "`line-${line}-add-on-${index}-remove`",
    ):
        assert made in draft
    for made in ("`line-${i}-${key}`", "`line-${i}-add-on-${j}-${key}`", "`field-${key}`"):
        assert made in panel
    assert "Line {i + 1} add-on {j + 1}" in panel  # the add-on's row header, read after a save
    assert f'title = "{cs.REFUSED_TITLE}"' in bench
    assert "`Saved ${n} ${" in bench
    for words in ("Edit fields", "Save edits", "Discard edits"):
        assert words in bench
    assert f'label: "{cs.EDITED_WORDS}"' in status
