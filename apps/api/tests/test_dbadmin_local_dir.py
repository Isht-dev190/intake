"""`intake-db setup` looks into the repo's `infra/local` only from a checkout (follow-up 790),
as Drive, IMAP and Sentry do (`test_local_dir_lookups.py`). Every folder here is under
`tmp_path`: no real credential file is read."""

import secrets
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url

from intake_api import dbadmin
from intake_api import settings as settings_module
from intake_api.devsetup import (
    DATABASE_PASSWORD_FILE,
    DATABASE_ROLES,
    LOCAL_DIR,
    credentials_dir,
    postgres_env_file,
)


def installed_copy(tmp_path: Path) -> tuple[Path, Path]:
    """(module_dir, prefix) of a copy installed under `prefix`, with `parents[4]` = `prefix`."""
    prefix = tmp_path / "venv"
    module_dir = prefix / "lib" / "python3.12" / "site-packages" / "intake_api"
    module_dir.mkdir(parents=True)
    return module_dir, prefix


def checkout(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "repo"
    module_dir = root / "apps" / "api" / "src" / "intake_api"
    module_dir.mkdir(parents=True)
    return module_dir, root


def write_decoys(root: Path) -> dict[str, str]:
    """A postgres.env and a password file per role under `root/infra/local`; never dialled."""
    local = root / "infra" / "local"
    local.mkdir(parents=True, exist_ok=True)
    postgres_env_file(local).write_text(
        f"POSTGRES_PASSWORD={secrets.token_urlsafe(16)}\n", encoding="utf-8"
    )
    written: dict[str, str] = {}
    for role in DATABASE_ROLES:
        path = credentials_dir(role, local) / DATABASE_PASSWORD_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        written[role] = secrets.token_urlsafe(16)
        path.write_text(written[role], encoding="utf-8")
    return written


def point_local_dir(monkeypatch: pytest.MonkeyPatch, module_dir: Path, repo_root: Path) -> None:
    monkeypatch.setattr(
        dbadmin,
        "local_dir",
        lambda **_: settings_module.local_dir(module_dir=module_dir, repo_root=repo_root),
    )


def test_an_installed_copy_reads_no_local_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_dir, prefix = installed_copy(tmp_path)
    write_decoys(prefix)
    found = dbadmin.local_postgres_env_file(module_dir=module_dir, repo_root=prefix)
    assert found is None
    for role in DATABASE_ROLES:
        assert (
            dbadmin.local_database_password(role, module_dir=module_dir, repo_root=prefix) is None
        )

    point_local_dir(monkeypatch, module_dir, prefix)
    assert dbadmin.local_role_passwords() == {}
    monkeypatch.delenv("INTAKE_MIGRATOR_DATABASE_PASSWORD", raising=False)
    admin = dbadmin.AdminSettings(_env_file=None)
    assert admin.migrator_database_password is None
    assert make_url(admin.migrator_database_url).password is None


def test_an_installed_copy_still_takes_its_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_dir, prefix = installed_copy(tmp_path)
    write_decoys(prefix)
    point_local_dir(monkeypatch, module_dir, prefix)
    named = secrets.token_urlsafe(16)
    monkeypatch.setenv("INTAKE_MIGRATOR_DATABASE_PASSWORD", named)
    admin = dbadmin.AdminSettings(_env_file=None)
    assert admin.migrator_database_password is not None
    assert admin.migrator_database_password.get_secret_value() == named


def test_a_checkout_reads_its_local_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module_dir, root = checkout(tmp_path)
    written = write_decoys(root)
    found = dbadmin.local_postgres_env_file(module_dir=module_dir, repo_root=root)
    assert found == root / "infra" / "local" / "postgres.env"
    password = dbadmin.local_database_password("api", module_dir=module_dir, repo_root=root)
    assert password == written["api"]

    point_local_dir(monkeypatch, module_dir, root)
    assert dbadmin.local_role_passwords() == written
    monkeypatch.delenv("INTAKE_MIGRATOR_DATABASE_PASSWORD", raising=False)
    admin = dbadmin.AdminSettings(_env_file=None)
    assert admin.migrator_database_password is not None
    assert admin.migrator_database_password.get_secret_value() == written["migrator"]


def test_a_checkout_without_files_has_no_passwords(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_dir, root = checkout(tmp_path)
    assert dbadmin.local_database_password("api", module_dir=module_dir, repo_root=root) is None
    point_local_dir(monkeypatch, module_dir, root)
    assert dbadmin.local_role_passwords() == {}


def test_this_checkout_uses_its_postgres_env_file() -> None:
    # The worktree running the tests is a checkout: the class reads the usual file (whether it
    # exists is pydantic-settings' check; its contents are not read here).
    assert dbadmin.AdminSettings.model_config.get("env_file") == postgres_env_file(LOCAL_DIR)
