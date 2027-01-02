"""Follow-up 16: `intake-db setup` creates the `local-dev` tenant only for a loopback database,
unless told otherwise. The setup steps themselves are replaced by recorders here."""

import sys
from collections.abc import Callable
from uuid import UUID, uuid4

import psycopg
import pytest

from intake_api import dbadmin
from intake_api.dbadmin import wants_dev_tenant
from tests.conftest import Db

LOCAL = "postgresql+psycopg://migrator@127.0.0.1:5432/intake"
REMOTE = "postgresql+psycopg://migrator@db.internal.example:5432/intake"


@pytest.mark.parametrize(
    ("url", "choice", "wanted"),
    [
        (LOCAL, "auto", True),
        ("postgresql+psycopg://migrator@localhost/intake", "auto", True),
        ("postgresql+psycopg://migrator@[::1]:5432/intake", "auto", True),
        (REMOTE, "auto", False),
        ("postgresql+psycopg://migrator@10.0.0.5/intake", "auto", False),
        (REMOTE, "yes", True),
        (LOCAL, "no", False),
    ],
)
def test_the_dev_tenant_is_wanted_only_for_a_loopback_database(
    url: str, choice: str, wanted: bool
) -> None:
    assert wants_dev_tenant(url, choice) is wanted


def test_an_unknown_choice_is_refused() -> None:
    with pytest.raises(ValueError, match="dev-tenant"):
        wants_dev_tenant(LOCAL, "maybe")


@pytest.mark.parametrize(
    ("url", "flags", "created"),
    [(LOCAL, [], True), (REMOTE, [], False), (REMOTE, ["--dev-tenant", "yes"], True)],
)
def test_setup_creates_the_dev_tenant_only_when_wanted(
    monkeypatch: pytest.MonkeyPatch, url: str, flags: list[str], created: bool
) -> None:
    made: list[str] = []
    monkeypatch.setenv("INTAKE_MIGRATOR_DATABASE_URL", url)
    monkeypatch.setattr(dbadmin, "bootstrap", lambda *a, **k: None)
    monkeypatch.setattr(dbadmin, "migrate", lambda *a, **k: None)
    monkeypatch.setattr(dbadmin, "local_role_passwords", dict)
    monkeypatch.setattr(dbadmin, "set_role_passwords", lambda *a, **k: [])
    monkeypatch.setattr(dbadmin, "ensure_dev_tenant", made.append)
    monkeypatch.setattr(sys, "argv", ["intake-db", "setup", *flags])
    dbadmin.main()
    assert bool(made) is created


# -- follow-up 720: a tenant holding the dev tenant's slug or name is a clear refusal ----------


def _tenant(admin_sql: psycopg.Connection, tenant_id: UUID) -> tuple[str, str] | None:
    row = admin_sql.execute("SELECT slug, name FROM tenants WHERE id = %s", (tenant_id,)).fetchone()
    return None if row is None else (str(row[0]), str(row[1]))


def test_the_dev_tenant_is_created_once_and_then_left(
    db: Db, admin_sql: psycopg.Connection
) -> None:
    """The real insert, for a stand-in of the dev tenant (its own id, slug and name, so the
    test database's local-dev is left alone): created, then a second run is a no-op."""
    tenant_id = uuid4()
    slug, name = f"dev-{tenant_id.hex[:12]}", f"Dev stand-in {tenant_id.hex[:12]}"
    for _ in range(2):
        dbadmin.ensure_dev_tenant(db.url("migrator"), tenant_id=tenant_id, slug=slug, name=name)
        assert _tenant(admin_sql, tenant_id) == (slug, name)


@pytest.mark.parametrize("held", ["slug", "name"])
def test_a_tenant_holding_the_dev_tenant_s_slug_or_name_is_a_clear_refusal(
    db: Db, admin_sql: psycopg.Connection, new_tenant: Callable[[], UUID], held: str
) -> None:
    """Negative: another tenant (written by something other than `intake-tenants`) holds the
    slug, or the name under migration 0032's key (case and spacing folded). Before, this was a
    raw UniqueViolation out of `intake-db setup`; now `DevTenantClash` names what is held and
    nothing is written."""
    other = new_tenant()
    other_slug, other_name = _tenant(admin_sql, other) or ("", "")
    tenant_id = uuid4()
    slug = other_slug if held == "slug" else f"dev-{tenant_id.hex[:12]}"
    name = f"  {other_name.upper()} " if held == "name" else f"Dev stand-in {tenant_id.hex[:12]}"
    with pytest.raises(dbadmin.DevTenantClash, match=f"holds its {held} "):
        dbadmin.ensure_dev_tenant(db.url("migrator"), tenant_id=tenant_id, slug=slug, name=name)
    assert _tenant(admin_sql, tenant_id) is None


def test_setup_exits_with_the_clash_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """`intake-db setup` prints the refusal and exits non-zero, without a traceback."""
    monkeypatch.setenv("INTAKE_MIGRATOR_DATABASE_URL", LOCAL)
    monkeypatch.setattr(dbadmin, "bootstrap", lambda *a, **k: None)
    monkeypatch.setattr(dbadmin, "migrate", lambda *a, **k: None)
    monkeypatch.setattr(dbadmin, "local_role_passwords", dict)
    monkeypatch.setattr(dbadmin, "set_role_passwords", lambda *a, **k: [])

    def clash(url: str) -> None:
        raise dbadmin.DevTenantClash("the local-dev tenant can't be created: held")

    monkeypatch.setattr(dbadmin, "ensure_dev_tenant", clash)
    monkeypatch.setattr(sys, "argv", ["intake-db", "setup"])
    with pytest.raises(SystemExit) as exited:
        dbadmin.main()
    assert exited.value.code == "the local-dev tenant can't be created: held"
