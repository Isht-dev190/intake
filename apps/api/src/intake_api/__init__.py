"""Intake API."""

import asyncio
import sys

__version__ = "0.1.0"


def main() -> None:
    """Run the API server (`uv run intake-api`)."""
    import logging

    import uvicorn

    from intake_api import logs, observability
    from intake_api.settings import get_settings

    settings = get_settings()
    logs.configure(logging.INFO, settings.log_format)
    # Before the app is built: the SDK patches Starlette and FastAPI as it starts (S7.1).
    observability.init("api")
    server = uvicorn.Server(
        uvicorn.Config(
            "intake_api.app:create_app",
            factory=True,
            host=settings.host,
            port=settings.port,
            # The client address is the TCP peer unless a proxy is listed, and then only that
            # proxy's `X-Forwarded-For` is read (follow-up 543; `ratelimit.client_address`).
            # Passed explicitly: uvicorn's `FORWARDED_ALLOW_IPS` and loopback default don't apply.
            proxy_headers=bool(settings.trusted_proxies),
            forwarded_allow_ips=settings.trusted_proxies or None,
            # No logging config of uvicorn's own: its loggers reach the root handler `logs` set.
            # Its access line loses the query string there (`logs.AccessQueryFilter`).
            log_config=None,
        )
    )
    # psycopg's async mode can't run on Windows' default ProactorEventLoop.
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(server.serve(), loop_factory=loop_factory)
