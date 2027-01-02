"""Where `load_settings` takes its database URL and credential folder from (follow-ups 23, 19).

No real credential file is read: every folder here is under `tmp_path`.
"""

import os
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url

from intake_api import settings as settings_module
from intake_api.settings import load_settings, local_credentials_dir, secrets_dir_for

FILE_URL = "postgresql+psycopg://from_file@db.test:5432/other"
ENV_URL = "postgresql+psycopg://from_env@env.test:5432/intake"


@pytest.fixture
def secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty credentials folder named by `INTAKE_CREDENTIALS_DIR`, and no database URL in
    the environment (conftest sets one for the other tests)."""
    folder = tmp_path / "credentials"
    folder.mkdir()
    monkeypatch.setenv("INTAKE_CREDENTIALS_DIR", str(folder))
    for name in [n for n in os.environ if n.lower() == "intake_database_url"]:
        monkeypatch.delenv(name)
    return folder


# -- follow-up 23: a database_url secrets file wins over the role default --------------------


def test_a_database_url_file_wins_over_the_role_default(secrets: Path) -> None:
    (secrets / "intake_database_url").write_text(FILE_URL, encoding="utf-8")
    url = make_url(load_settings("extract").database_url)
    assert (url.username, url.host, url.database) == ("from_file", "db.test", "other")


def test_without_a_url_source_the_service_gets_its_own_role(secrets: Path) -> None:
    # A file for another setting doesn't count as a URL source.
    (secrets / "intake_s3_region").write_text("eu-test-1", encoding="utf-8")
    settings = load_settings("extract")
    url = make_url(settings.database_url)
    assert (url.username, url.host, url.database) == ("extract", "127.0.0.1", "intake")
    assert settings.s3_region == "eu-test-1"


@pytest.mark.filterwarnings("ignore:attempted to load secret file:UserWarning")
def test_a_folder_named_like_the_url_is_not_a_url_source(secrets: Path) -> None:
    (secrets / "intake_database_url").mkdir()
    assert make_url(load_settings("validate").database_url).username == "validate"


def test_the_file_name_is_matched_without_case_as_pydantic_settings_does(secrets: Path) -> None:
    (secrets / "INTAKE_Database_URL").write_text(FILE_URL, encoding="utf-8")
    assert make_url(load_settings("extract").database_url).username == "from_file"


def test_the_environment_still_wins_over_the_file(
    secrets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (secrets / "intake_database_url").write_text(FILE_URL, encoding="utf-8")
    monkeypatch.setenv("INTAKE_DATABASE_URL", ENV_URL)
    assert make_url(load_settings("extract").database_url).username == "from_env"


def test_the_environment_wins_without_any_credentials_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INTAKE_CREDENTIALS_DIR", str(tmp_path / "missing"))
    monkeypatch.setenv("INTAKE_DATABASE_URL", ENV_URL)
    assert make_url(load_settings("extract").database_url).username == "from_env"


# -- follow-up 19: no credential lookup outside the repo checkout ---------------------------


def test_an_installed_copy_looks_for_no_local_credentials(tmp_path: Path) -> None:
    """In an installed copy `parents[4]` of the module is a folder under the interpreter; a
    decoy `infra/local/credentials/api` there is never used."""
    prefix = tmp_path / "venv"
    module_dir = prefix / "lib" / "python3.12" / "site-packages" / "intake_api"
    module_dir.mkdir(parents=True)
    decoy = prefix / "infra" / "local" / "credentials" / "api"
    decoy.mkdir(parents=True)
    assert local_credentials_dir("api", module_dir=module_dir, repo_root=prefix) is None


def test_a_checkout_finds_its_own_local_credentials(tmp_path: Path) -> None:
    module_dir = tmp_path / "apps" / "api" / "src" / "intake_api"
    module_dir.mkdir(parents=True)
    found = local_credentials_dir("deliver", module_dir=module_dir, repo_root=tmp_path)
    assert found == tmp_path / "infra" / "local" / "credentials" / "deliver"


def test_this_checkout_is_recognised() -> None:
    found = local_credentials_dir("api")
    assert found is not None and found.parts[-4:] == ("infra", "local", "credentials", "api")


def test_no_folder_at_all_means_no_secrets_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("INTAKE_CREDENTIALS_DIR", raising=False)
    monkeypatch.setattr(settings_module, "local_credentials_dir", lambda service: None)
    assert secrets_dir_for("api") is None
    monkeypatch.setenv("INTAKE_CREDENTIALS_DIR", str(tmp_path / "missing"))
    assert secrets_dir_for("api") is None
    monkeypatch.setenv("INTAKE_CREDENTIALS_DIR", str(tmp_path))
    assert secrets_dir_for("api") == tmp_path


# -- the extract mode setting (ADR 0014) ------------------------------------------------------


def test_the_extract_mode_is_unset_by_default(
    secrets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unset: each provider runs its own default (ADR 0014; `tests/test_extract_modes.py`)."""
    for name in [n for n in os.environ if n.lower() == "intake_extract_mode"]:
        monkeypatch.delenv(name)
    assert load_settings("extract").extract_mode is None


def test_the_extract_mode_setting_still_overrides_the_default(
    secrets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INTAKE_EXTRACT_MODE", "text")
    assert load_settings("extract").extract_mode == "text"
    for wrong in ("pdf", ""):  # negative: not a mode; an empty value is not "unset"
        monkeypatch.setenv("INTAKE_EXTRACT_MODE", wrong)
        with pytest.raises(ValueError, match="extract_mode"):
            load_settings("extract")
