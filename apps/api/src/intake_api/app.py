"""FastAPI application factory."""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI
from starlette.middleware.trustedhost import TrustedHostMiddleware

from intake_api import (
    __version__,
    documents,
    email_intake,
    health,
    results,
    review,
    runs,
    webhooks,
)
from intake_api.blobstore import BlobStore, open_s3
from intake_api.db import create_engine
from intake_api.sessions import router as sessions_router
from intake_api.settings import Settings, get_settings
from intake_api.tenancy import session_factory


def create_app(settings: Settings | None = None, *, blobstore: BlobStore | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            if blobstore is None:
                app.state.blobstore = await stack.enter_async_context(open_s3(settings))
            yield
            await app.state.engine.dispose()

    app = FastAPI(title="Intake API", version=__version__, lifespan=lifespan)
    # Refuse requests for any other Host name: a DNS-rebinding page can't reach the API.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts)
    app.state.settings = settings
    app.state.engine = create_engine(settings.database_url)
    app.state.sessions = session_factory(app.state.engine)
    app.state.blobstore = blobstore
    app.include_router(health.router)
    app.include_router(documents.router)
    app.include_router(results.router)
    app.include_router(review.router)
    app.include_router(webhooks.router)
    app.include_router(email_intake.router)
    app.include_router(runs.router)
    app.include_router(sessions_router)
    return app
