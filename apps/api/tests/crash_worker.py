"""A worker that hangs at a chosen point of its job, for the crash tests (ADR 0011, S2 2.4).

`python -m tests.crash_worker <mode> <database url> <marker file>` writes the marker (the
document ID) once it reaches that point, then waits to be killed. Modes:

- `in-work`: a parse job, stopped inside its work, before anything is written.
- `after-commit`: a parse job whose stage run and finishing transaction have committed (the
  document moved, its artefact stored, the next stage enqueued); stopped before the job is
  acknowledged, so the queue still shows it `doing`.
- `validate-after-verdict`: a validate job running the real `ValidateStage`, stopped after its
  verdict (and review task) committed but before the runner's finish: the rows exist, their stage
  run is still `running`.
"""

import asyncio
import sys
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import create_async_engine

from intake_api import queue
from intake_api.blobstore import open_s3
from intake_api.dbadmin import libpq_dsn
from intake_api.devsetup import credentials_dir
from intake_api.settings import Settings
from intake_api.stages import NewArtefact, StageJob, StageResult, StageRunner
from intake_api.tenancy import session_factory
from intake_api.validate import ValidateStage

MODES = ("in-work", "after-commit", "validate-after-verdict")


async def _hang(marker: Path, document_id: UUID) -> None:
    marker.write_text(str(document_id), encoding="utf-8")  # noqa: ASYNC240
    await asyncio.sleep(600)
    raise AssertionError("should have been killed")


def _parsed(job: StageJob) -> StageResult:
    digest = uuid4().hex * 2
    key = f"{job.document.tenant_id}/{digest}"
    return StageResult("parsed", [NewArtefact("parsed_text", "crash-worker", key, digest, 5)])


async def main(mode: str, url: str, marker: Path) -> None:
    if mode not in MODES:
        raise SystemExit(f"unknown mode {mode!r}; one of {MODES}")
    sessions = session_factory(create_async_engine(url))
    policy = queue.RetryPolicy()
    app = queue.create_app(libpq_dsn(url))

    if mode == "in-work":

        async def stuck(job: StageJob) -> StageResult:
            await _hang(marker, job.document.id)
            raise AssertionError("unreachable")

        runner = StageRunner("parse", stuck, sessions, policy)
        queue.register_stage(app, "parse", runner, policy)
        await queue.run_worker(app, ["parse"])
        return

    if mode == "after-commit":

        async def ok(job: StageJob) -> StageResult:
            return _parsed(job)

        runner = StageRunner("parse", ok, sessions, policy)

        async def then_hang(
            job: queue.JobInfo, tenant_id: UUID, document_id: UUID, generation: int
        ) -> None:
            await runner(job, tenant_id, document_id, generation)
            await _hang(marker, document_id)

        queue.register_stage(app, "parse", then_hang, policy)
        await queue.run_worker(app, ["parse"])
        return

    # validate-after-verdict: the real stage, with validate's own read-only object-store keys.
    async with open_s3(Settings(_secrets_dir=credentials_dir("validate"))) as store:
        real = ValidateStage(store, sessions)

        async def verdict_then_hang(job: StageJob) -> StageResult:
            await real(job)
            await _hang(marker, job.document.id)
            raise AssertionError("unreachable")

        runner = StageRunner("validate", verdict_then_hang, sessions, policy)
        queue.register_stage(app, "validate", runner, policy)
        await queue.run_worker(app, ["validate"])


if __name__ == "__main__":
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(main(sys.argv[1], sys.argv[2], Path(sys.argv[3])), loop_factory=loop_factory)
