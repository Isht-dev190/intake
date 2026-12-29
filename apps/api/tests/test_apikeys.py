"""API keys (5.4, ADR 0019), against real Postgres: tenant from the key, lookup under RLS, one
401 for every bad key, no fallback to the dev tenant, and keys never logged."""

import hashlib
import logging
from collections.abc import Callable
from uuid import UUID, uuid4

import psycopg
import pytest
from starlette.requests import Request

from intake_api.apikeys import (
    KEY_PREFIX,
    create_key,
    generate_key,
    key_hash,
    list_keys,
    main,
    parse_key,
    revoke_key,
    tcp_peer_is_loopback,
)
from intake_api.dbadmin import libpq_dsn
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID
from tests.conftest import TENANT_A, ClientFor, Db, SecretUrl, api_settings

# Clients that can only authenticate with a key: no dev tenant, and not a loopback address.
REMOTE = ("192.168.1.20", 40000)


@pytest.fixture
def migrator(db: Db) -> str:
    return SecretUrl(libpq_dsn(db.url("migrator")))  # its repr hides the password


def _document(admin_sql: psycopg.Connection, tenant_id: UUID) -> str:
    row = admin_sql.execute(
        "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes, sha256,"
        " object_key) VALUES (%s, 'upload', 'k.pdf', 'application/pdf', 1, %s, %s) RETURNING id",
        (tenant_id, "0" * 64, f"{tenant_id}/{'0' * 64}"),
    ).fetchone()
    assert row is not None
    return str(row[0])


def _bearer(key: str) -> dict[str, str]:
    return {"authorization": f"Bearer {key}"}


def test_key_format_round_trips_and_rejects_other_spellings() -> None:
    tenant = uuid4()
    key = generate_key(tenant)
    assert key.startswith(KEY_PREFIX)
    parsed = parse_key(key)
    assert parsed is not None
    assert parsed.tenant_id == tenant
    assert parsed.prefix == key.rsplit("_", 1)[1][:8]
    assert generate_key(tenant) != key
    assert parse_key(key.upper()) is None
    assert parse_key(key + "a") is None
    assert parse_key(key.replace("intk_", "ik_")) is None
    # The tenant's 26 base32 characters carry 2 spare bits; only the canonical form is accepted.
    tenant_part = key.split("_")[1]
    alphabet = "abcdefghijklmnopqrstuvwxyz234567"
    spare_bit_set = alphabet[alphabet.index(tenant_part[-1]) ^ 1]
    other = tenant_part[:-1] + spare_bit_set
    assert parse_key(key.replace(tenant_part, other)) is None


async def test_a_key_reaches_only_its_tenants_documents(
    client_for: ClientFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    migrator: str,
) -> None:
    mine, theirs = new_tenant(), new_tenant()
    my_doc, their_doc = _document(admin_sql, mine), _document(admin_sql, theirs)
    key, _ = create_key(migrator, mine, "test")
    async with client_for(api_settings(dev_tenant_id=None), client=REMOTE) as client:
        listed = await client.get("/documents", headers=_bearer(key))
        assert listed.status_code == 200, listed.text
        assert [d["id"] for d in listed.json()["items"]] == [my_doc]
        assert (await client.get(f"/documents/{my_doc}", headers=_bearer(key))).status_code == 200
        # Another tenant's document doesn't exist for this key, on every router.
        for path in (f"/documents/{their_doc}", f"/documents/{their_doc}/result"):
            assert (await client.get(path, headers=_bearer(key))).status_code == 404, path


async def test_every_bad_key_gets_the_same_401(
    client_for: ClientFor, new_tenant: Callable[[], UUID], migrator: str
) -> None:
    tenant = new_tenant()
    key, _ = create_key(migrator, tenant)
    revoked, revoked_info = create_key(migrator, tenant)
    assert revoke_key(migrator, tenant, revoked_info.prefix)
    head, _, secret = key.rpartition("_")
    wrong_secret = f"{head}_{secret[:8]}{'a' * 44}"  # same tenant and prefix, wrong rest
    bad = {
        "malformed": "Bearer intk_abc",
        "empty bearer": "Bearer ",
        "not bearer": f"Basic {key}",
        "empty header": "",
        "wrong secret": f"Bearer {wrong_secret}",
        "unknown prefix": f"Bearer {generate_key(tenant)}",
        "unknown tenant": f"Bearer {generate_key(uuid4())}",
        "public samples": f"Bearer {generate_key(PUBLIC_SAMPLES_TENANT_ID)}",
        "revoked": f"Bearer {revoked}",
    }
    async with client_for(api_settings(dev_tenant_id=None), client=REMOTE) as client:
        assert (await client.get("/documents", headers=_bearer(key))).status_code == 200
        answers = {}
        for case, header in bad.items():
            response = await client.get("/documents", headers={"authorization": header})
            answers[case] = (
                response.status_code,
                response.text,
                response.headers.get("www-authenticate"),
            )
    assert set(answers.values()) == {(401, '{"detail":"invalid API key"}', "Bearer")}, answers


async def test_a_bad_key_never_falls_back_to_the_dev_tenant(
    client_for: ClientFor, new_tenant: Callable[[], UUID]
) -> None:
    # Dev tenant on, loopback client: a request with no key is served, one with a bad key isn't.
    async with client_for(api_settings()) as client:
        assert (await client.get("/documents")).status_code == 200
        for header in (f"Bearer {generate_key(TENANT_A)}", "Bearer nonsense", "Token x"):
            response = await client.get("/documents", headers={"authorization": header})
            assert response.status_code == 401, header
            files = {"file": ("r.png", b"\x89PNG\r\n\x1a\n" + uuid4().bytes, "image/png")}
            upload = await client.post("/documents", files=files, headers={"authorization": header})
            assert upload.status_code == 401, header


async def test_dev_tenant_needs_the_setting_and_a_loopback_client(
    client_for: ClientFor, new_tenant: Callable[[], UUID], migrator: str
) -> None:
    tenant = new_tenant()
    key, _ = create_key(migrator, tenant)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        assert (await client.get("/documents")).status_code == 200
    async with client_for(api_settings(dev_tenant_id=None)) as client:
        off = await client.get("/documents")
        assert off.status_code == 401
        assert off.json() == {"detail": "authentication required"}
        # A key still works with the dev tenant off.
        assert (await client.get("/documents", headers=_bearer(key))).status_code == 200
    async with client_for(api_settings(dev_tenant_id=tenant), client=REMOTE) as remote:
        assert (await remote.get("/documents")).status_code == 401
        assert (await remote.get("/documents", headers=_bearer(key))).status_code == 200


@pytest.mark.parametrize(
    "peer",
    [
        pytest.param("192.168.1.20", id="lan"),
        pytest.param("100.64.0.7", id="tailnet"),
        pytest.param("10.0.0.5", id="private"),
        pytest.param("::ffff:192.168.1.20", id="mapped-lan"),
        pytest.param("0.0.0.0", id="unspecified"),  # noqa: S104 - a peer address, not a bind
        pytest.param("::", id="unspecified-v6"),
        pytest.param("localhost", id="a-name-not-an-address"),
        pytest.param("testclient", id="no-address"),
    ],
)
async def test_the_dev_tenant_refuses_any_peer_but_a_loopback_address(
    client_for: ClientFor, new_tenant: Callable[[], UUID], peer: str
) -> None:
    """Negative (follow-up 131): the TCP peer decides, with no forwarding header in play, and
    it must be a loopback IP address; the Host and Origin a LAN peer can forge don't help."""
    local = {"host": "127.0.0.1:8000", "origin": "http://localhost:3000"}
    async with client_for(api_settings(dev_tenant_id=new_tenant()), client=(peer, 40000)) as c:
        refused = await c.get("/documents", headers=local)
    assert refused.status_code == 401
    assert refused.json() == {"detail": "authentication required"}


@pytest.mark.parametrize("peer", ["127.0.0.1", "127.0.0.2", "::1"])
async def test_a_loopback_peer_gets_the_dev_tenant(
    client_for: ClientFor, new_tenant: Callable[[], UUID], peer: str
) -> None:
    async with client_for(api_settings(dev_tenant_id=new_tenant()), client=(peer, 40000)) as c:
        assert (await c.get("/documents")).status_code == 200


def test_a_request_without_a_peer_address_is_not_loopback() -> None:
    """Negative: a Unix-socket request has no client at all."""
    scope = {"type": "http", "method": "GET", "path": "/", "headers": [], "client": None}
    assert tcp_peer_is_loopback(Request(scope)) is False
    assert tcp_peer_is_loopback(Request({**scope, "client": ("127.0.0.1", 1)})) is True


async def test_the_stored_hash_is_not_the_key(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, migrator: str
) -> None:
    tenant = new_tenant()
    key, info = create_key(migrator, tenant, "ci")
    secret = key.rsplit("_", 1)[1]
    row = admin_sql.execute(
        "SELECT prefix, key_hash, scopes, name, row_to_json(k)::text FROM api_keys k WHERE id = %s",
        (info.id,),
    ).fetchone()
    assert row is not None
    prefix, stored, scopes, name, whole_row = row
    assert prefix == secret[:8] == info.prefix
    assert bytes(stored) == key_hash(key) == hashlib.sha256(key.encode()).digest()
    assert (scopes, name) == (["documents"], "ci")
    assert secret not in whole_row
    assert secret[8:20] not in whole_row


async def test_last_used_is_recorded(
    client_for: ClientFor, new_tenant: Callable[[], UUID], migrator: str
) -> None:
    tenant = new_tenant()
    key, info = create_key(migrator, tenant)
    assert info.last_used_at is None
    async with client_for(api_settings(dev_tenant_id=None), client=REMOTE) as client:
        assert (await client.get("/documents", headers=_bearer(key))).status_code == 200
    (used,) = list_keys(migrator, tenant)
    assert used.last_used_at is not None
    assert used.last_used_at >= used.created_at


async def test_a_revoked_key_is_refused(
    client_for: ClientFor, new_tenant: Callable[[], UUID], migrator: str
) -> None:
    tenant = new_tenant()
    key, info = create_key(migrator, tenant)
    async with client_for(api_settings(dev_tenant_id=None), client=REMOTE) as client:
        assert (await client.get("/documents", headers=_bearer(key))).status_code == 200
        assert revoke_key(migrator, tenant, info.prefix)
        assert not revoke_key(migrator, tenant, info.prefix)  # already revoked
        assert (await client.get("/documents", headers=_bearer(key))).status_code == 401
    (listed,) = list_keys(migrator, tenant)
    assert listed.revoked_at is not None


async def test_keys_never_reach_the_logs(
    client_for: ClientFor,
    new_tenant: Callable[[], UUID],
    migrator: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    tenant = new_tenant()
    key, info = create_key(migrator, tenant)
    secret = key.rsplit("_", 1)[1]
    head = key.rsplit("_", 1)[0]
    wrong = f"{head}_{secret[:8]}{'a' * 44}"
    async with client_for(api_settings(dev_tenant_id=None), client=REMOTE) as client:
        for k in (key, wrong, key + "x"):
            await client.get("/documents", headers=_bearer(k))
        revoke_key(migrator, tenant, info.prefix)
        await client.get("/documents", headers=_bearer(key))
    assert any("api key refused" in r.getMessage() for r in caplog.records)
    logged = caplog.text + "".join(str(r.args) for r in caplog.records)
    assert secret[8:] not in logged
    assert info.prefix not in logged


def test_api_cannot_create_or_revoke_keys(
    db: Db, new_tenant: Callable[[], UUID], migrator: str
) -> None:
    tenant = new_tenant()
    create_key(migrator, tenant)
    with psycopg.connect(libpq_dsn(db.url("api"))) as conn:
        conn.execute("SELECT set_config('app.tenant_id', %s, false)", (str(tenant),))
        assert conn.execute("SELECT count(*) FROM api_keys").fetchone() == (1,)
        conn.commit()
        for statement in (
            "INSERT INTO api_keys (tenant_id, prefix, key_hash, scopes)"
            " VALUES (%s, 'aaaaaaaa', sha256('x'), ARRAY['documents'])",
            "UPDATE api_keys SET revoked_at = NULL WHERE tenant_id = %s",
            "UPDATE api_keys SET scopes = ARRAY['documents'] WHERE tenant_id = %s",
            "DELETE FROM api_keys WHERE tenant_id = %s",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement, (tenant,))
            conn.rollback()
            conn.execute("SELECT set_config('app.tenant_id', %s, false)", (str(tenant),))
    # Under another tenant the key doesn't exist at all.
    with psycopg.connect(libpq_dsn(db.url("api"))) as conn, conn.transaction():
        conn.execute("SELECT set_config('app.tenant_id', %s, true)", (str(new_tenant()),))
        assert conn.execute("SELECT count(*) FROM api_keys").fetchone() == (0,)


def test_no_key_for_public_samples(admin_sql: psycopg.Connection, migrator: str) -> None:
    with pytest.raises(ValueError, match="public-samples"):
        create_key(migrator, PUBLIC_SAMPLES_TENANT_ID)
    # The database refuses it too, even for a superuser.
    with pytest.raises(psycopg.errors.CheckViolation):
        admin_sql.execute(
            "INSERT INTO api_keys (tenant_id, prefix, key_hash, scopes)"
            " VALUES (%s, 'aaaaaaaa', sha256('x'), ARRAY['documents'])",
            (PUBLIC_SAMPLES_TENANT_ID,),
        )


def test_cli_creates_lists_and_revokes(
    db: Db,
    new_tenant: Callable[[], UUID],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("INTAKE_MIGRATOR_DATABASE_URL", db.url("migrator"))
    tenant = new_tenant()
    assert main(["create", "--tenant", str(tenant), "--name", "cli"]) == 0
    out = capsys.readouterr()
    key = out.out.strip()
    parsed = parse_key(key)
    assert parsed is not None
    assert parsed.tenant_id == tenant
    assert key not in out.err  # shown once, on stdout only

    assert main(["list", "--tenant", str(tenant)]) == 0
    listing = capsys.readouterr().out
    assert parsed.prefix in listing
    assert "active" in listing
    assert key.rsplit("_", 1)[1][8:] not in listing

    assert main(["revoke", "--tenant", str(tenant), parsed.prefix]) == 0
    assert main(["revoke", "--tenant", str(tenant), parsed.prefix]) == 1
    assert main(["create", "--tenant", str(uuid4())]) == 1  # no such tenant
    assert main(["create", "--tenant", str(PUBLIC_SAMPLES_TENANT_ID)]) == 1
    capsys.readouterr()


async def test_upload_with_a_key_lands_in_the_keys_tenant(
    client_for: ClientFor, new_tenant: Callable[[], UUID], migrator: str
) -> None:
    tenant = new_tenant()
    key, _ = create_key(migrator, tenant)
    files = {"file": ("r.png", b"\x89PNG\r\n\x1a\n" + uuid4().bytes, "image/png")}
    async with client_for(api_settings(dev_tenant_id=None), client=REMOTE) as client:
        response = await client.post("/documents", files=files, headers=_bearer(key))
        assert response.status_code == 201, response.text
        doc = response.json()["id"]
    async with client_for(api_settings(dev_tenant_id=tenant)) as dev:
        assert (await dev.get(f"/documents/{doc}")).status_code == 200
