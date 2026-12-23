"""Worker processes: `intake-worker <stage>` runs one stage's queue as that stage's own database
role (ADR 0012 bulkheads, ADR 0017); `intake-worker maintenance` runs the periodic upkeep."""

import argparse
import asyncio
import logging
import sys
from collections.abc import Mapping

import procrastinate
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api import maintenance, queue
from intake_api.db import create_engine
from intake_api.dbadmin import libpq_dsn
from intake_api.settings import load_settings
from intake_api.stages import StageRunner, StageWork
from intake_api.tenancy import session_factory

log = logging.getLogger(__name__)

# The database role (and object-store identity) each stage runs as.
STAGE_ROLES: Mapping[str, str] = {
    "parse": "parse_driver",
    "extract": "extract",
    "validate": "validate",
    "deliver": "deliver",
}


def stage_work(stage: str) -> StageWork:
    """The work function of each built stage. Stages join as they are built (1.4 onwards)."""
    raise SystemExit(f"stage {stage!r} is not built yet")


def register_maintenance(
    app: procrastinate.App,
    sessions: async_sessionmaker[AsyncSession],
    policy: queue.RetryPolicy,
) -> None:
    queue.register_periodic(app, "sweep", "* * * * *", lambda: maintenance.sweep(sessions))
    queue.register_periodic(
        app, "stalled", "* * * * *", lambda: maintenance.handle_stalled(app, sessions, policy)
    )
    queue.register_periodic(app, "cleanup", "17 * * * *", lambda: maintenance.cleanup(app))


async def run(name: str, concurrency: int) -> None:
    role = STAGE_ROLES.get(name, "maintenance")
    settings = load_settings(role)
    engine = create_engine(settings.database_url)
    sessions = session_factory(engine)
    app = queue.create_app(libpq_dsn(settings.database_url), pool_max=concurrency + 2)
    policy = queue.RetryPolicy()
    if name == "maintenance":
        register_maintenance(app, sessions, policy)
    else:
        runner = StageRunner(name, stage_work(name), sessions, policy)
        queue.register_stage(app, name, runner, policy)
    log.info("worker starting", extra={"queue": name, "role": role})
    try:
        await queue.run_worker(app, [name], concurrency=concurrency)
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="intake-worker")
    parser.add_argument("queue", choices=[*STAGE_ROLES, "maintenance"])
    parser.add_argument("--concurrency", type=int, default=1)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # psycopg's async mode can't run on Windows' default ProactorEventLoop.
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(run(args.queue, args.concurrency), loop_factory=loop_factory)
