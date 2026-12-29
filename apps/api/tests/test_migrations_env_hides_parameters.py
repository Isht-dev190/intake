"""Follow-up 136: the Alembic environment's engine hides bound values, as `db.create_engine`
does, so a failing migration statement's error never ends with them.

The real `migrations/env.py` runs, pointed at one throwaway revision (in `tmp_path`, through
`version_locations`) whose statement fails with a bound value, on a scratch database.
"""

import traceback
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql
from pydantic import SecretStr
from sqlalchemy.exc import DBAPIError

from intake_api.dbadmin import ALEMBIC_INI, AdminSettings, bootstrap, libpq_dsn, with_database
from intake_api.devsetup import database_password
from intake_api.settings import with_password
from tests.conftest import TEST_DATABASE, Db

SCRATCH = f"{TEST_DATABASE}_envpy"
MARKER = "BOUND-VALUE-MARKER-0136"

FAILING_REVISION = '''"""A statement that fails with a bound value."""

from alembic import op
from sqlalchemy import text

revision = "t0136"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.get_bind().execute(
        text("SELECT CAST(:v AS text) FROM no_such_table_for_0136"), {"v": "@MARKER@"}
    )


def downgrade() -> None:
    pass
'''.replace("@MARKER@", MARKER)


@pytest.fixture
def scratch_config(db: Db, tmp_path: Path) -> Iterator[Config]:
    """The repo's Alembic config, as `migrator` on an empty scratch database, with only the
    failing revision to run."""
    admin_url = AdminSettings().admin_database_url
    bootstrap(admin_url, SCRATCH, recreate=True)
    versions = tmp_path / "versions"
    versions.mkdir()
    (versions / "t0136_fails.py").write_text(FAILING_REVISION, encoding="utf-8", newline="\n")
    migrator = with_database(admin_url, user="migrator", database=SCRATCH)
    password = database_password("migrator")
    if password:
        migrator = with_password(migrator, SecretStr(password))
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("sqlalchemy.url", migrator.replace("%", "%%"))
    cfg.set_main_option("path_separator", "os")
    cfg.set_main_option("version_locations", str(versions))
    try:
        yield cfg
    finally:
        with psycopg.connect(libpq_dsn(admin_url), autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(SCRATCH))
            )


def test_a_failing_migration_statement_carries_no_bound_values(scratch_config: Config) -> None:
    with pytest.raises(DBAPIError) as caught:
        command.upgrade(scratch_config, "t0136")
    assert "no_such_table_for_0136" in str(caught.value)  # the statement is still named
    assert MARKER not in str(caught.value)
    printed = "".join(traceback.format_exception(caught.value))
    assert MARKER not in printed


def test_the_marker_would_show_without_hide_parameters() -> None:
    """The negative control: SQLAlchemy's default does put the bound values in the message, so
    the test above checks the setting, not a message that never had them."""
    error = DBAPIError("SELECT CAST(:v AS text)", {"v": MARKER}, Exception("boom"))
    assert MARKER in str(error)
    hidden = DBAPIError(
        "SELECT CAST(:v AS text)", {"v": MARKER}, Exception("boom"), hide_parameters=True
    )
    assert MARKER not in str(hidden)
