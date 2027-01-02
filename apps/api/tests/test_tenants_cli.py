"""`intake-tenants` (follow-up 570), against real Postgres as `migrator`: a tenant made without
hand-written SQL, its id printed; the fixed tenants, bad or reserved names and slugs, and names
or slugs already used are refused with nothing written; a new tenant takes an API key and
uploads through the API like any other."""

import logging
import sys
from collections.abc import Callable
from uuid import UUID, uuid4

import psycopg
import pytest

from intake_api import logs, tenants
from intake_api.apikeys import create_key
from intake_api.dbadmin import libpq_dsn
from intake_api.tenancy import LOCAL_DEV_TENANT_ID, PUBLIC_SAMPLES_TENANT_ID
from intake_api.tenants import (
    TenantRefusedError,
    checked_name,
    create_tenant,
    list_tenants,
    main,
    name_key,
    slug_for,
)
from tests.conftest import ClientFor, Db, SecretUrl, api_settings

REMOTE = ("192.168.1.20", 40000)


@pytest.fixture
def migrator(db: Db) -> str:
    return SecretUrl(libpq_dsn(db.url("migrator")))


def _unique(label: str) -> str:
    return f"{label} {uuid4().hex[:10]}"


def _count(admin_sql: psycopg.Connection) -> int:
    row = admin_sql.execute("SELECT count(*) FROM tenants").fetchone()
    assert row is not None
    return int(row[0])


def test_create_makes_a_tenant_with_a_database_id(
    admin_sql: psycopg.Connection, migrator: str
) -> None:
    name = _unique("Showcase CORD")
    info = create_tenant(migrator, name)
    assert info.slug == slug_for(name)
    assert info.slug.startswith("showcase-cord-")
    assert info.id not in (PUBLIC_SAMPLES_TENANT_ID, LOCAL_DEV_TENANT_ID)
    row = admin_sql.execute("SELECT slug, name FROM tenants WHERE id = %s", (info.id,)).fetchone()
    assert row == (info.slug, name)
    assert info.id in {t.id for t in list_tenants(migrator)}


def test_an_explicit_slug_is_used(migrator: str) -> None:
    slug = f"demo-{uuid4().hex[:8]}"
    assert create_tenant(migrator, _unique("Demo"), slug).slug == slug


@pytest.mark.parametrize("slug", ["public-samples", "local-dev"])
def test_the_fixed_tenants_slugs_are_refused(
    admin_sql: psycopg.Connection, migrator: str, slug: str
) -> None:
    before = _count(admin_sql)
    with pytest.raises(TenantRefusedError, match="fixed tenant"):
        create_tenant(migrator, _unique("x"), slug)
    # A name that makes a fixed slug is refused the same way.
    with pytest.raises(TenantRefusedError, match="fixed tenant"):
        create_tenant(migrator, slug.replace("-", " ").title())
    assert _count(admin_sql) == before


def test_a_used_slug_or_name_is_refused(admin_sql: psycopg.Connection, migrator: str) -> None:
    first = create_tenant(migrator, _unique("Taken"))
    before = _count(admin_sql)
    with pytest.raises(TenantRefusedError, match="slug"):
        create_tenant(migrator, _unique("Other"), first.slug)
    # The same name in another case, with another slug: still refused (the header shows names).
    with pytest.raises(TenantRefusedError, match="name exists"):
        create_tenant(migrator, first.name.upper(), f"other-{uuid4().hex[:8]}")
    # The seeded test tenants count as well.
    with pytest.raises(TenantRefusedError, match="slug"):
        create_tenant(migrator, "Tenant A")
    assert _count(admin_sql) == before


def test_names_are_compared_after_nfkc_and_casefold(
    admin_sql: psycopg.Connection, migrator: str
) -> None:
    """Wave 16 review: fullwidth or compatibility forms of a used name, and a name that reads as
    a fixed tenant's, are refused whatever the slug; nothing is written."""
    tag = uuid4().hex[:8]
    first = create_tenant(migrator, f"CORD demo {tag}")
    before = _count(admin_sql)
    fullwidth = "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in first.name)
    assert fullwidth != first.name and name_key(fullwidth) == name_key(first.name)
    for lookalike in (fullwidth, first.name.casefold(), f"  cord   DEMO {tag} "):
        with pytest.raises(TenantRefusedError, match="name exists"):
            create_tenant(migrator, lookalike, f"other-{uuid4().hex[:8]}")
    for fixed_like in (
        "Public samples",
        "PUBLIC-SAMPLES",
        "\uff2c\uff4f\uff43\uff41\uff4c \uff44\uff45\uff56",
        "local_dev",
    ):
        with pytest.raises(TenantRefusedError, match="fixed tenant"):
            create_tenant(migrator, fixed_like, f"other-{uuid4().hex[:8]}")
    assert _count(admin_sql) == before
    # Negative: a different name still passes.
    assert create_tenant(migrator, f"CORD demo two {tag}").name == f"CORD demo two {tag}"


@pytest.mark.parametrize(
    ("name", "slug", "message"),
    [
        ("", None, "needs a name"),
        ("   ", None, "needs a name"),
        ("x" * 101, None, "at most 100"),
        ("ok\nname", None, "control or format"),
        ("evil\u202egnp.exe", None, "control or format"),  # a bidi override
        ("!!", None, "pass --slug"),
        ("Fine", "Not_A_Slug", "a slug is"),
        ("Fine", "-starts-with-hyphen", "a slug is"),
        ("Fine", "a", "a slug is"),
    ],
)
def test_bad_names_and_slugs_are_refused_before_any_write(
    admin_sql: psycopg.Connection, migrator: str, name: str, slug: str | None, message: str
) -> None:
    before = _count(admin_sql)
    with pytest.raises(TenantRefusedError, match=message):
        create_tenant(migrator, name, slug)
    assert _count(admin_sql) == before


def test_slugs_are_made_from_names() -> None:
    assert slug_for("  Café Receipts (CORD v2)  ") == "cafe-receipts-cord-v2"
    assert len(slug_for("a" * 100)) == 63
    assert checked_name("  Demo  ") == "Demo"


def test_the_api_roles_cannot_create_tenants(db: Db) -> None:
    for role in ("api", "importer", "maintenance"):
        with (
            psycopg.connect(libpq_dsn(db.url(role))) as conn,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            conn.execute("INSERT INTO tenants (slug, name) VALUES (%s, 'x')", (f"r-{role}",))


async def test_a_new_tenant_takes_a_key_and_an_upload(client_for: ClientFor, migrator: str) -> None:
    info = create_tenant(migrator, _unique("Upload target"))
    key, _ = create_key(migrator, info.id)
    files = {"file": ("r.png", b"\x89PNG\r\n\x1a\n" + uuid4().bytes, "image/png")}
    async with client_for(api_settings(dev_tenant_id=None), client=REMOTE) as client:
        headers = {"authorization": f"Bearer {key}"}
        who = await client.get("/whoami", headers=headers)
        assert who.status_code == 200
        assert who.json()["tenant_id"] == str(info.id)
        assert who.json()["tenant_name"] == info.name
        response = await client.post("/documents", files=files, headers=headers)
        assert response.status_code == 201, response.text


def test_cli_creates_and_lists(
    db: Db, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INTAKE_MIGRATOR_DATABASE_URL", db.url("migrator"))
    name = _unique("Cli tenant")
    assert main(["create", "--name", name]) == 0
    out = capsys.readouterr()
    tenant_id = UUID(out.out.strip())  # the id alone on stdout, for a script
    assert name in out.err

    assert main(["list"]) == 0
    listing = capsys.readouterr().out
    assert str(tenant_id) in listing
    assert f"{PUBLIC_SAMPLES_TENANT_ID}  public-samples" in listing
    assert "(fixed)" in listing

    assert main(["create", "--name", name]) == 1  # the name is used
    assert main(["create", "--name", "x", "--slug", "public-samples"]) == 1
    assert main(["create", "--name", "bad\x07bell"]) == 1
    err = capsys.readouterr()
    assert err.out == ""
    assert "intake-tenants:" in err.err


def test_cli_list_shows_a_stored_control_character_safely(
    db: Db,
    admin_sql: psycopg.Connection,
    new_tenant: Callable[[], UUID],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = new_tenant()
    admin_sql.execute("UPDATE tenants SET name = %s WHERE id = %s", ("a\x1b[2Jb", tenant))
    monkeypatch.setenv("INTAKE_MIGRATOR_DATABASE_URL", db.url("migrator"))
    assert main(["list"]) == 0
    listing = capsys.readouterr().out
    assert "\x1b" not in listing
    assert "a?[2Jb" in listing


def test_cli_configures_logging_before_any_work(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, str]] = []

    class _Configured(Exception):
        pass

    def configure(level: int = logging.INFO, fmt: logs.LogFormat = "json") -> None:
        calls.append((level, fmt))
        raise _Configured

    monkeypatch.setattr(logs, "configure", configure)
    with pytest.raises(_Configured):
        tenants.main(["list"])
    assert calls == [(logging.WARNING, "text")]
    calls.clear()
    monkeypatch.setattr(sys, "argv", ["intake-tenants"])
    with pytest.raises(SystemExit):
        tenants.main(["create"])  # --name missing: argparse exits first
    assert calls == []
