import httpx
import pytest

from intake_api.settings import Settings
from tests.conftest import ClientFor


async def test_live_is_ok(client: httpx.AsyncClient) -> None:
    response = await client.get("/healthz/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_ready_when_database_answers(client: httpx.AsyncClient) -> None:
    response = await client.get("/healthz/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


async def test_ready_is_503_when_database_unreachable(client_for: ClientFor) -> None:
    # Nothing listens on port 1; the probe must fail fast and say why, not hang or 500.
    settings = Settings(
        database_url="postgresql+psycopg://intake@127.0.0.1:1/intake", ready_timeout_s=1.0
    )
    async with client_for(settings) as client:
        response = await client.get("/healthz/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "database": "unreachable"}


def test_settings_reject_sync_driver() -> None:
    with pytest.raises(ValueError, match="postgresql\\+psycopg"):
        Settings(database_url="postgresql://intake@127.0.0.1:5432/intake")
