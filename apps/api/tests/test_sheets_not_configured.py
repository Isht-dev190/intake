"""The Sheets routes' runtime logs "not configured" at INFO, a broken client file at ERROR
(follow-up 801), as the Drive routes do (`test_local_dir_lookups.py`). No real credential file
is read: every folder is under `tmp_path`, or there is none."""

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from fastapi import Request

from intake_api import drive, sheets
from intake_api.drive import CLIENT_FILE


@pytest.fixture(autouse=True)
def no_folder_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("INTAKE_SHEETS_CLIENT_FILE", "INTAKE_CREDENTIALS_DIR"):
        monkeypatch.delenv(name, raising=False)


def _route_runtime() -> sheets.SheetsRuntime:
    """`sheets.runtime` as the first Sheets route of a process calls it (nothing cached)."""
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    return sheets.runtime(cast(Request, request))


def _lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "intake_api.sheets"]


def test_sheets_route_without_a_folder_is_not_configured_at_info(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # An installed copy with no folder variable: the ordinary "not configured" state.
    monkeypatch.setattr(drive, "local_credentials_dir", lambda service: None)
    with caplog.at_level(logging.DEBUG, logger="intake_api.sheets"):
        found = _route_runtime()
    assert found.oauth is None
    lines = _lines(caplog)
    assert [r.levelno for r in lines] == [logging.INFO]
    assert "not configured" in lines[0].getMessage()
    assert "INTAKE_CREDENTIALS_DIR" in lines[0].getMessage()


def test_sheets_route_with_a_broken_client_file_still_logs_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    folder = tmp_path / "mounted"
    folder.mkdir()
    (folder / CLIENT_FILE).write_text("not json", encoding="utf-8")
    monkeypatch.setenv("INTAKE_CREDENTIALS_DIR", str(folder))
    with caplog.at_level(logging.DEBUG, logger="intake_api.sheets"):
        found = _route_runtime()
    assert found.oauth is None
    lines = _lines(caplog)
    assert [r.levelno for r in lines] == [logging.ERROR]
    assert "not JSON" in lines[0].getMessage()


def test_sheets_route_with_an_empty_folder_logs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A folder without the client file: not configured, silently, as before the change.
    monkeypatch.setenv("INTAKE_CREDENTIALS_DIR", str(tmp_path))
    with caplog.at_level(logging.DEBUG, logger="intake_api.sheets"):
        found = _route_runtime()
    assert found.oauth is None
    assert _lines(caplog) == []
