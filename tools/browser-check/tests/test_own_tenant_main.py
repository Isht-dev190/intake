"""Follow-up 95, main()'s wiring: with `--sign-in --allow-writes` the interaction screen's upload
and superseded flow are left out of run_interactions and run in the run's own tenant after the
sign-in cases; otherwise nothing changes. Every browser phase is stubbed; only the web probe
reaches the fixture server. (Apart from test_own_tenant_writes.py: main() starts Playwright
itself, which can't run while that module's browser fixture is open.)"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import check_screens as cs
import pytest
import sign_in as si

SECOND_ID = "0d6f7a8e-1c2b-4f3a-9e8d-7c6b5a4f3e2d"


def _wire(monkeypatch: pytest.MonkeyPatch, order: list[Any]) -> None:
    """main() with every browser phase stubbed except the web probe (the fixture server)."""

    def prepare(self: si.SignInRun) -> None:
        self.second_tenant = SECOND_ID
        for role, tenant in (("first", str(si.LOCAL_DEV_TENANT_ID)), ("second", SECOND_ID)):
            self.accounts[role] = si.Account(role, tenant, role, None, f"{role}@x.test", "p" * 32)
            self.accounts[role].created = True

    def first_sign_in(self: si.SignInRun, browser: Any, web: str, shots: Any) -> cs.Screen:
        self.first_cookies = [{"name": "first", "value": "x", "url": web}]
        order.append("first sign-in")
        screen = cs.Screen("/sign-in (first account)", "", si.BUILD)
        screen.add("signed in", True)
        return screen

    def interactions(*a: Any, writes_elsewhere: bool = False) -> cs.Screen:
        order.append(("interactions", writes_elsewhere))
        screen = cs.Screen("/documents", "", "interaction")
        screen.add("inbox j/k", True)
        return screen

    def cases(self: si.SignInRun, *a: Any) -> list[cs.Screen]:
        order.append("sign-in cases")
        return []

    def writes(
        self: si.SignInRun, browser: Any, web: str, screen: cs.Screen, t: float, shots: Any
    ) -> None:
        order.append(("own-tenant writes", screen.path))
        screen.add(si.OWN_TENANT_CHECK, True)
        for name in cs.WRITE_CHECKS:
            screen.add(name, True)

    def build(*a: Any, **kw: Any) -> list[cs.Screen]:
        order.append("screens")
        return []

    monkeypatch.setattr(si.SignInRun, "prepare", prepare)
    monkeypatch.setattr(si.SignInRun, "first_sign_in", first_sign_in)
    monkeypatch.setattr(si.SignInRun, "run", cases)
    monkeypatch.setattr(si.SignInRun, "own_tenant_writes", writes)
    monkeypatch.setattr(si.SignInRun, "cleanup", lambda self: order.append("cleanup"))
    monkeypatch.setattr(cs, "check_build", build)
    monkeypatch.setattr(cs, "run_interactions", interactions)


def _main(tmp_path: Path, base_url: str, *extra: str) -> dict:
    cs.main(
        [
            "--web-url",
            base_url,
            "--record-dir",
            str(tmp_path / "runs"),
            "--no-screenshots",
            *extra,
        ]
    )
    return json.loads(next((tmp_path / "runs").glob("browser-check-*.json")).read_text("utf-8"))


def test_with_sign_in_and_allow_writes_the_writes_come_after_the_sign_in_cases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str
) -> None:
    order: list[Any] = []
    _wire(monkeypatch, order)
    record = _main(tmp_path, base_url, "--sign-in", "--allow-writes")
    assert order == [
        "first sign-in",
        "screens",
        ("interactions", True),
        "sign-in cases",
        ("own-tenant writes", "/documents"),
        "cleanup",
    ]
    interaction = next(s for s in record["screens"] if s["build"] == "interaction")
    names = [c["name"] for c in interaction["checks"]]
    assert names.count(cs.UPLOAD_CHECK) == 1 and si.OWN_TENANT_CHECK in names


@pytest.mark.parametrize("extra", [("--sign-in",), ("--allow-writes",), ()])
def test_otherwise_the_writes_stay_in_the_interactions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str, extra: tuple[str, ...]
) -> None:
    """Without --sign-in, or without --allow-writes, today's behaviour: run_interactions does
    its own write checks (writes or skips) and nothing runs in the run's tenant."""
    order: list[Any] = []
    _wire(monkeypatch, order)
    _main(tmp_path, base_url, *extra)
    assert ("interactions", False) in order
    assert not any(isinstance(o, tuple) and o[0] == "own-tenant writes" for o in order)


def test_a_break_in_the_sign_in_cases_leaves_the_write_checks_named_skips(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str
) -> None:
    order: list[Any] = []
    _wire(monkeypatch, order)

    def explode(self: si.SignInRun, *a: Any) -> list[cs.Screen]:
        raise RuntimeError("a sign-in case broke")

    monkeypatch.setattr(si.SignInRun, "run", explode)
    record = _main(tmp_path, base_url, "--sign-in", "--allow-writes")
    assert record["error"].startswith("RuntimeError")
    interaction = next(s for s in record["screens"] if s["build"] == "interaction")
    for name in cs.WRITE_CHECKS:
        check = next(c for c in interaction["checks"] if c["name"] == name)
        assert check["status"] == "skip" and "broke first" in check["detail"]
    assert "cleanup" in order
