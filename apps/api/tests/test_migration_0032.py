"""Migration 0032 (follow-up 570): a unique index on the tenant name's key. On a scratch database:
the upgrade refuses while names clash, saying how many and never which (nothing is changed),
builds the index once they don't, the index refuses a lookalike INSERT, and the downgrade drops
it. The names are synthetic."""

import importlib.util
from pathlib import Path
from types import ModuleType
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config

from intake_api.dbadmin import libpq_dsn
from intake_api.tenants import NAME_KEY_INDEX, NAME_KEY_SQL
from tests.test_migrations import scratch  # noqa: F401

VERSIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"


def _migration() -> ModuleType:
    [path] = VERSIONS.glob("0032_*.py")
    spec = importlib.util.spec_from_file_location("intake_migration_0032", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tenant(conn: psycopg.Connection, name: str) -> None:
    tenant = uuid4()
    conn.execute(
        "INSERT INTO tenants (id, slug, name) VALUES (%s, %s, %s)",
        (tenant, f"m0032-{tenant.hex[:12]}", name),
    )


def _version(conn: psycopg.Connection) -> object:
    return conn.execute("SELECT version_num FROM alembic_version").fetchone()


def _has_index(conn: psycopg.Connection) -> bool:
    row = conn.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{NAME_KEY_INDEX}",))
    found = row.fetchone()
    assert found is not None
    return bool(found[0])


def test_the_migration_spells_the_cli_key_and_index_name() -> None:
    module = _migration()
    assert NAME_KEY_SQL.format("name") == module.KEY
    assert module.INDEX == NAME_KEY_INDEX
    assert module.down_revision == "0031"


def test_clashing_names_stop_the_upgrade_then_the_index_holds_and_drops(
    scratch: tuple[Config, str],  # noqa: F811
) -> None:
    cfg, admin = scratch
    command.upgrade(cfg, "0031")
    with psycopg.connect(libpq_dsn(admin), autocommit=True) as conn:  # a superuser: no RLS
        # Two groups: one of 2 tenants, one of 3 (fullwidth letters and runs of spaces fold).
        for name in (
            "Northwind receipts",
            "NORTHWIND   Receipts",
            "Blue bay",
            "blue  bay ",
            "\uff22\uff4c\uff55\uff45 bay",
            "Harbour office",
        ):
            _tenant(conn, name)

        # Negative: refused, counted, no name in the message, nothing changed.
        with pytest.raises(RuntimeError, match=r"5 tenants in 2 group\(s\)") as refused:
            command.upgrade(cfg, "head")
        message = str(refused.value).lower()
        assert "northwind" not in message and "blue" not in message and "harbour" not in message
        assert "nothing was changed" in message
        assert _version(conn) == ("0031",)
        assert not _has_index(conn)

        # The operator renames all but one of each group; the upgrade then builds the index.
        conn.execute("UPDATE tenants SET name = name || ' 2' WHERE name = 'NORTHWIND   Receipts'")
        conn.execute("UPDATE tenants SET name = 'Blue bay east' WHERE name = 'blue  bay '")
        conn.execute(
            "UPDATE tenants SET name = 'Blue bay west' WHERE name = %s",
            ("\uff22\uff4c\uff55\uff45 bay",),
        )
        command.upgrade(cfg, "head")
        assert _has_index(conn)

        # Negative: an admin INSERT of a lookalike name is refused by the index itself.
        with pytest.raises(psycopg.errors.UniqueViolation) as violation:
            _tenant(conn, "\uff28\uff41\uff52\uff42\uff4f\uff55\uff52  OFFICE")
        assert violation.value.diag.constraint_name == NAME_KEY_INDEX

        command.downgrade(cfg, "0031")
        assert _version(conn) == ("0031",)
        assert not _has_index(conn)
        _tenant(conn, "harbour office")  # with no index, a repeated name goes in again
        with pytest.raises(RuntimeError, match=r"2 tenants in 1 group\(s\)"):
            command.upgrade(cfg, "head")
        assert _version(conn) == ("0031",)
