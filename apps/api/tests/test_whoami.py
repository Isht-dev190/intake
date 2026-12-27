"""`GET /whoami` for a header (U9 groundwork), against real Postgres: a session names its tenant,
its actor (`user:<id>`, as the review queue attributes it) and the account's email as the display
name; an API key names its tenant and `key:<prefix>` and no person; the loopback dev tenant keeps
its bare `{"tenant_id": ...}` (follow-up 128). A signed-out, revoked or malformed session is a
401 and never falls back to the dev tenant. There is no tenant name (follow-up 273).

Every account and key here is made by the test."""

from collections.abc import Callable
from uuid import UUID, uuid4

import httpx
import pytest

from intake_api.apikeys import create_key
from intake_api.dbadmin import libpq_dsn
from intake_api.sessions import COOKIE, create_user, revoke_user_sessions
from tests.conftest import TENANT_A, ClientFor, Db, SecretUrl, api_settings

pytestmark = pytest.mark.anyio

REMOTE = ("192.168.1.20", 40000)  # not loopback: only a credential gets in
NewTenant = Callable[[], UUID]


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
    }
    assert key not in response.text


async def test_the_dev_tenant_reply_is_unchanged(client_for: ClientFor) -> None:
    async with client_for(api_settings()) as client:
        response = await client.get("/whoami")
    assert (response.status_code, response.json()) == (200, {"tenant_id": str(TENANT_A)})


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
