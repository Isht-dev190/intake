"""Smoke test: async psycopg talks to the Compose Postgres (version 17)."""

import psycopg
from sqlalchemy.engine import make_url

from intake_api.settings import Settings


async def test_async_psycopg_connects_to_postgres_17() -> None:
    url = make_url(Settings().database_url).set(drivername="postgresql")
    dsn = url.render_as_string(hide_password=False)
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        cur = await conn.execute("SHOW server_version_num")
        row = await cur.fetchone()
    assert row is not None
    assert 170000 <= int(row[0]) < 180000
