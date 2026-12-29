"""Follow-up 570: `intake-tenants` also compares a name in the database by `NAME_KEY_SQL` (NFKC,
whitespace collapsed, Postgres `lower()`), the key of migration 0032's unique index on tenant
names, so a name that index would refuse is refused by the CLI first, writing nothing; a writer
that skips the CLI is refused by the index, and the CLI reports a violation of it as a used
name. Against real Postgres as `migrator`. The names are synthetic."""

import inspect
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from intake_api import dbadmin, tenants
from intake_api.dbadmin import libpq_dsn
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID
from intake_api.tenants import (
    FIXED_NAMES,
    NAME_KEY_INDEX,
    NAME_KEY_SQL,
    TenantRefusedError,
    create_tenant,
    main,
    name_key,
)
from tests.conftest import Db, SecretUrl

API = Path(__file__).resolve().parents[1]


@pytest.fixture
def migrator(db: Db) -> str:
    return SecretUrl(libpq_dsn(db.url("migrator")))


def _tag() -> str:
    return uuid4().hex[:10]


def _count(admin_sql: psycopg.Connection) -> int:
    row = admin_sql.execute("SELECT count(*) FROM tenants").fetchone()
    assert row is not None
    return int(row[0])


def _sql_key(admin_sql: psycopg.Connection, name: str) -> str:
    row = admin_sql.execute(f"SELECT {NAME_KEY_SQL.format('%s')}", (name,)).fetchone()
    assert row is not None
    return str(row[0])


def _skip_unless_lower_folds_dotted_i(admin_sql: psycopg.Connection) -> None:
    """The key's `lower()` folds under the database's collation: with C (or POSIX) it folds ASCII
    only, so U+0130 stays itself and the two tests below don't apply (review of wave 18, 570)."""
    row = admin_sql.execute("SELECT lower('\u0130') = 'i'").fetchone()
    assert row is not None
    if not row[0]:
        pytest.skip("this database's lower() does not fold U+0130 to 'i' (its collation)")


@pytest.mark.parametrize(
    "name",
    [
        "CORD demo",
        "\uff23\uff2f\uff32\uff24 demo",  # fullwidth letters
        "CORD\u3000demo",  # an ideographic space
        "  cord \u00a0  DEMO ",  # no-break and repeated spaces
        "\ufb01nance team",  # the "fi" ligature
        "Caf\u00e9 receipts",
    ],
)
def test_the_sql_key_reads_names_as_name_key_does(admin_sql: psycopg.Connection, name: str) -> None:
    assert _sql_key(admin_sql, name) == name_key(name)


def test_the_cli_query_compares_by_the_key() -> None:
    head, condition = tenants._SAME_NAME.split(" WHERE ", 1)
    assert head == "SELECT slug FROM tenants"
    assert condition == NAME_KEY_SQL.format("name") + " = " + NAME_KEY_SQL.format("%s") + " LIMIT 1"


def test_the_sql_key_folds_a_letter_casefold_keeps_apart(admin_sql: psycopg.Connection) -> None:
    # Python's casefold gives "i" plus a combining dot for U+0130; the database's lower() "i".
    _skip_unless_lower_folds_dotted_i(admin_sql)
    assert name_key("\u0130stanbul") != name_key("istanbul")
    assert _sql_key(admin_sql, "\u0130stanbul") == _sql_key(admin_sql, "istanbul") == "istanbul"


def test_a_name_the_index_key_matches_is_refused_and_nothing_written(
    admin_sql: psycopg.Connection, migrator: str
) -> None:
    _skip_unless_lower_folds_dotted_i(admin_sql)
    tag = _tag()
    create_tenant(migrator, f"istanbul receipts {tag}")
    before = _count(admin_sql)
    # Negative: only the database's key catches this one (`name_key` keeps them apart).
    with pytest.raises(TenantRefusedError, match="name exists"):
        create_tenant(migrator, f"\u0130STANBUL Receipts {tag}", f"other-{tag}")
    assert _count(admin_sql) == before


@pytest.mark.parametrize(
    "lookalike",
    [
        "\uff23\uff2f\uff32\uff24 demo {tag}",  # fullwidth
        "cord\u00a0\u00a0demo {tag}",  # no-break spaces
        "CORD\u3000DEMO {tag}",  # ideographic space, upper case
    ],
)
def test_lookalike_names_are_refused(
    admin_sql: psycopg.Connection, migrator: str, lookalike: str
) -> None:
    tag = _tag()
    create_tenant(migrator, f"CORD demo {tag}")
    before = _count(admin_sql)
    with pytest.raises(TenantRefusedError, match="name exists"):
        create_tenant(migrator, lookalike.format(tag=tag), f"look-{tag}")
    assert _count(admin_sql) == before


def test_the_index_refuses_a_lookalike_insert(admin_sql: psycopg.Connection, migrator: str) -> None:
    """Negative (migration 0032): a writer that skips the CLI, here the admin, is refused by the
    unique index on the key; nothing is written."""
    tag = _tag()
    create_tenant(migrator, f"Index demo {tag}")
    before = _count(admin_sql)
    with pytest.raises(psycopg.errors.UniqueViolation) as violation:
        admin_sql.execute(
            "INSERT INTO tenants (slug, name) VALUES (%s, %s)",
            (f"idx-{tag}", f"\uff29\uff4e\uff44\uff45\uff58  DEMO {tag}"),
        )
    assert violation.value.diag.constraint_name == NAME_KEY_INDEX
    assert _count(admin_sql) == before


def test_the_cli_reports_an_index_violation_as_a_used_name(
    db: Db,
    admin_sql: psycopg.Connection,
    migrator: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With both of the CLI's own checks blinded, only the index catches a used name: the CLI
    says so (not "slug") and exits 1, writing nothing."""
    tag = _tag()
    first = create_tenant(migrator, f"Backstop demo {tag}")
    before = _count(admin_sql)
    monkeypatch.setattr(tenants, "name_key", lambda name: uuid4().hex)
    monkeypatch.setattr(tenants, "_SAME_NAME", "SELECT 1 WHERE %s::text IS NULL")
    monkeypatch.setenv("INTAKE_MIGRATOR_DATABASE_URL", db.url("migrator"))
    assert main(["create", "--name", first.name.upper(), "--slug", f"backstop-{tag}"]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert "intake-tenants: a tenant with that name exists" in out.err
    assert _count(admin_sql) == before


def test_the_fixed_names_are_the_ones_the_fixed_tenants_get(admin_sql: psycopg.Connection) -> None:
    row = admin_sql.execute(
        "SELECT name FROM tenants WHERE id = %s", (PUBLIC_SAMPLES_TENANT_ID,)
    ).fetchone()
    assert row is not None and row[0] in FIXED_NAMES
    # The local-dev name is only in the code that inserts it (it may not exist in this database).
    migration = next((API / "migrations" / "versions").glob("0001_*.py"))
    assert f"'{FIXED_NAMES[0]}'" in migration.read_text(encoding="utf-8")
    dev_tenant = inspect.signature(dbadmin.ensure_dev_tenant).parameters
    assert dev_tenant["name"].default == FIXED_NAMES[1]


@pytest.mark.parametrize(
    "name", ["Local development", "\uff2c\uff4f\uff43\uff41\uff4c  DEVELOPMENT"]
)
def test_a_fixed_tenants_name_is_refused_even_before_its_row_exists(
    admin_sql: psycopg.Connection, migrator: str, name: str
) -> None:
    """Negative: `intake-db setup` inserts local-dev later; a tenant holding its name would make
    that insert fail on the name index. Refused whether or not local-dev exists yet."""
    before = _count(admin_sql)
    with pytest.raises(TenantRefusedError, match="fixed tenant"):
        create_tenant(migrator, name, f"fixed-{_tag()}")
    assert _count(admin_sql) == before


def test_a_name_nfkc_keeps_apart_is_still_a_new_name(migrator: str) -> None:
    # A Cyrillic "o" for a Latin one: NFKC and lower() keep them apart (documented, 570).
    tag = _tag()
    create_tenant(migrator, f"CORD demo {tag}")
    assert create_tenant(migrator, f"C\u043eRD demo {tag}", f"cyr-{tag}").name.startswith("C")
