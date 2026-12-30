import asyncio
import inspect
import os
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from pydantic import SecretStr
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from intake_api.app import create_app
from intake_api.blobstore import S3BlobStore, open_s3
from intake_api.dbadmin import (
    AdminSettings,
    bootstrap,
    libpq_dsn,
    local_role_passwords,
    migrate,
    set_role_passwords,
    with_database,
)
from intake_api.devsetup import credentials_dir, database_password
from intake_api.settings import Settings, with_password
from intake_api.tenancy import session_factory

# Parallel runs (several worktrees or agents) each set their own; the database is rebuilt per run.
TEST_DATABASE = os.environ.get("INTAKE_TEST_DATABASE", "intake_test")
TENANT_A = UUID("0000000a-0000-4000-8000-00000000000a")
TENANT_B = UUID("0000000b-0000-4000-8000-00000000000b")


class SecretUrl(str):
    """A database URL whose repr hides its password: pytest prints reprs in assertion output and
    tracebacks, and CI logs are public (follow-up 82). The string itself is unchanged."""

    def __repr__(self) -> str:
        return repr(make_url(str(self)).render_as_string(hide_password=True))


def pytest_assertrepr_compare(op: str, left: object, right: object) -> list[str] | None:
    """A failed comparison with a `SecretUrl` on either side is explained by reprs only: pytest's
    own explanation diffs two strings by their text, not their reprs, which would print the
    password (follow-up 82)."""
    if isinstance(left, SecretUrl) or isinstance(right, SecretUrl):
        return [f"{left!r} {op} {right!r}"]
    return None


class Db:
    """URLs for the test database: one per role (ADR 0017), with the role's local password if it
    has one (`uv run intake-dev credentials`), plus the admin login."""

    def __init__(self, admin_url: str) -> None:
        self.admin = SecretUrl(with_database(admin_url, database=TEST_DATABASE))

    def url(self, role: str) -> str:
        password = database_password(role)
        url = with_database(self.admin, user=role)
        return SecretUrl(with_password(url, SecretStr(password) if password else None))

    def __repr__(self) -> str:
        return f"Db(admin={self.admin!r})"


@pytest.fixture(scope="session", autouse=True)
def db() -> Db:
    """A fresh database built from the migrations, with two tenants and one document each."""
    admin_url = AdminSettings().admin_database_url
    bootstrap(admin_url, TEST_DATABASE, recreate=True)
    # Roles are cluster-wide: the same passwords `intake-db setup` sets for the dev database.
    passwords = local_role_passwords()
    set_role_passwords(admin_url, passwords)
    db = Db(admin_url)
    migrate(db.url("migrator"))
    set_role_passwords(admin_url, passwords)
    # Seeded as the admin (a superuser bypasses RLS); tests themselves run as service roles.
    with psycopg.connect(libpq_dsn(db.admin)) as conn:
        for tenant, slug in ((TENANT_A, "tenant-a"), (TENANT_B, "tenant-b")):
            conn.execute(
                "INSERT INTO tenants (id, slug, name) VALUES (%s, %s, %s)", (tenant, slug, slug)
            )
            conn.execute(
                "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes,"
                " sha256, object_key) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    tenant,
                    "upload",
                    f"{slug}.pdf",
                    "application/pdf",
                    10,
                    "0" * 64,
                    f"{tenant}/{'0' * 64}",
                ),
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


@pytest.hookimpl(tryfirst=True)
def pytest_pycollect_makeitem(collector: pytest.Collector, name: str, obj: object) -> None:
    """Mark async test functions `anyio` before they are collected (follow-up 27): the anyio
    plugin parametrizes by `anyio_backend` only for marked functions, and a mark added after
    collection (the hook above) comes too late for a parametrized test, which then errors with
    `'SubRequest' object has no attribute 'param'`. Collection itself is left to pytest."""
    if (
        isinstance(collector, pytest.Class | pytest.Module)
        and collector.istestfunction(obj, name)
        and inspect.iscoroutinefunction(obj)
        and not any(m.name == "anyio" for m in getattr(obj, "pytestmark", []))
    ):
        pytest.mark.anyio(obj)


def service_settings(service: str = "api", **overrides: Any) -> Settings:
    """Settings as a service would load them: its own object-store keys from the gitignored
    infra/local folder (`uv run intake-dev credentials`; CI runs it before the tests)."""
    directory = credentials_dir(service)
    if not directory.is_dir():
        pytest.exit("object-store keys missing: run `uv run intake-dev credentials`", 2)
    return Settings(_secrets_dir=directory, **overrides)


def api_settings(**overrides: Any) -> Settings:
    # Rate-limit windows are fixed and aligned to the epoch (`ratelimit._HIT`): a test whose
    # requests straddle a boundary starts a fresh count and misses its 429 (seen in CI run
    # 52353149140 with the 60 s default). An hour makes that 60 times less likely; a test that
    # needs another window passes its own.
    return service_settings(
        "api", **{"dev_tenant_id": TENANT_A, "rate_limit_window_s": 3600, **overrides}
    )


@asynccontextmanager
async def _client_for(
    settings: Settings, client: tuple[str, int] = ("127.0.0.1", 50000)
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app, client=client)
    # ASGITransport doesn't send lifespan events, so run the lifespan here (it opens the store).
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client,
    ):
        yield client


ClientFor = Callable[..., AbstractAsyncContextManager[httpx.AsyncClient]]


@pytest.fixture
def client_for() -> ClientFor:
    """Build a test client for an app with the given settings."""
    return _client_for


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    """The API acting for tenant A."""
    async with _client_for(api_settings()) as c:
        yield c


@pytest.fixture
async def store_for() -> AsyncIterator[Callable[[str], S3BlobStore]]:
    """Object-store clients holding a given service's keys."""
    async with AsyncExitStack() as stack:
        stores: dict[str, S3BlobStore] = {}
        for service in ("api", "parse_driver", "extract", "validate", "importer"):
            stores[service] = await stack.enter_async_context(open_s3(service_settings(service)))
        yield stores.__getitem__


def new_tenant_name(tenant_id: UUID) -> str:
    """The name `new_tenant` gives a tenant: unique by its id."""
    return f"test tenant {tenant_id.hex[:12]}"


@pytest.fixture
def new_tenant(db: Db) -> Callable[[], UUID]:
    """Create an empty tenant, for tests that count or list a tenant's documents. Its name is
    `new_tenant_name(id)`: names are unique (migration 0032), so each tenant gets its own."""

    def make() -> UUID:
        tenant_id = uuid4()
        with psycopg.connect(libpq_dsn(db.admin)) as conn:
            conn.execute(
                "INSERT INTO tenants (id, slug, name) VALUES (%s, %s, %s)",
                (tenant_id, f"t-{tenant_id.hex[:12]}", new_tenant_name(tenant_id)),
            )
        return tenant_id

    return make


def parse_row(
    sql: psycopg.Connection,
    tenant: UUID,
    doc: UUID,
    generation: int = 1,
    producer: str = "test-parser-1",
) -> None:
    """The parsed-text row a parse stores with its layout and page images, unless the document's
    generation has one by `producer` already: the page-image and layout routes find a
    generation's parse by it (follow-up 920). Its object is never stored: those routes don't
    read it. The key is its tenant's and hash's (migration 0018's CHECK)."""
    digest = uuid4().hex * 2
    sql.execute(
        "INSERT INTO artefacts (tenant_id, document_id, generation, kind, producer, page,"
        " object_key, sha256, size_bytes, metadata)"
        " SELECT %s, %s, %s, 'parsed_text', %s, NULL, %s, %s, 1, '{}'::jsonb"
        " WHERE NOT EXISTS (SELECT 1 FROM artefacts WHERE document_id = %s AND generation = %s"
        " AND kind = 'parsed_text' AND producer = %s)",
        (
            tenant,
            doc,
            generation,
            producer,
            f"{tenant}/{digest}",
            digest,
            doc,
            generation,
            producer,
        ),
    )


SessionsFor = Callable[[str], async_sessionmaker[AsyncSession]]


@pytest.fixture
async def sessions_for(db: Db) -> AsyncIterator[SessionsFor]:
    """Tenant-session factories connecting as a given service role."""
    engines: list[AsyncEngine] = []

    def make(role: str) -> async_sessionmaker[AsyncSession]:
        engine = create_async_engine(db.url(role), pool_size=2, max_overflow=0)
        engines.append(engine)
        return session_factory(engine)

    yield make
    for engine in engines:
        await engine.dispose()


@pytest.fixture
def admin_sql(db: Db) -> Iterator[psycopg.Connection]:
    """An autocommit admin connection, for inspecting and arranging state outside RLS."""
    with psycopg.connect(libpq_dsn(db.admin), autocommit=True) as conn:
        yield conn


@pytest.fixture(scope="session")
def _spend_probe(db: Db) -> Iterator[psycopg.Connection]:
    with psycopg.connect(libpq_dsn(db.admin), autocommit=True) as conn:
        yield conn


def _spent_today(conn: psycopg.Connection) -> Decimal | None:
    try:
        row = conn.execute("SELECT intake_model_spend_today()").fetchone()
    except psycopg.errors.UndefinedFunction:  # a migration test has the schema downgraded
        return None
    return None if row is None else Decimal(row[0])


@pytest.fixture(autouse=True)
def _no_spend_left_behind(_spend_probe: psycopg.Connection) -> Iterator[None]:
    """Today's recorded model spend is global (migration 0003) and the test configs cap it at
    $0, so a test that leaves a costed `extraction_runs` row behind makes every later extract
    test in the run defer with `SpendCapReached`. Fail the test that left it, not the others."""
    before = _spent_today(_spend_probe)
    yield
    after = _spent_today(_spend_probe)
    if before is not None and after is not None and after > before:
        pytest.fail(
            f"this test left ${after - before} of recorded model spend for today: delete its"
            " costed extraction_runs rows when it ends (see test_extract's spend test)"
        )
