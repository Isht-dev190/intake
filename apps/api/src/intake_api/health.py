"""Liveness and readiness probes.

Readiness (ADR 0015): Postgres decides it. The object store and the model providers are reported
alongside and can only make it `degraded`, never take the API out of service: an unreachable
store (uploads fail, reads work), or a provider whose calls are being deferred by its pause
(`providers`, follow-up 105: paused, or waiting on a probe). The probe is unauthenticated, so a
provider entry carries its name, state, the pause's end and an error class, nothing else."""

import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from intake_api.blobstore import ARTEFACTS, BlobStore, BlobStoreError
from intake_api.containment import ProviderState, degrades, provider_states

log = logging.getLogger(__name__)
router = APIRouter(prefix="/healthz", tags=["health"])


class Live(BaseModel):
    status: Literal["ok"]


class Ready(BaseModel):
    # degraded: the API serves reads, but uploads fail until the object store is back, or a
    # model provider is paused (its documents wait), or the providers' state could not be read.
    status: Literal["ok", "degraded", "unavailable"]
    database: Literal["ok", "unreachable"]
    object_store: Literal["ok", "unreachable"]
    # Providers with a pause no success has cleared yet; [] when none. Null when they could not
    # be read (the database is down, or the read timed out).
    providers: list[ProviderState] | None


@router.get("/live")
async def live() -> Live:
    """The process is up. Never touches dependencies."""
    return Live(status="ok")


@router.get("/ready", responses={503: {"model": Ready}})
async def ready(request: Request, response: Response) -> Ready:
    """The API can serve traffic: Postgres answers within the timeout. The object store is
    checked and reported alongside."""
    timeout_s = request.app.state.settings.ready_timeout_s
    engine = request.app.state.engine
    database, object_store, providers = await asyncio.gather(
        _check_database(engine, timeout_s),
        _check_object_store(request.app.state.blobstore, timeout_s),
        _check_providers(engine, timeout_s),
    )
    # Readiness turns on Postgres only (ADR 0015): reads still work without the object store or
    # a provider, so their state is reported but doesn't take the API out of service.
    ok = database == "ok"
    if not ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    # A provider state that could not be read is unknown, never reported as healthy.
    healthy = object_store == "ok" and providers is not None and not degrades(providers)
    overall = "unavailable" if not ok else ("ok" if healthy else "degraded")
    if not ok:
        providers = None  # read in parallel; without the database it says nothing reliable
    return Ready(status=overall, database=database, object_store=object_store, providers=providers)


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


async def _check_providers(engine: AsyncEngine, timeout_s: float) -> list[ProviderState] | None:
    try:
        async with asyncio.timeout(timeout_s):
            async with engine.connect() as conn:
                return await provider_states(conn)
    except (TimeoutError, OSError, SQLAlchemyError) as exc:
        log.warning("readiness: provider state check failed: %s", type(exc).__name__)
        return None


async def _check_object_store(store: BlobStore, timeout_s: float) -> Check:
    try:
        async with asyncio.timeout(timeout_s):
            await store.ping(ARTEFACTS)
    except (TimeoutError, BlobStoreError) as exc:
        log.warning("readiness: object store check failed: %s", type(exc).__name__)
        return "unreachable"
    return "ok"
