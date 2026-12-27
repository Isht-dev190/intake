from collections.abc import Iterator

import httpx
import psycopg
import pytest

from intake_api.settings import Settings
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID
from tests.conftest import ClientFor, api_settings


@pytest.fixture
def no_pauses(admin_sql: psycopg.Connection) -> Iterator[psycopg.Connection]:
    """`provider_pauses` is global and the containment tests leave paused rows behind."""
    admin_sql.execute("DELETE FROM provider_pauses")
    yield admin_sql
    admin_sql.execute("DELETE FROM provider_pauses")


async def test_live_is_ok(client: httpx.AsyncClient) -> None:
    response = await client.get("/healthz/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_ready_when_database_answers(
    client: httpx.AsyncClient, no_pauses: psycopg.Connection
) -> None:
    response = await client.get("/healthz/ready")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "database": "ok",
        "object_store": "ok",
        "providers": [],
    }


async def test_a_paused_provider_is_degraded_never_unready(
    client: httpx.AsyncClient, no_pauses: psycopg.Connection
) -> None:
    """ADR 0015: "Ollama is reported as degraded, never unhealthy" (follow-up 105). The entry
    carries the provider, its state, the pause's end and an error class, nothing else."""
    no_pauses.execute(
        "INSERT INTO provider_pauses (provider, consecutive_failures, pauses, paused_until,"
        " reason, last_status) VALUES ('ollama', 3, 1, now() + interval '10 minutes',"
        " 'ProviderUnavailableError 503', 503)"
    )
    response = await client.get("/healthz/ready")
    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["database"], body["object_store"]) == ("degraded", "ok", "ok")
    [ollama] = body["providers"]
    assert set(ollama) == {"provider", "state", "paused_until", "reason"}
    assert (ollama["provider"], ollama["state"], ollama["reason"]) == (
        "ollama",
        "paused",
        "ProviderUnavailableError 503",
    )


async def test_a_pause_that_has_ended_is_listed_but_not_degraded(
    client: httpx.AsyncClient, no_pauses: psycopg.Connection
) -> None:
    """The next call probes it: documents are no longer being held back."""
    no_pauses.execute(
        "INSERT INTO provider_pauses (provider, consecutive_failures, pauses, paused_until,"
        " reason) VALUES ('gemini', 3, 1, now() - interval '1 minute', 'ProviderUnavailableError')"
    )
    body = (await client.get("/healthz/ready")).json()
    assert body["status"] == "ok"
    assert [(p["provider"], p["state"]) for p in body["providers"]] == [("gemini", "pause_ended")]


async def test_unreadable_provider_state_is_degraded_not_ok(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of 2026-12-27 (Low): Postgres answers but the provider read fails (a timeout):
    the providers' state is unknown, so readiness is degraded, never ok."""

    async def times_out(conn: object) -> None:
        raise TimeoutError

    monkeypatch.setattr("intake_api.health.provider_states", times_out)
    response = await client.get("/healthz/ready")
    assert response.status_code == 200
    assert response.json() == {
        "status": "degraded",
        "database": "ok",
        "object_store": "ok",
        "providers": None,
    }


async def test_ready_is_503_when_database_unreachable(client_for: ClientFor) -> None:
    # Nothing listens on port 1; the probe must fail fast and say why, not hang or 500.
    settings = api_settings(
        database_url="postgresql+psycopg://intake@127.0.0.1:1/intake", ready_timeout_s=1.0
    )
    async with client_for(settings) as client:
        response = await client.get("/healthz/ready")
    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "database": "unreachable",
        "object_store": "ok",
        "providers": None,
    }


async def test_ready_is_degraded_when_object_store_unreachable(
    client_for: ClientFor, no_pauses: psycopg.Connection
) -> None:
    # ADR 0015: readiness turns on Postgres only; reads keep working without the store.
    settings = api_settings(s3_endpoint_url="http://127.0.0.1:1", ready_timeout_s=3.0)
    async with client_for(settings) as client:
        response = await client.get("/healthz/ready")
    assert response.status_code == 200
    assert response.json() == {
        "status": "degraded",
        "database": "ok",
        "object_store": "unreachable",
        "providers": [],
    }


def test_settings_refuse_dev_tenant_off_loopback() -> None:
    with pytest.raises(ValueError, match="loopback"):
        Settings(host="0.0.0.0")  # noqa: S104
    assert Settings(host="0.0.0.0", dev_tenant_id=None).dev_tenant_id is None  # noqa: S104
    assert Settings(host="::1").dev_tenant_id is not None
    # An empty variable turns the dev tenant off (INTAKE_DEV_TENANT_ID=).
    assert Settings(dev_tenant_id="").dev_tenant_id is None
    with pytest.raises(ValueError, match="public-samples"):
        Settings(dev_tenant_id=PUBLIC_SAMPLES_TENANT_ID)


def test_settings_reject_sync_driver() -> None:
    with pytest.raises(ValueError, match="postgresql\\+psycopg"):
        Settings(database_url="postgresql://intake@127.0.0.1:5432/intake")
