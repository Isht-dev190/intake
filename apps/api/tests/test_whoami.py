"""`GET /whoami` for a header (U9 groundwork), against real Postgres: a session names its tenant,
its actor (`user:<id>`, as the review queue attributes it) and the account's email as the display
name; an API key names its tenant and `key:<prefix>` and no person; the loopback dev tenant keeps
its `tenant_id` (follow-up 128). Every answer names the tenant (follow-up 273, migration 0026's
`intake_current_tenant_name`), its own only. A signed-out, revoked or malformed session is a
401 and never falls back to the dev tenant.

Every account and key here is made by the test."""

from collections.abc import Callable
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest

from intake_api.apikeys import create_key
from intake_api.dbadmin import libpq_dsn
from intake_api.sessions import COOKIE, create_user, revoke_user_sessions
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID
from tests.conftest import (
    TENANT_A,
    TENANT_B,
    ClientFor,
    Db,
    SecretUrl,
    api_settings,
    new_tenant_name,
)

pytestmark = pytest.mark.anyio

REMOTE = ("192.168.1.20", 40000)  # not loopback: only a credential gets in
NewTenant = Callable[[], UUID]
DEFAULT_CAP = 20 * 1024 * 1024  # `Settings.upload_max_bytes`'s default


@pytest.fixture
def migrator(db: Db) -> str:
    return SecretUrl(libpq_dsn(db.url("migrator")))


async def _signed_in(
    client: httpx.AsyncClient, migrator: str, tenant: UUID
) -> tuple[str, str, str]:
    """(token, email, user id) of a new account of the tenant, signed in with a token."""
    email, password = f"w-{uuid4().hex[:10]}@example.test", uuid4().hex
    user_id = create_user(migrator, tenant, email, password)
    body = {"workspace": str(tenant), "email": email, "password": password, "transport": "token"}
    response = await client.post("/auth/sessions", json=body)
    assert response.status_code == 201, response.text
    return response.json()["token"], email, str(user_id)


async def test_a_session_names_its_tenant_actor_and_display_name(
    client_for: ClientFor, new_tenant: NewTenant, migrator: str
) -> None:
    tenant = new_tenant()
    async with client_for(api_settings(dev_tenant_id=None), client=REMOTE) as client:
        token, email, user_id = await _signed_in(client, migrator, tenant)
        expected = {
            "tenant_id": str(tenant),
            "credential": "session",
            "actor": f"user:{user_id}",
            "display_name": email,
            "tenant_name": new_tenant_name(tenant),  # what `new_tenant` names it
            "upload_max_bytes": DEFAULT_CAP,
        }
        bearer = await client.get("/whoami", headers={"authorization": f"Bearer {token}"})
        assert (bearer.status_code, bearer.json()) == (200, expected)
        # The cookie transport (a GET needs no Origin) gives the same answer.
        cookie = await client.get("/whoami", headers={"cookie": f"{COOKIE}={token}"})
        assert (cookie.status_code, cookie.json()) == (200, expected)
        assert "token" not in bearer.json() and token not in bearer.text


async def test_an_api_key_names_its_tenant_and_key_but_no_person(
    client_for: ClientFor, new_tenant: NewTenant, migrator: str
) -> None:
    tenant = new_tenant()
    key, info = create_key(migrator, tenant, "whoami test")
    async with client_for(api_settings(dev_tenant_id=None), client=REMOTE) as client:
        response = await client.get("/whoami", headers={"authorization": f"Bearer {key}"})
    assert response.status_code == 200, response.text
    assert response.json() == {
        "tenant_id": str(tenant),
        "credential": "api_key",
        "actor": f"key:{info.prefix}",
        "tenant_name": new_tenant_name(tenant),
        "upload_max_bytes": DEFAULT_CAP,
    }
    assert key not in response.text


async def test_the_dev_tenant_names_itself_and_no_credential(client_for: ClientFor) -> None:
    async with client_for(api_settings()) as client:
        response = await client.get("/whoami")
    assert (response.status_code, response.json()) == (
        200,
        {"tenant_id": str(TENANT_A), "tenant_name": "tenant-a", "upload_max_bytes": DEFAULT_CAP},
    )


async def test_every_credential_is_told_this_api_s_upload_cap(
    client_for: ClientFor, new_tenant: NewTenant, migrator: str
) -> None:
    """Follow-up 333: the cap is this API's setting, not a copy of the default, whoever asks
    (the dev tenant, an API key, a session), and it is the cap `POST /documents` applies: a file
    one byte over it is a 413, one at it is accepted."""
    cap = 4096 + 7
    tenant = new_tenant()
    key, _ = create_key(migrator, tenant, "cap test")
    async with client_for(api_settings(upload_max_bytes=cap)) as local:
        assert (await local.get("/whoami")).json()["upload_max_bytes"] == cap
        png = b"\x89PNG\r\n\x1a\n"
        over = png + b"\0" * (cap + 1 - len(png))
        files = {"file": ("over.png", over, "image/png")}
        assert (await local.post("/documents", files=files)).status_code == 413
        at = png + uuid4().bytes + b"\0" * (cap - len(png) - 16)
        files = {"file": ("at.png", at, "image/png")}
        assert (await local.post("/documents", files=files)).status_code == 201
    settings = api_settings(dev_tenant_id=None, upload_max_bytes=cap)
    async with client_for(settings, client=REMOTE) as remote:
        token, _, _ = await _signed_in(remote, migrator, tenant)
        for credential in (key, token):
            response = await remote.get(
                "/whoami", headers={"authorization": f"Bearer {credential}"}
            )
            assert (response.status_code, response.json()["upload_max_bytes"]) == (200, cap)
        # Negative: no credential, no answer at all (the cap is not served to anyone).
        refused = await remote.get("/whoami")
        assert refused.status_code == 401 and "upload_max_bytes" not in refused.text


async def test_a_session_reads_only_its_own_tenants_name(
    client_for: ClientFor, db: Db, migrator: str
) -> None:
    """Negative (follow-up 273): tenant B's session gets B's name, never A's, from the same API;
    the `api` role still can't read `tenants`; the function names nothing without a tenant or
    for public-samples, and only `api` may call it."""
    async with client_for(api_settings(dev_tenant_id=None), client=REMOTE) as client:
        token, _, _ = await _signed_in(client, migrator, TENANT_B)
        response = await client.get("/whoami", headers={"authorization": f"Bearer {token}"})
    assert response.status_code == 200, response.text
    assert response.json()["tenant_name"] == "tenant-b"
    assert "tenant-a" not in response.text and str(TENANT_A) not in response.text

    with psycopg.connect(libpq_dsn(db.url("api"))) as api:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            api.execute("SELECT name FROM tenants")
        api.rollback()
        for tenant, expected in (
            (str(TENANT_B), "tenant-b"),
            ("", None),
            (str(PUBLIC_SAMPLES_TENANT_ID), None),
        ):
            api.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant,))
            row = api.execute("SELECT intake_current_tenant_name()").fetchone()
            api.rollback()
            assert row == (expected,), tenant
        row = api.execute("SELECT intake_current_tenant_name()").fetchone()  # nothing set
        assert row == (None,)
    for role in ("importer", "maintenance", "exporter", "extract"):
        with (
            psycopg.connect(libpq_dsn(db.url(role))) as conn,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            conn.execute("SELECT intake_current_tenant_name()")


async def test_a_dead_or_malformed_session_is_a_401_not_the_dev_tenant(
    client_for: ClientFor, new_tenant: NewTenant, migrator: str
) -> None:
    """The API here serves a dev tenant to loopback clients; a bad session must not reach it."""
    tenant = new_tenant()
    async with client_for(api_settings()) as client:
        signed_out, _, _ = await _signed_in(client, migrator, tenant)
        gone = await client.delete(
            "/auth/session", headers={"authorization": f"Bearer {signed_out}"}
        )
        assert gone.status_code == 204
        revoked, email, _ = await _signed_in(client, migrator, tenant)
        assert revoke_user_sessions(migrator, tenant, email) == 1
        for token in (signed_out, revoked, f"ises_{'a' * 26}_{'b' * 52}", "ises_junk"):
            for headers in ({"authorization": f"Bearer {token}"}, {"cookie": f"{COOKIE}={token}"}):
                response = await client.get("/whoami", headers=headers)
                assert response.status_code == 401, (token[:8], headers.keys(), response.text)
                assert str(TENANT_A) not in response.text and str(tenant) not in response.text
