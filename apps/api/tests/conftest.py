import asyncio
import inspect
import os
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any
from uuid import UUID

import httpx
import psycopg
import pytest

from intake_api.app import create_app
from intake_api.dbadmin import AdminSettings, bootstrap, libpq_dsn, migrate, with_database
from intake_api.settings import Settings

TEST_DATABASE = "intake_test"
TENANT_A = UUID("0000000a-0000-4000-8000-00000000000a")
TENANT_B = UUID("0000000b-0000-4000-8000-00000000000b")


class Db:
    """URLs for the test database: one per role (ADR 0017), plus the admin login."""

    def __init__(self, admin_url: str) -> None:
        self.admin = with_database(admin_url, database=TEST_DATABASE)

    def url(self, role: str) -> str:
        return with_database(self.admin, user=role)


@pytest.fixture(scope="session", autouse=True)
def db() -> Db:
    """A fresh database built from the migrations, with two tenants and one document each."""
    admin_url = AdminSettings().admin_database_url
    bootstrap(admin_url, TEST_DATABASE, recreate=True)
    db = Db(admin_url)
    migrate(db.url("migrator"))
    # Seeded as the admin (a superuser bypasses RLS); tests themselves run as service roles.
    with psycopg.connect(libpq_dsn(db.admin)) as conn:
        for tenant, slug in ((TENANT_A, "tenant-a"), (TENANT_B, "tenant-b")):
            conn.execute(
                "INSERT INTO tenants (id, slug, name) VALUES (%s, %s, %s)", (tenant, slug, slug)
            )
            conn.execute(
                "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes,"
                " sha256, object_key) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (tenant, "upload", f"{slug}.pdf", "application/pdf", 10, "0" * 64, f"k/{slug}"),
            )
    os.environ["INTAKE_DATABASE_URL"] = db.url("api")
    return db


@pytest.fixture
def anyio_backend() -> tuple[str, dict[str, Any]]:
    # psycopg's async mode can't run on Windows' default ProactorEventLoop.
    if sys.platform == "win32":
        return "asyncio", {"loop_factory": asyncio.SelectorEventLoop}
    return "asyncio", {}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if isinstance(item, pytest.Function) and inspect.iscoroutinefunction(item.obj):
            item.add_marker(pytest.mark.anyio)


@asynccontextmanager
async def _client_for(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    await app.state.engine.dispose()


ClientFor = Callable[[Settings], AbstractAsyncContextManager[httpx.AsyncClient]]


@pytest.fixture
def client_for() -> ClientFor:
    """Build a test client for an app with the given settings."""
    return _client_for


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    async with _client_for(Settings()) as c:
        yield c
