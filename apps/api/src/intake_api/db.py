"""Database engine. SQLAlchemy 2 Core, async, psycopg 3 driver (ADR 0009)."""

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


def create_engine(url: str, *, connect_timeout_s: int = 5) -> AsyncEngine:
    # The engine connects lazily, so creating it never blocks startup on the database.
    return create_async_engine(
        url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        connect_args={"connect_timeout": connect_timeout_s},
    )
