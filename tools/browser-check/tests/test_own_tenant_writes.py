"""Follow-up 95 under `--sign-in --allow-writes`: the upload and the superseded flow run in the
tenant made for the run, signed in as its account, after the other sign-in cases. Stand-ins
only: the operator CLIs are faked, sign-in is stubbed (it sets a cookie the upload stub looks
for), the upload is stubbed as in test_wave26.py, and /review is conftest's stand-in."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import check_screens as cs
import pytest
import sign_in as si
from playwright.sync_api import Browser

SECOND_ID = "0d6f7a8e-1c2b-4f3a-9e8d-7c6b5a4f3e2d"
RUN_ID = "browser-check-20261230-010000-ab12"
SLUG = "bc-20261230-010000-ab12"
MARK = {"name": "own-tenant-session", "value": "stand-in"}


class FakeCli:
    def __call__(self, argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        out = f"{SECOND_ID}\n" if "intake-tenants" in argv else "ok\n"
        return subprocess.CompletedProcess(argv, 0, out, "")


def _run(*extra: str) -> si.SignInRun:
    w = si.Withheld()
    run = si.SignInRun(
        RUN_ID,
        cs.parse_args(["--sign-in", "--allow-writes", *extra]),
        si.Admin(w, Path("/nowhere"), FakeCli()),
        w,
    )
    run.prepare()
    return run


def status(screen: cs.Screen, name: str) -> str:
    found = [c.status for c in screen.checks if c.name == name]
    assert len(found) == 1, (name, screen.checks)
    return found[0]


def detail(screen: cs.Screen, name: str) -> str:
    return next(c.detail for c in screen.checks if c.name == name)


def _stub_flow(monkeypatch: pytest.MonkeyPatch, base_url: str, seen: list[Any]) -> None:
    """The upload stubbed (it records whether its context holds the own-tenant session), the
    superseded flow real against the stand-in review page."""

    def upload(context: Any, base: str, screen: cs.Screen, timeout: float) -> None:
        names = {c["name"] for c in context.cookies()}
        seen.append(("upload", MARK["name"] in names, timeout))
        screen.add(cs.UPLOAD_CHECK, True, "stubbed")
        screen.facts.update(
            {"uploaded_document": "/documents/s1", "upload_status_words": ["Needs review"]}
        )

    monkeypatch.setattr(cs, "check_upload_write", upload)
    original = cs.run_superseded
    monkeypatch.setattr(
        cs, "run_superseded", lambda c, b, s: original(c, b, s, review_path="/supersede.html")
    )
    outlines = cs.run_own_outlines
    monkeypatch.setattr(
        cs,
        "run_own_outlines",
        lambda c, b, s, t, shots: (
            seen.append(("outlines", t, shots)),
            outlines(c, b, s, t, shots, review_path="/own_review.html"),
        ),
    )


def _screen(base_url: str) -> cs.Screen:
    return cs.Screen("/documents", urljoin(base_url, "/documents"), "interaction")


def test_the_writes_run_signed_in_as_the_runs_own_tenant(
    browser: Browser, base_url: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run = _run()
    seen: list[Any] = []
    _stub_flow(monkeypatch, base_url, seen)

    def sign_in(page: Any, base: str, screen: cs.Screen, account: si.Account) -> bool:
        seen.append(("sign-in", account.role, account.tenant_id))
        page.context.add_cookies([{**MARK, "url": base}])
        screen.add("signs in and lands on /documents (second account)", True, "/documents")
        return True

    monkeypatch.setattr(run, "sign_in", sign_in)
    screen = _screen(base_url)
    run.own_tenant_writes(browser, base_url, screen, 7.0, tmp_path)
    assert seen == [
        ("sign-in", "second", SECOND_ID),
        ("upload", True, 7.0),
        ("outlines", 7.0, tmp_path),  # after the superseded flow, bounded by --write-timeout
    ]
    assert screen.facts["write_tenant"] == SLUG
    assert status(screen, si.OWN_TENANT_CHECK) == "pass"
    assert SLUG in detail(screen, si.OWN_TENANT_CHECK)
    for name in cs.SUPERSEDE_CHECKS:
        assert status(screen, name) == "pass", (name, screen.checks)
    # Follow-up 299: the reprocessed generation (2) reached review and its outlines were drawn.
    assert status(screen, cs.OWN_OUTLINES_CHECK) == "pass", screen.checks
    assert screen.facts["own_outlines"]["generation"] == 2
    assert screen.facts["own_outlines"]["document"] == "/documents/s1"
    assert (tmp_path / cs.OWN_OUTLINES_SHOT).is_file()
    # The record names the tenant by its slug only, and says the upload happened there.
    assert set(screen.facts) >= {"write_tenant", "uploaded_document", "superseded_flow"}
    assert "uploaded into the run's tenant" in run.block()["writes"]
    assert "second model call" in run.block()["writes"]


def test_a_failed_own_tenant_sign_in_writes_nothing(
    browser: Browser, base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _run()
    seen: list[Any] = []
    _stub_flow(monkeypatch, base_url, seen)

    def sign_in(page: Any, base: str, screen: cs.Screen, account: si.Account) -> bool:
        screen.add("signs in and lands on /documents (second account)", False, "still on /sign-in")
        return False

    monkeypatch.setattr(run, "sign_in", sign_in)
    screen = _screen(base_url)
    run.own_tenant_writes(browser, base_url, screen, 7.0)
    assert seen == []
    assert status(screen, si.OWN_TENANT_CHECK) == "fail"
    assert "still on /sign-in" in detail(screen, si.OWN_TENANT_CHECK)
    for name in cs.WRITE_CHECKS:
        assert status(screen, name) == "skip"
        assert "not signed in to the run's own tenant" in detail(screen, name)


def test_no_own_account_means_no_writes(
    browser: Browser, base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _run()
    run.accounts["second"].created = False
    seen: list[Any] = []
    _stub_flow(monkeypatch, base_url, seen)
    monkeypatch.setattr(run, "sign_in", lambda *a: seen.append("sign-in") or True)
    screen = _screen(base_url)
    run.own_tenant_writes(browser, base_url, screen, 7.0)
    assert seen == []
    assert status(screen, si.OWN_TENANT_CHECK) == "fail"
    for name in cs.WRITE_CHECKS:
        assert status(screen, name) == "skip"


def test_without_allow_writes_the_block_says_no_upload() -> None:
    w = si.Withheld()
    run = si.SignInRun(RUN_ID, cs.parse_args(["--sign-in"]), si.Admin(w, Path("/x"), FakeCli()), w)
    assert "uploaded" not in run.block()["writes"]
