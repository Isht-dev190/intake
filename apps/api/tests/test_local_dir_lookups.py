"""Drive, IMAP and Sentry look into the repo's `infra/local` only from a checkout (follow-up 19).

In an installed copy `devsetup.LOCAL_DIR` (`parents[4]` of the module) is a folder under the
interpreter; a decoy file there is never used. Every folder here is under `tmp_path`: no real
credential file is read.
"""

import logging
import secrets
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from fastapi import Request

from intake_api import drive, imap, observability
from intake_api import settings as settings_module
from intake_api.drive import CLIENT_FILE, DriveConfigError, DriveSettings, client_file_path
from intake_api.imap import MAILBOXES_FILE, ImapConfigError, ImapSettings
from intake_api.settings import local_dir, local_sentry_env_file


def installed_copy(tmp_path: Path) -> tuple[Path, Path]:
    """(module_dir, prefix) of a copy installed under `prefix`, with `parents[4]` = `prefix`."""
    prefix = tmp_path / "venv"
    module_dir = prefix / "lib" / "python3.12" / "site-packages" / "intake_api"
    module_dir.mkdir(parents=True)
    return module_dir, prefix


def checkout(tmp_path: Path) -> Path:
    module_dir = tmp_path / "repo" / "apps" / "api" / "src" / "intake_api"
    module_dir.mkdir(parents=True)
    return module_dir


# -- settings helpers -----------------------------------------------------------------------


def test_local_dir_is_none_in_an_installed_copy(tmp_path: Path) -> None:
    module_dir, prefix = installed_copy(tmp_path)
    (prefix / "infra" / "local").mkdir(parents=True)
    (prefix / "infra" / "local" / "sentry.env").write_text("decoy\n", encoding="utf-8")
    assert local_dir(module_dir=module_dir, repo_root=prefix) is None
    assert local_sentry_env_file(module_dir=module_dir, repo_root=prefix) is None


def test_local_dir_in_a_checkout(tmp_path: Path) -> None:
    module_dir = checkout(tmp_path)
    root = tmp_path / "repo"
    assert local_dir(module_dir=module_dir, repo_root=root) == root / "infra" / "local"
    found = local_sentry_env_file(module_dir=module_dir, repo_root=root)
    assert found == root / "infra" / "local" / "sentry.env"


def test_this_checkout_has_a_local_dir() -> None:
    found = local_dir()
    assert found is not None and found.parts[-2:] == ("infra", "local")
    sentry = local_sentry_env_file()
    assert sentry is not None and sentry.parent == found


# -- Drive ----------------------------------------------------------------------------------


@pytest.fixture
def drive_settings(monkeypatch: pytest.MonkeyPatch) -> DriveSettings:
    monkeypatch.delenv("INTAKE_DRIVE_CLIENT_FILE", raising=False)
    monkeypatch.delenv("INTAKE_CREDENTIALS_DIR", raising=False)
    found = DriveSettings()
    assert found.client_file is None
    return found


def test_drive_in_an_installed_copy_never_reads_the_decoy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drive_settings: DriveSettings
) -> None:
    module_dir, prefix = installed_copy(tmp_path)
    decoy = prefix / "infra" / "local" / "credentials" / "api" / CLIENT_FILE
    decoy.parent.mkdir(parents=True)
    decoy.write_text('{"web": {}}', encoding="utf-8")
    monkeypatch.setattr(
        drive,
        "local_credentials_dir",
        lambda service: settings_module.local_credentials_dir(
            service, module_dir=module_dir, repo_root=prefix
        ),
    )
    with pytest.raises(DriveConfigError, match="INTAKE_CREDENTIALS_DIR"):
        client_file_path(drive_settings)
    with pytest.raises(DriveConfigError):
        drive.load_oauth_client(drive_settings)


def test_drive_uses_the_named_folder_then_the_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drive_settings: DriveSettings
) -> None:
    module_dir = checkout(tmp_path)
    root = tmp_path / "repo"
    monkeypatch.setattr(
        drive,
        "local_credentials_dir",
        lambda service: settings_module.local_credentials_dir(
            service, module_dir=module_dir, repo_root=root
        ),
    )
    expected = root / "infra" / "local" / "credentials" / "deliver" / CLIENT_FILE
    assert client_file_path(drive_settings, "deliver") == expected
    # No file in the checkout's folder: not configured, as before.
    assert drive.load_oauth_client(drive_settings) is None

    named = tmp_path / "mounted"
    monkeypatch.setenv("INTAKE_CREDENTIALS_DIR", str(named))
    assert client_file_path(drive_settings, "deliver") == named / CLIENT_FILE

    explicit = tmp_path / "client.json"
    pinned = drive_settings.model_copy(update={"client_file": explicit})
    assert client_file_path(pinned) == explicit


def _route_runtime() -> drive.DriveRuntime:
    """`drive.runtime` as the first Drive route of a process calls it (no runtime cached yet)."""
    app_settings = SimpleNamespace(allowed_origins=["http://127.0.0.1:3000"])
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=app_settings)))
    return drive.runtime(cast(Request, request))


def test_drive_route_without_a_folder_is_not_configured_at_info(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    drive_settings: DriveSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A deployment that never uses Drive: no folder variable, installed copy. Not an ERROR.
    monkeypatch.setattr(drive, "local_credentials_dir", lambda service: None)
    with caplog.at_level(logging.DEBUG, logger="intake_api.drive"):
        found = _route_runtime()
    assert found.oauth is None
    lines = [r for r in caplog.records if r.name == "intake_api.drive"]
    assert [r.levelno for r in lines] == [logging.INFO]
    assert "not configured" in lines[0].getMessage()


def test_drive_route_with_a_broken_client_file_still_logs_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    drive_settings: DriveSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    folder = tmp_path / "mounted"
    folder.mkdir()
    (folder / CLIENT_FILE).write_text("not json", encoding="utf-8")
    monkeypatch.setenv("INTAKE_CREDENTIALS_DIR", str(folder))
    with caplog.at_level(logging.DEBUG, logger="intake_api.drive"):
        found = _route_runtime()
    assert found.oauth is None
    lines = [r for r in caplog.records if r.name == "intake_api.drive"]
    assert [r.levelno for r in lines] == [logging.ERROR]


# -- IMAP -----------------------------------------------------------------------------------


def test_imap_in_an_installed_copy_has_no_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_dir, prefix = installed_copy(tmp_path)
    decoy = prefix / "infra" / "local" / "credentials" / "imap" / MAILBOXES_FILE
    decoy.parent.mkdir(parents=True)
    decoy.write_text('{"mailboxes": []}', encoding="utf-8")
    monkeypatch.setattr(
        imap,
        "local_credentials_dir",
        lambda service: settings_module.local_credentials_dir(
            service, module_dir=module_dir, repo_root=prefix
        ),
    )
    monkeypatch.delenv("INTAKE_IMAP_CONFIG_DIR", raising=False)
    settings = ImapSettings()
    with pytest.raises(ImapConfigError, match="INTAKE_IMAP_CONFIG_DIR"):
        settings.directory()
    with pytest.raises(ImapConfigError):
        imap.load_mailboxes(settings)
    assert imap.check_config(settings) == 2


def test_imap_uses_its_folder_then_the_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_dir = checkout(tmp_path)
    root = tmp_path / "repo"
    monkeypatch.setattr(
        imap,
        "local_credentials_dir",
        lambda service: settings_module.local_credentials_dir(
            service, module_dir=module_dir, repo_root=root
        ),
    )
    monkeypatch.delenv("INTAKE_IMAP_CONFIG_DIR", raising=False)
    expected = root / "infra" / "local" / "credentials" / "imap"
    assert ImapSettings().directory() == expected
    assert ImapSettings(config_dir=tmp_path).directory() == tmp_path


# -- Sentry ---------------------------------------------------------------------------------


@pytest.fixture
def no_sentry_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("INTAKE_SENTRY_DSN_API", "INTAKE_SENTRY_DSN_WORKER", "INTAKE_SENTRY_DSN_WEB"):
        monkeypatch.delenv(name, raising=False)


def test_sentry_in_an_installed_copy_reads_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sentry_env: None
) -> None:
    module_dir, prefix = installed_copy(tmp_path)
    decoy = prefix / "infra" / "local" / "sentry.env"
    decoy.parent.mkdir(parents=True)
    # Never dialled: load_settings only parses; nothing here calls `init`.
    decoy.write_text(
        f"INTAKE_SENTRY_DSN_API=https://{secrets.token_hex(16)}@127.0.0.1:9/1\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        observability,
        "local_sentry_env_file",
        lambda: settings_module.local_sentry_env_file(module_dir=module_dir, repo_root=prefix),
    )
    loaded = observability.load_settings()
    assert loaded.dsn("api") is None and loaded.dsn("worker") is None


def test_sentry_reads_the_checkout_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sentry_env: None
) -> None:
    module_dir = checkout(tmp_path)
    root = tmp_path / "repo"
    file = root / "infra" / "local" / "sentry.env"
    file.parent.mkdir(parents=True)
    dsn = f"https://{secrets.token_hex(16)}@127.0.0.1:9/2"
    file.write_text(f"INTAKE_SENTRY_DSN_WORKER={dsn}\n", encoding="utf-8")
    monkeypatch.setattr(
        observability,
        "local_sentry_env_file",
        lambda: settings_module.local_sentry_env_file(module_dir=module_dir, repo_root=root),
    )
    assert observability.load_settings().dsn("worker") == dsn
    # The checkout's file absent: no settings from a file, no error.
    file.unlink()
    assert observability.load_settings().dsn("worker") is None
