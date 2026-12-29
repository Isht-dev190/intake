"""Database setup: `intake-db setup` bootstraps the `migrator` role, then runs migrations.

Bootstrap is the only step that needs an admin login. It creates `migrator` (owner of the
schema, CREATEROLE, never superuser or BYPASSRLS) and makes it the database owner. Everything
else, service roles included, is an Alembic migration run as `migrator` (ADR 0009, ADR 0017).
The admin login also sets each role's password from its local credentials file (as a SCRAM
verifier computed here, so the password itself never reaches the server or its logs).
"""

import argparse
import base64
import hashlib
import hmac
import logging
import secrets
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Self
from uuid import UUID

import psycopg
from alembic import command
from alembic.config import Config
from psycopg import sql
from pydantic import AliasChoices, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

from intake_api import logs
from intake_api.devsetup import DATABASE_ROLES, REPO_ROOT, database_password, postgres_env_file
from intake_api.settings import is_loopback, local_dir, with_password
from intake_api.tenancy import LOCAL_DEV_TENANT_ID

ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


def local_postgres_env_file(
    *, module_dir: Path | None = None, repo_root: Path = REPO_ROOT
) -> Path | None:
    """`infra/local/postgres.env` of the checkout this package runs from, or None outside a
    checkout (`settings.local_dir`, follow-up 790): an installed copy needs its variables."""
    root = local_dir(module_dir=module_dir, repo_root=repo_root)
    return postgres_env_file(root) if root is not None else None


def local_database_password(
    role: str, *, module_dir: Path | None = None, repo_root: Path = REPO_ROOT
) -> str | None:
    """The role's password from the checkout's local credentials file, or None outside a
    checkout (`settings.local_dir`) or when the file is absent or empty."""
    root = local_dir(module_dir=module_dir, repo_root=repo_root)
    return database_password(role, root) if root is not None else None


class AdminSettings(BaseSettings):
    # The superuser password is read from the same gitignored env file Compose gives the db, in a
    # checkout only; an installed copy reads no file (INTAKE_ADMIN_DATABASE_PASSWORD instead).
    model_config = SettingsConfigDict(
        env_prefix="INTAKE_", extra="ignore", env_file=local_postgres_env_file()
    )

    # Local defaults: the Compose Postgres on 127.0.0.1 (compose.yaml). Passwords are put into
    # the URLs unless a URL has one already; the URLs are kept out of the repr.
    admin_database_url: str = Field(
        default="postgresql+psycopg://intake@127.0.0.1:5432/intake", repr=False
    )
    admin_database_password: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("INTAKE_ADMIN_DATABASE_PASSWORD", "POSTGRES_PASSWORD"),
    )
    migrator_database_url: str = Field(
        default="postgresql+psycopg://migrator@127.0.0.1:5432/intake", repr=False
    )
    # Else the local credentials file of `migrator`.
    migrator_database_password: SecretStr | None = None

    @model_validator(mode="after")
    def _passwords_into_urls(self) -> Self:
        if self.migrator_database_password is None:
            local = local_database_password("migrator")
            self.migrator_database_password = SecretStr(local) if local else None
        self.admin_database_url = with_password(
            self.admin_database_url, self.admin_database_password
        )
        self.migrator_database_url = with_password(
            self.migrator_database_url, self.migrator_database_password
        )
        return self


def libpq_dsn(url: str) -> str:
    """A SQLAlchemy URL as a plain libpq connection string."""
    return make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)


def with_database(url: str, *, user: str | None = None, database: str | None = None) -> str:
    parsed = make_url(url)
    if user is not None:
        # `set` leaves a field unchanged when given None, so the old password would stay.
        parsed = parsed._replace(username=user, password=None)
    if database is not None:
        parsed = parsed.set(database=database)
    return parsed.render_as_string(hide_password=False)


def scram_sha256(password: str, *, iterations: int = 4096, salt: bytes | None = None) -> str:
    """A Postgres SCRAM-SHA-256 verifier (RFC 5802/7677), what the server stores for a login.
    No SASLprep: the generated passwords are ASCII, which it leaves unchanged."""
    salt = salt if salt is not None else secrets.token_bytes(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    stored_key = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
    server_key = hmac.digest(salted, b"Server Key", "sha256")

    def b64(raw: bytes) -> str:
        return base64.b64encode(raw).decode("ascii")

    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


def local_role_passwords() -> dict[str, str]:
    """Each role's password from its local credentials file (`intake-dev credentials`)."""
    found = {role: local_database_password(role) for role in DATABASE_ROLES}
    return {role: password for role, password in found.items() if password}


def set_role_passwords(admin_url: str, passwords: Mapping[str, str]) -> list[str]:
    """Set the password of each listed role that exists. Returns the roles set."""
    done: list[str] = []
    with psycopg.connect(libpq_dsn(admin_url), autocommit=True) as conn:
        for role, password in passwords.items():
            if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
                continue
            # Utility statements take no bind parameters; the verifier is quoted as a literal.
            conn.execute(
                sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(scram_sha256(password))
                )
            )
            done.append(role)
    return done


def bootstrap(admin_url: str, database: str, *, recreate: bool = False) -> None:
    with psycopg.connect(libpq_dsn(admin_url), autocommit=True) as conn:
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = 'migrator'").fetchone()
        if not exists:
            conn.execute("CREATE ROLE migrator LOGIN CREATEROLE NOSUPERUSER NOBYPASSRLS")
        db = sql.Identifier(database)
        if recreate:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(db))
            conn.execute(sql.SQL("CREATE DATABASE {} OWNER migrator").format(db))
        else:
            # The database owner owns schema `public` (Postgres 15+), so `migrator` can grant on it.
            conn.execute(sql.SQL("ALTER DATABASE {} OWNER TO migrator").format(db))


def migrate(migrator_url: str, revision: str = "head") -> None:
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", migrator_url.replace("%", "%%"))
    command.upgrade(cfg, revision)


def wants_dev_tenant(migrator_url: str, choice: str = "auto") -> bool:
    """Whether `setup` creates the `local-dev` tenant (follow-up 16): `yes` or `no` as given;
    `auto` only for a database on a loopback host, so a database anywhere else never gets a
    tenant that any loopback API caller with no credential acts for (ADR 0019)."""
    if choice in ("yes", "no"):
        return choice == "yes"
    if choice != "auto":
        raise ValueError(f"not a dev-tenant choice: {choice!r}")
    return is_loopback(make_url(migrator_url).host or "")


class DevTenantClash(RuntimeError):
    """Another tenant holds the local-dev tenant's slug or name (follow-up 720)."""


def ensure_dev_tenant(
    migrator_url: str,
    *,
    tenant_id: UUID = LOCAL_DEV_TENANT_ID,
    slug: str = "local-dev",
    name: str = "Local development",
) -> None:
    """The tenant the API acts for until API keys land (S5.4). Local development only.

    Created if missing, else left as it is. A tenant that already holds its slug, or its name
    under the name key (migration 0032; a writer other than `intake-tenants`, which refuses the
    fixed names), is a `DevTenantClash` naming which, not a raw unique violation; nothing is
    written then. The keyword arguments exist for the tests."""
    # The name check of `intake-tenants` (migration 0032's key); tenants imports this module.
    from intake_api.tenants import _SAME_NAME

    with psycopg.connect(libpq_dsn(migrator_url)) as conn:
        conn.execute(
            "INSERT INTO tenants (id, slug, name) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (tenant_id, slug, name),
        )
        if conn.execute("SELECT 1 FROM tenants WHERE id = %s", (tenant_id,)).fetchone():
            return
        held = [
            what
            for what, query, value in (
                ("slug", "SELECT slug FROM tenants WHERE slug = %s", slug),
                ("name", _SAME_NAME, name),
            )
            if conn.execute(query, (value,)).fetchone()
        ]
    raise DevTenantClash(
        f"the local-dev tenant can't be created: another tenant holds its"
        f" {' and '.join(held) or 'slug or name'} ({slug!r}, {name!r}); free them"
        " (`intake-tenants list` shows the tenants), then run setup again"
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="intake-db")
    parser.add_argument("action", choices=["setup", "migrate"])
    parser.add_argument(
        "--dev-tenant",
        choices=["auto", "yes", "no"],
        default="auto",
        help="setup: create the local-dev tenant (auto: only for a database on a loopback host)",
    )
    args = parser.parse_args()
    # A command a person runs: its output is printed; log lines (its own and its libraries')
    # go through the same redaction backstop as every entry point, as plain text (follow-up 120).
    logs.configure(logging.WARNING, "text")
    settings = AdminSettings()
    if args.action == "setup":
        database = make_url(settings.migrator_database_url).database or "intake"
        bootstrap(settings.admin_database_url, database)
        # Before migrating, for `migrator`; after, for the service roles the migrations create.
        passwords = local_role_passwords()
        set_role_passwords(settings.admin_database_url, passwords)
    migrate(settings.migrator_database_url)
    if args.action == "setup":
        done = set(set_role_passwords(settings.admin_database_url, passwords))
        # Names from the fixed role list, so nothing derived from the password map is printed.
        set_names = [role for role in DATABASE_ROLES if role in done]
        missing = [role for role in DATABASE_ROLES if role not in done]
        print(f"set passwords for roles: {', '.join(set_names) or 'none'}")
        if missing:
            print(f"no password set for: {', '.join(missing)} (run `intake-dev credentials`)")
        if wants_dev_tenant(settings.migrator_database_url, args.dev_tenant):
            try:
                ensure_dev_tenant(settings.migrator_database_url)
            except DevTenantClash as exc:
                sys.exit(str(exc))
        else:
            print("no local-dev tenant created (not a loopback database; --dev-tenant yes forces)")
