"""Follow-up 120: every admin CLI sets up logging through `logs.configure` (plain text, the
redaction backstop) before it does any work. The work itself is stopped at that point."""

import logging
import sys
from collections.abc import Callable
from uuid import uuid4

import pytest

from intake_api import apikeys, dbadmin, devsetup, importer, logs, sessions


class _Configured(Exception):
    pass


TENANT = str(uuid4())
CLIS: list[tuple[str, Callable[[], object], list[str]]] = [
    ("intake-keys", lambda: apikeys.main(["list", "--tenant", TENANT]), []),
    ("intake-users", lambda: sessions.main(["list", "--tenant", TENANT]), []),
    ("intake-db", dbadmin.main, ["intake-db", "migrate"]),
    ("intake-dev", devsetup.main, ["intake-dev", "credentials"]),
    ("intake-import", importer.main, ["intake-import", "--retry", TENANT]),
]


@pytest.mark.parametrize(("name", "run", "argv"), CLIS, ids=[c[0] for c in CLIS])
def test_each_cli_configures_logging_before_any_work(
    monkeypatch: pytest.MonkeyPatch, name: str, run: Callable[[], object], argv: list[str]
) -> None:
    calls: list[tuple[int, str]] = []

    def configure(level: int = logging.INFO, fmt: logs.LogFormat = "json") -> None:
        calls.append((level, fmt))
        raise _Configured  # stop before the command touches a database or a file

    monkeypatch.setattr(logs, "configure", configure)
    if argv:
        monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(_Configured):
        run()
    assert calls == [(logging.WARNING, "text")], name


def test_a_cli_refusing_its_arguments_configures_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []
    monkeypatch.setattr(logs, "configure", lambda *a, **k: calls.append(a))
    with pytest.raises(SystemExit):
        apikeys.main(["list"])  # --tenant missing: argparse exits first
    assert calls == []
