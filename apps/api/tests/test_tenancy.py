"""Tenant isolation as the service roles (ADR 0017 negative tests, 1.1 subset)."""

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from intake_api.schema import documents
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID, session_factory, tenant_session
from tests.conftest import TENANT_A, TENANT_B, Db

SERVICE_ROLES = ["api", "parse_driver", "extract", "validate", "deliver", "importer", "maintenance"]
SET_TENANT = text("SELECT set_config('app.tenant_id', :t, true)")
NEW_DOC: dict[str, Any] = {
    "source": "upload",
    "filename": "n.pdf",
    "content_type": "application/pdf",
    "size_bytes": 1,
    "sha256": "1" * 64,
}


def _new_doc(tenant: UUID, **extra: Any) -> dict[str, Any]:
    """NEW_DOC for `tenant`, with the object key its tenant and hash give (migration 0018)."""
    return {"tenant_id": tenant, **NEW_DOC, "object_key": f"{tenant}/{NEW_DOC['sha256']}", **extra}


@pytest.fixture
async def engine_for(db: Db) -> AsyncIterator[Any]:
    engines: list[AsyncEngine] = []

    def make(role: str) -> AsyncEngine:
        # One pooled connection, so consecutive transactions reuse it.
        engine = create_async_engine(db.url(role), pool_size=1, max_overflow=0)
        engines.append(engine)
        return engine

    yield make
    for engine in engines:
        await engine.dispose()


async def _visible_tenants(conn: AsyncConnection) -> set[UUID]:
    rows = await conn.execute(select(documents.c.tenant_id))
    return set(rows.scalars())


async def test_every_service_role_connects_without_bypass(engine_for: Any) -> None:
    for role in SERVICE_ROLES:
        async with engine_for(role).connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT current_user, rolsuper, rolbypassrls FROM pg_roles"
                        " WHERE rolname = current_user"
                    )
                )
            ).one()
        assert tuple(row) == (role, False, False)


async def test_no_tenant_sees_no_rows_and_no_error(engine_for: Any) -> None:
    async with engine_for("api").connect() as conn:
        count = (await conn.execute(select(func.count()).select_from(documents))).scalar_one()
    assert count == 0


async def test_tenant_sees_only_its_own_rows(engine_for: Any) -> None:
    async with engine_for("api").begin() as conn:
        await conn.execute(SET_TENANT, {"t": str(TENANT_A)})
        assert await _visible_tenants(conn) == {TENANT_A}


async def test_tenant_setting_does_not_survive_into_the_next_transaction(engine_for: Any) -> None:
    engine = engine_for("api")
    async with engine.begin() as conn:
        await conn.execute(SET_TENANT, {"t": str(TENANT_A)})
        pid = (await conn.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        assert await _visible_tenants(conn) == {TENANT_A}
    async with engine.begin() as conn:
        assert (await conn.execute(text("SELECT pg_backend_pid()"))).scalar_one() == pid
        setting = await conn.execute(text("SELECT current_setting('app.tenant_id', true)"))
        assert setting.scalar_one() in (None, "")
        assert await _visible_tenants(conn) == set()


async def test_cross_tenant_insert_is_rejected(engine_for: Any) -> None:
    async with engine_for("api").begin() as conn:
        await conn.execute(SET_TENANT, {"t": str(TENANT_A)})
        with pytest.raises(DBAPIError, match="row-level security"):
            await conn.execute(documents.insert().values(**_new_doc(TENANT_B)))


async def test_cross_tenant_update_changes_nothing(engine_for: Any) -> None:
    async with engine_for("api").begin() as conn:
        await conn.execute(SET_TENANT, {"t": str(TENANT_A)})
        result = await conn.execute(
            documents.update().where(documents.c.tenant_id == TENANT_B).values(position="parsed")
        )
        assert result.rowcount == 0
        await conn.rollback()


async def test_insert_returning_works_with_the_api_grants(engine_for: Any) -> None:
    async with engine_for("api").begin() as conn:
        await conn.execute(SET_TENANT, {"t": str(TENANT_A)})
        row = (
            await conn.execute(
                documents.insert()
                .values(**_new_doc(TENANT_A))
                .returning(documents.c.id, documents.c.position, documents.c.is_public_sample)
            )
        ).one()
        assert (row.position, row.is_public_sample) == ("received", False)
        await conn.rollback()


async def test_api_cannot_create_public_sample_documents(engine_for: Any) -> None:
    async with engine_for("api").begin() as conn:
        await conn.execute(SET_TENANT, {"t": str(PUBLIC_SAMPLES_TENANT_ID)})
        with pytest.raises(DBAPIError, match="row-level security"):
            await conn.execute(documents.insert().values(**_new_doc(PUBLIC_SAMPLES_TENANT_ID)))


async def test_importer_creates_public_samples_flagged_by_the_schema(engine_for: Any) -> None:
    async with engine_for("importer").begin() as conn:
        await conn.execute(SET_TENANT, {"t": str(PUBLIC_SAMPLES_TENANT_ID)})
        flag = await conn.execute(
            documents.insert()
            .values(**_new_doc(PUBLIC_SAMPLES_TENANT_ID, source="dataset"))
            .returning(documents.c.is_public_sample)
        )
        assert flag.scalar_one() is True
        await conn.rollback()


async def test_is_public_sample_cannot_be_written(engine_for: Any) -> None:
    async with engine_for("api").begin() as conn:
        await conn.execute(SET_TENANT, {"t": str(TENANT_A)})
        with pytest.raises(DBAPIError, match="generated column"):
            await conn.execute(
                documents.insert().values(is_public_sample=True, **_new_doc(TENANT_A))
            )


async def test_tenant_session_sets_the_tenant_in_every_transaction(engine_for: Any) -> None:
    factory = session_factory(engine_for("api"))
    async with tenant_session(factory, TENANT_B) as session:
        for _ in range(2):  # a job's read transaction, then its write transaction (ADR 0009)
            async with session.begin():
                rows = await session.execute(select(documents.c.tenant_id))
                assert set(rows.scalars()) == {TENANT_B}


async def test_session_without_tenant_sees_nothing(engine_for: Any) -> None:
    factory = session_factory(engine_for("api"))
    async with factory() as session, session.begin():
        rows = await session.execute(select(documents.c.id))
        assert rows.all() == []
