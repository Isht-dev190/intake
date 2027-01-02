"""Tenant scoping (ADR 0017): every transaction starts by setting `app.tenant_id`."""

from typing import Any
from uuid import UUID

from sqlalchemy import event, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session, SessionTransaction

# Fixed, so the generated column and the INSERT policy can name it (migration 0001).
PUBLIC_SAMPLES_TENANT_ID = UUID("00000000-0000-4000-8000-000000000001")
# The one tenant the API acts for until API keys land (S5.4); created by `intake-db setup`.
LOCAL_DEV_TENANT_ID = UUID("00000000-0000-4000-8000-000000000002")

_SET_TENANT = text("SELECT set_config('app.tenant_id', :tenant_id, true)")


class TenantSession(Session):
    """A session bound to one tenant. With no tenant, RLS shows no rows (fail closed)."""


@event.listens_for(TenantSession, "after_begin")
def _set_tenant(session: Session, _tx: SessionTransaction, connection: Connection) -> None:
    tenant_id = session.info.get("tenant_id")
    if tenant_id is not None:
        # Bound parameter and transaction-local (`true`): never string-formatted, never leaks
        # to the next transaction on a pooled connection.
        connection.execute(_SET_TENANT, {"tenant_id": str(UUID(str(tenant_id)))})


def session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, sync_session_class=TenantSession, expire_on_commit=False)


def tenant_session(
    factory: async_sessionmaker[AsyncSession], tenant_id: UUID, **kwargs: Any
) -> AsyncSession:
    return factory(info={"tenant_id": tenant_id}, **kwargs)
