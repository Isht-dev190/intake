"""Database logins need passwords (follow-up 28; runbook docs/runbooks/local-db-auth.md)."""

import base64
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, NoReturn

import psycopg
import pytest
from pydantic import SecretStr
from sqlalchemy.engine import make_url

from intake_api import devsetup
from intake_api.dbadmin import AdminSettings, scram_sha256, set_role_passwords, with_database
from intake_api.devsetup import (
    DATABASE_PASSWORD_FILE,
    DATABASE_ROLES,
    credentials_dir,
    database_password,
    generate_database_passwords,
    postgres_env_file,
    superuser_password,
    superuser_password_sql,
)
from intake_api.settings import Settings, with_password
from tests.conftest import Db

SAMPLE = "not-a-real-password-0123456789"
# CI sets this (ci.yml), so a Postgres that drifted back to trusting TCP fails the login tests
# instead of skipping them (follow-up 54).
REQUIRE_AUTH = os.environ.get("INTAKE_REQUIRE_DB_AUTH") == "1"


def test_generate_writes_each_password_once(tmp_path: Path) -> None:
    assert generate_database_passwords(tmp_path)
    env = postgres_env_file(tmp_path).read_text(encoding="utf-8")
    assert env.startswith("POSTGRES_PASSWORD=") and env.endswith("\n")
    first = {role: database_password(role, tmp_path) for role in DATABASE_ROLES}
    assert all(first.values()) and len(set(first.values())) == len(DATABASE_ROLES)
    if sys.platform != "win32":
        mode = (credentials_dir("api", tmp_path) / DATABASE_PASSWORD_FILE).stat().st_mode
        assert mode & 0o777 == 0o600
        assert postgres_env_file(tmp_path).stat().st_mode & 0o777 == 0o600

    assert not generate_database_passwords(tmp_path)
    assert {role: database_password(role, tmp_path) for role in DATABASE_ROLES} == first
    assert postgres_env_file(tmp_path).read_text(encoding="utf-8") == env

    assert generate_database_passwords(tmp_path, rotate=True)
    rotated = {role: database_password(role, tmp_path) for role in DATABASE_ROLES}
    assert all(rotated[role] != first[role] for role in DATABASE_ROLES)
    assert postgres_env_file(tmp_path).read_text(encoding="utf-8") != env


def test_generate_fills_in_a_missing_role(tmp_path: Path) -> None:
    generate_database_passwords(tmp_path)
    kept = database_password("api", tmp_path)
    (credentials_dir("deliver", tmp_path) / DATABASE_PASSWORD_FILE).unlink()
    assert generate_database_passwords(tmp_path)
    assert database_password("deliver", tmp_path)
    assert database_password("api", tmp_path) == kept


def test_settings_put_the_password_into_the_url_and_hide_it() -> None:
    settings = Settings(
        database_url="postgresql+psycopg://api@127.0.0.1:5432/intake",
        database_password=SecretStr(SAMPLE),
    )
    assert make_url(settings.database_url).password == SAMPLE
    assert SAMPLE not in repr(settings) and SAMPLE not in str(settings)
    # A password already in the URL wins (an explicit INTAKE_DATABASE_URL, the test fixtures).
    explicit = Settings(
        database_url="postgresql+psycopg://api:other@127.0.0.1:5432/intake",
        database_password=SecretStr(SAMPLE),
    )
    assert make_url(explicit.database_url).password == "other"  # noqa: S105
    assert make_url(Settings(database_url=explicit.database_url).database_url).password == "other"  # noqa: S105


def test_admin_password_comes_from_the_compose_env_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("INTAKE_ADMIN_DATABASE_PASSWORD", raising=False)
    monkeypatch.setenv("POSTGRES_PASSWORD", SAMPLE)
    monkeypatch.setenv("INTAKE_ADMIN_DATABASE_URL", "postgresql+psycopg://intake@db:5432/intake")
    settings = AdminSettings()
    assert make_url(settings.admin_database_url).password == SAMPLE
    assert SAMPLE not in repr(settings)


def test_with_database_drops_the_old_password() -> None:
    """Regression: SQLAlchemy's `URL.set(password=None)` keeps the old password, so every role's
    URL carried the admin's."""
    admin = "postgresql+psycopg://intake:secret@127.0.0.1:5432/intake"
    assert make_url(with_database(admin, user="api")).password is None
    assert make_url(with_password(with_database(admin, user="api"), None)).password is None


def test_scram_verifier_matches_the_servers(admin_sql: psycopg.Connection) -> None:
    admin_sql.execute("DROP ROLE IF EXISTS intake_test_scram_probe")
    admin_sql.execute("CREATE ROLE intake_test_scram_probe")
    try:
        admin_sql.execute("SET password_encryption = 'scram-sha-256'")
        admin_sql.execute(f"ALTER ROLE intake_test_scram_probe PASSWORD '{SAMPLE}'")
        row = admin_sql.execute(
            "SELECT rolpassword FROM pg_authid WHERE rolname = 'intake_test_scram_probe'"
        ).fetchone()
        assert row is not None
        stored: str = row[0]
        iterations, rest = stored.removeprefix("SCRAM-SHA-256$").split(":", 1)
        salt = base64.b64decode(rest.split("$", 1)[0])
        assert scram_sha256(SAMPLE, iterations=int(iterations), salt=salt) == stored
    finally:
        admin_sql.execute("DROP ROLE intake_test_scram_probe")


def test_superuser_password_goes_as_a_verifier_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow-up 53: psql gets the SCRAM verifier on stdin; the password is in neither the script
    nor the argument list."""
    generate_database_passwords(tmp_path)
    password = superuser_password(tmp_path)
    assert password
    calls: list[tuple[list[str], str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((args, kwargs["input"]))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert devsetup.set_superuser_password(tmp_path) == 0
    [(args, script)] = calls
    assert "SCRAM-SHA-256$4096:" in script
    assert ":'verifier'" in script
    assert password not in script
    assert not any(password in arg for arg in args)


def test_superuser_script_takes_only_a_verifier(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="verifier"):
        superuser_password_sql(SAMPLE)
    with pytest.raises(ValueError, match="verifier"):
        superuser_password_sql(scram_sha256(SAMPLE) + "';DROP ROLE x;--")
    assert devsetup.set_superuser_password(tmp_path) == 1  # no postgres.env: nothing is run


def test_set_role_passwords_skips_missing_roles(db: Db) -> None:
    assert set_role_passwords(db.admin, {"intake_no_such_role": SAMPLE}) == []


def _trusts_tcp(admin_sql: psycopg.Connection) -> bool:
    rules = admin_sql.execute(
        "SELECT count(*) FROM pg_hba_file_rules WHERE type LIKE 'host%' AND auth_method = 'trust'"
    ).fetchone()
    return rules is not None and rules[0] > 0


def _skip_or_fail(reason: str) -> NoReturn:
    if REQUIRE_AUTH:
        pytest.fail(f"INTAKE_REQUIRE_DB_AUTH=1 but {reason}")
    pytest.skip(reason)


def _require_password_logins(admin_sql: psycopg.Connection) -> None:
    if _trusts_tcp(admin_sql):
        _skip_or_fail("this Postgres trusts TCP logins (Compose and CI use infra/postgres/)")


def test_required_auth_turns_the_skips_into_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.modules[__name__], "REQUIRE_AUTH", True)
    with pytest.raises(pytest.fail.Exception, match="INTAKE_REQUIRE_DB_AUTH=1"):
        _skip_or_fail("this Postgres trusts TCP logins")
    monkeypatch.setattr(sys.modules[__name__], "REQUIRE_AUTH", False)
    with pytest.raises(pytest.skip.Exception):
        _skip_or_fail("this Postgres trusts TCP logins")


def _connect(db: Db, user: str, password: str | None) -> psycopg.Connection:
    url = make_url(db.admin)
    # No fallback to PGPASSWORD or a ~/.pgpass entry: only the password given here.
    kwargs: dict[str, str] = {"passfile": os.devnull}
    if password is not None:
        kwargs["password"] = password
    return psycopg.connect(
        host=url.host, port=url.port, dbname=url.database, user=user, connect_timeout=5, **kwargs
    )


@pytest.mark.parametrize("user", ["intake", "api"])
@pytest.mark.parametrize("password", [None, "wrong-password"])
def test_login_without_the_right_password_is_refused(
    db: Db,
    admin_sql: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    user: str,
    password: str | None,
) -> None:
    _require_password_logins(admin_sql)
    monkeypatch.delenv("PGPASSWORD", raising=False)
    with pytest.raises(psycopg.OperationalError) as refused:
        _connect(db, user, password).close()
    message = str(refused.value)
    assert "password authentication failed" in message or "no password supplied" in message


def test_login_with_the_roles_own_password_works(
    db: Db, admin_sql: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_password_logins(admin_sql)
    password = database_password("api")
    if password is None:
        _skip_or_fail("no local password for `api`: run `uv run intake-dev credentials`")
    monkeypatch.delenv("PGPASSWORD", raising=False)
    with _connect(db, "api", password) as conn:
        assert conn.execute("SELECT current_user").fetchone() == ("api",)


def test_test_database_urls_never_show_their_password_in_a_repr(db: Db) -> None:
    """Follow-up 82: assertion output and tracebacks print reprs, and CI logs are public."""
    for role in ("api", "deliver", "migrator"):
        url = db.url(role)
        password = make_url(url).password
        if password:
            assert str(password) not in repr(url)
            assert str(password) not in repr(db)
            assert str(password) in url  # the string itself still connects
