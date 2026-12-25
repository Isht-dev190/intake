"""Follow-up 16: `intake-db setup` creates the `local-dev` tenant only for a loopback database,
unless told otherwise. The setup steps themselves are replaced by recorders here."""

import sys

import pytest

from intake_api import dbadmin
from intake_api.dbadmin import wants_dev_tenant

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
