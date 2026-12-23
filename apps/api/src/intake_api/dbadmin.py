"""Database setup: `intake-db setup` bootstraps the `migrator` role, then runs migrations.

Bootstrap is the only step that needs an admin login. It creates `migrator` (owner of the
schema, CREATEROLE, never superuser or BYPASSRLS) and makes it the database owner. Everything
else, service roles included, is an Alembic migration run as `migrator` (ADR 0009, ADR 0017).
"""

import argparse
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config
from psycopg import sql
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

from intake_api.tenancy import LOCAL_DEV_TENANT_ID

ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


class AdminSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="INTAKE_", extra="ignore")

    # Local defaults: Compose Postgres, trust auth on 127.0.0.1 (compose.yaml).
    admin_database_url: str = "postgresql+psycopg://intake@127.0.0.1:5432/intake"
    migrator_database_url: str = "postgresql+psycopg://migrator@127.0.0.1:5432/intake"


def libpq_dsn(url: str) -> str:
    """A SQLAlchemy URL as a plain libpq connection string."""
    return make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)


def with_database(url: str, *, user: str | None = None, database: str | None = None) -> str:
    parsed = make_url(url)
    if user is not None:
        parsed = parsed.set(username=user, password=None)
    if database is not None:
        parsed = parsed.set(database=database)
    return parsed.render_as_string(hide_password=False)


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


def ensure_dev_tenant(migrator_url: str) -> None:
    """The tenant the API acts for until API keys land (S5.4). Local development only."""
    with psycopg.connect(libpq_dsn(migrator_url)) as conn:
        conn.execute(
            "INSERT INTO tenants (id, slug, name) VALUES (%s, 'local-dev', 'Local development')"
            " ON CONFLICT (id) DO NOTHING",
            (LOCAL_DEV_TENANT_ID,),
        )


def main() -> None:
    parser = argparse.ArgumentParser(prog="intake-db")
    parser.add_argument("action", choices=["setup", "migrate"])
    args = parser.parse_args()
    settings = AdminSettings()
    if args.action == "setup":
        database = make_url(settings.migrator_database_url).database or "intake"
        bootstrap(settings.admin_database_url, database)
    migrate(settings.migrator_database_url)
    if args.action == "setup":
        ensure_dev_tenant(settings.migrator_database_url)
