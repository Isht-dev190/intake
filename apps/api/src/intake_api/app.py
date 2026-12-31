"""FastAPI application factory."""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import Receive, Scope, Send

from intake_api import (
    __version__,
    documents,
    email_intake,
    exports,
    health,
    imap,
    logs,
    observability,
    results,
    review,
    runs,
    webhooks,
)
from intake_api.blobstore import BlobStore, open_s3
from intake_api.db import create_engine
from intake_api.drive import router as drive_router
from intake_api.drive_output import router as drive_output_router
from intake_api.eval_results import router as eval_results_router
from intake_api.observability import SentryContext
from intake_api.overview import router as overview_router
from intake_api.page_images import router as page_images_router
from intake_api.sessions import router as sessions_router
from intake_api.settings import Settings, get_settings
from intake_api.sheets import router as sheets_router
from intake_api.tenancy import session_factory


class IntakeApp(FastAPI):
    """The API's FastAPI app. Each request's trace headers pass `gate_trace_headers` before
    anything else sees them, Sentry's ASGI wrapper included (it wraps `Starlette.__call__`,
    which this calls last; follow-up 236)."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await super().__call__(observability.gate_trace_headers(scope), receive, send)


def create_app(settings: Settings | None = None, *, blobstore: BlobStore | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            if blobstore is None:
                app.state.blobstore = await stack.enter_async_context(open_s3(settings))
            yield
            await app.state.engine.dispose()

    app = IntakeApp(title="Intake API", version=__version__, lifespan=lifespan)
    # Refuse requests for any other Host name: a DNS-rebinding page can't reach the API.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts)
    # Inside RequestContext: the request's IDs on its Sentry events and span (S7.1).
    app.add_middleware(SentryContext)
    # Outermost: every response, a refused Host's included, carries the request id (S7.2).
    app.add_middleware(logs.RequestContext)
    app.state.settings = settings
    app.state.engine = create_engine(settings.database_url)
    app.state.sessions = session_factory(app.state.engine)
    app.state.blobstore = blobstore
    app.include_router(health.router)
    app.include_router(documents.router)
    app.include_router(documents.identity_router)
    app.include_router(results.router)
    app.include_router(review.router)
    app.include_router(webhooks.router)
    app.include_router(exports.router)  # 6.6 output push on request (ADR 0026)
    app.include_router(email_intake.router)
    app.include_router(runs.router)
    app.include_router(sessions_router)
    app.include_router(drive_router)  # S6.2 Google Drive intake (ADR 0024)
    app.include_router(sheets_router)  # S6.5 Google Sheets export (ADR 0025)
    app.include_router(drive_output_router)  # 6.6 Drive output connector (ADR 0026)
    app.include_router(imap.router)  # S6.3 IMAP status read (ADR 0022, follow-up 197)
    app.include_router(eval_results_router)  # S4.6 published eval results (migration 0024)
    app.include_router(overview_router)  # U13 home-page counts
    app.include_router(page_images_router)  # U4 page images beside the review form
    # A 422 that echoes no request input (follow-up 138).
    app.add_exception_handler(RequestValidationError, documents.request_validation_error)
    return app
