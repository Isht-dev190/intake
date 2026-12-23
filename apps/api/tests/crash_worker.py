"""A parse worker that hangs mid-job, for the crash test.

`python -m tests.crash_worker <database url> <marker file>` writes the marker once its job has
started, then waits to be killed."""

import asyncio
import sys
from pathlib import Path

from sqlalchemy.ext.asyncio import create_async_engine

from intake_api import queue
from intake_api.dbadmin import libpq_dsn
from intake_api.stages import StageJob, StageResult, StageRunner
from intake_api.tenancy import session_factory


async def main(url: str, marker: Path) -> None:
    async def hang(job: StageJob) -> StageResult:
        marker.write_text(str(job.document.id), encoding="utf-8")  # noqa: ASYNC240
        await asyncio.sleep(600)
        raise AssertionError("should have been killed")

    sessions = session_factory(create_async_engine(url))
    policy = queue.RetryPolicy()
    app = queue.create_app(libpq_dsn(url))
    queue.register_stage(app, "parse", StageRunner("parse", hang, sessions, policy), policy)
    await queue.run_worker(app, ["parse"])


if __name__ == "__main__":
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(main(sys.argv[1], Path(sys.argv[2])), loop_factory=loop_factory)
