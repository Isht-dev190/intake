"""Liveness and readiness probes."""

import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from intake_api.blobstore import ARTEFACTS, BlobStore, BlobStoreError

log = logging.getLogger(__name__)
router = APIRouter(prefix="/healthz", tags=["health"])


class Live(BaseModel):
    status: Literal["ok"]


class Ready(BaseModel):
    # degraded: the API serves reads, but uploads fail until the object store is back.
    status: Literal["ok", "degraded", "unavailable"]
    database: Literal["ok", "unreachable"]
    object_store: Literal["ok", "unreachable"]


@router.get("/live")
async def live() -> Live:
    """The process is up. Never touches dependencies."""
    return Live(status="ok")


@router.get("/ready", responses={503: {"model": Ready}})
async def ready(request: Request, response: Response) -> Ready:
    """The API can serve traffic: Postgres answers within the timeout. The object store is
    checked and reported alongside."""
    timeout_s = request.app.state.settings.ready_timeout_s
    database, object_store = await asyncio.gather(
        _check_database(request.app.state.engine, timeout_s),
        _check_object_store(request.app.state.blobstore, timeout_s),
    )
    # Readiness turns on Postgres only (ADR 0015): reads still work without the object store,
    # so its state is reported but doesn't take the API out of service.
    ok = database == "ok"
    if not ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    overall = "unavailable" if not ok else ("ok" if object_store == "ok" else "degraded")
    return Ready(status=overall, database=database, object_store=object_store)


Check = Literal["ok", "unreachable"]


async def _check_database(engine: AsyncEngine, timeout_s: float) -> Check:
    try:
        async with asyncio.timeout(timeout_s):
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
    except (TimeoutError, OSError, SQLAlchemyError) as exc:
        log.warning("readiness: database check failed: %s", type(exc).__name__)
        return "unreachable"
    return "ok"


async def _check_object_store(store: BlobStore, timeout_s: float) -> Check:
    try:
        async with asyncio.timeout(timeout_s):
            await store.ping(ARTEFACTS)
    except (TimeoutError, BlobStoreError) as exc:
        log.warning("readiness: object store check failed: %s", type(exc).__name__)
        return "unreachable"
    return "ok"
