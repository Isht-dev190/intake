"""Intake API."""

import asyncio
import sys

__version__ = "0.1.0"


def main() -> None:
    """Run the API server (`uv run intake-api`)."""
    import logging

    import uvicorn

    from intake_api import logs
    from intake_api.settings import get_settings

    settings = get_settings()
    logs.configure(logging.INFO, settings.log_format)
    server = uvicorn.Server(
        uvicorn.Config(
            "intake_api.app:create_app",
            factory=True,
            host=settings.host,
            port=settings.port,
            # No logging config of uvicorn's own: its loggers reach the root handler `logs` set.
            log_config=None,
        )
    )
    # psycopg's async mode can't run on Windows' default ProactorEventLoop.
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(server.serve(), loop_factory=loop_factory)
