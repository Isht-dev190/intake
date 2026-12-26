import httpx
import pytest

from intake_api.settings import Settings
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID
from tests.conftest import ClientFor, api_settings


async def test_live_is_ok(client: httpx.AsyncClient) -> None:
    response = await client.get("/healthz/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_ready_when_database_answers(client: httpx.AsyncClient) -> None:
    response = await client.get("/healthz/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok", "object_store": "ok"}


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
    }


async def test_ready_is_degraded_when_object_store_unreachable(client_for: ClientFor) -> None:
    # ADR 0015: readiness turns on Postgres only; reads keep working without the store.
    settings = api_settings(s3_endpoint_url="http://127.0.0.1:1", ready_timeout_s=3.0)
    async with client_for(settings) as client:
        response = await client.get("/healthz/ready")
    assert response.status_code == 200
    assert response.json() == {
        "status": "degraded",
        "database": "ok",
        "object_store": "unreachable",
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
