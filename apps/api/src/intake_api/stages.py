"""The document state machine and the stage runner (ADR 0012, ADR 0015).

A stage job runs in three steps, and never holds a transaction across its work:
1. start: read the document under the job's tenant, decide whether the job still applies, and
   record a `stage_runs` row;
2. work: the stage's own function, with no transaction open (it may call the object store, the
   parser or a model);
3. finish: one transaction that moves the document with a guarded update, stores the stage's
   artefacts, closes the stage run and enqueues the next stage. A failure instead records
   `retrying` or `dead` with the same guard.

When a guarded update changes no rows, the job re-reads the document: a newer generation means
it was superseded by a reprocess, a position already past the expected one means it is a
duplicate. Both end as logged successes that change nothing. Anything else is an error.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final
from uuid import UUID

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api.queue import JobInfo, PermanentError, RetryPolicy, enqueue
from intake_api.schema import artefacts, documents, stage_runs
from intake_api.tenancy import tenant_session

log = logging.getLogger(__name__)

# The transition table: the position each stage starts from and the positions it may end at.
TRANSITIONS: Final[Mapping[str, tuple[str, frozenset[str]]]] = {
    "parse": ("received", frozenset({"parsed"})),
    "extract": ("parsed", frozenset({"extracted"})),
    "validate": ("extracted", frozenset({"needs_review", "accepted"})),
    "deliver": ("accepted", frozenset({"delivered"})),
}
STAGE_AT: Final = {start: stage for stage, (start, _) in TRANSITIONS.items()}
# Stages built so far. A document whose next stage isn't built waits at its position; the sweeper
# and enqueue-on-success both stop there. Deliver joins in S6.
ACTIVE_STAGES: Final = frozenset({"parse", "extract", "validate"})
# Order along the pipeline, for "already past the expected position" (a duplicate job).
RANK: Final = {
    p: i
    for i, p in enumerate(
        [
            "received",
            "parsed",
            "extracted",
            "validated",
            "needs_review",
            "accepted",
            "rejected",
            "delivered",
        ]
    )
}


def next_stage(position: str) -> str | None:
    stage = STAGE_AT.get(position)
    return stage if stage in ACTIVE_STAGES else None


class Outcome(StrEnum):
    SUCCEEDED = "succeeded"
    SUPERSEDED = "superseded"
    DUPLICATE = "duplicate"
    SKIPPED = "skipped"  # the stage is dead: only a manual retry moves it
    # A newer run of the same job took over (this one stalled and was run again): this run
    # writes nothing. Delivery is at least once (`intake_api.queue`).
    FENCED = "fenced"


@dataclass(frozen=True)
class Document:
    id: UUID
    tenant_id: UUID
    generation: int
    position: str
    stage_status: str
    failed_stage: str | None
    filename: str
    content_type: str
    size_bytes: int
    sha256: str
    object_key: str
    is_public_sample: bool


@dataclass(frozen=True)
class NewArtefact:
    kind: str
    producer: str
    object_key: str
    sha256: str
    size_bytes: int
    page: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StageResult:
    position: str
    artefacts: list[NewArtefact] = field(default_factory=list)


@dataclass(frozen=True)
class StageJob:
    stage: str
    document: Document
    job: JobInfo
    run_attempt: int  # this stage's attempt for this generation, across jobs (stage_runs)
    run_id: UUID | None = None  # this attempt's `stage_runs` row, for records that cite it


StageWork = Callable[[StageJob], Awaitable[StageResult]]

_DOC_COLUMNS = [documents.c[f] for f in Document.__dataclass_fields__]


class StageStateError(PermanentError):
    """The document is in a state this job can't explain: a bug, never retried."""


@dataclass
class StageRunner:
    """Runs one stage's jobs. `sessions` must connect as that stage's own database role."""

    stage: str
    work: StageWork
    sessions: async_sessionmaker[AsyncSession]
    policy: RetryPolicy = field(default_factory=RetryPolicy)
    timeout_s: float = 300.0

    def __post_init__(self) -> None:
        if self.stage not in TRANSITIONS:
            raise ValueError(f"unknown stage {self.stage!r}")
        self.expects, self.allowed = TRANSITIONS[self.stage]

    async def __call__(
        self, job: JobInfo, tenant_id: UUID, document_id: UUID, generation: int
    ) -> None:
        await self.run(job, tenant_id, document_id, generation)

    async def run(
        self, job: JobInfo, tenant_id: UUID, document_id: UUID, generation: int
    ) -> Outcome:
        ctx = {"document_id": str(document_id), "stage": self.stage, "generation": generation}
        started = await self._start(job, tenant_id, document_id, generation)
        if isinstance(started, Outcome):
            log.info("stage job ends without work: %s", started, extra=ctx)
            return started
        stage_job, run_id = started
        try:
            async with asyncio.timeout(self.timeout_s):
                result = await self.work(stage_job)
            if result.position not in self.allowed:
                raise PermanentError(f"{self.stage} may not move a document to {result.position}")
            # A failure in the finishing transaction (a bad artefact, a missing grant) is
            # recorded like any other, or the document would stay `ok` with no live job and the
            # sweeper would restart its attempts forever (review 1.3, H2).
            outcome = await self._finish(stage_job, run_id, result)
        except Exception as exc:
            failed = await self._record_failure(stage_job, run_id, exc)
            if failed is not None:
                log.info("failed stage job was %s; nothing recorded", failed, extra=ctx)
                return failed
            raise
        log.info("stage job %s", outcome, extra=ctx)
        return outcome

    # -- step 1 ---------------------------------------------------------------------------

    async def _start(
        self, job: JobInfo, tenant_id: UUID, document_id: UUID, generation: int
    ) -> tuple[StageJob, UUID] | Outcome:
        async with tenant_session(self.sessions, tenant_id) as session, session.begin():
            # A run left `running` by a worker that stalled or died: the job came back
            # (stalled-job retry), so that attempt is over. Closed before the document is read:
            # if the old run is finishing right now, this waits for its fence lock, and the read
            # below then sees what it committed, so no work is redone for nothing.
            # Under RLS, another tenant's runs aren't visible: the update matches nothing.
            await session.execute(
                update(stage_runs)
                .where(
                    stage_runs.c.document_id == document_id,
                    stage_runs.c.generation == generation,
                    stage_runs.c.stage == self.stage,
                    stage_runs.c.outcome == "running",
                )
                .values(outcome="retrying", error_class="WorkerLost", finished_at=func.now())
            )
            row = (
                await session.execute(select(*_DOC_COLUMNS).where(documents.c.id == document_id))
            ).one_or_none()
            if row is None:
                # Wrong tenant for this document, or no tenant at all (ADR 0017): change nothing.
                raise PermanentError("document not visible under the job's tenant")
            doc = Document(**row._asdict())
            early = self._classify(doc, generation)
            if early is not None:
                return early
            if doc.stage_status == "dead":
                return Outcome.SKIPPED
            attempt = (
                await session.execute(
                    select(func.coalesce(func.max(stage_runs.c.attempt), 0) + 1).where(
                        stage_runs.c.document_id == document_id,
                        stage_runs.c.generation == generation,
                        stage_runs.c.stage == self.stage,
                    )
                )
            ).scalar_one()
            run_id = (
                await session.execute(
                    insert(stage_runs)
                    .values(
                        tenant_id=tenant_id,
                        document_id=document_id,
                        generation=generation,
                        stage=self.stage,
                        attempt=attempt,
                    )
                    .returning(stage_runs.c.id)
                )
            ).scalar_one()
        return StageJob(self.stage, doc, job, attempt, run_id), run_id

    def _classify(self, doc: Document, generation: int) -> Outcome | None:
        """None if the job applies to the document as it is; otherwise why it doesn't."""
        if doc.generation > generation:
            return Outcome.SUPERSEDED
        if doc.generation < generation:
            raise StageStateError(f"job generation {generation} is ahead of {doc.generation}")
        if doc.position == self.expects:
            return None
        if RANK[doc.position] > RANK[self.expects]:
            return Outcome.DUPLICATE
        raise StageStateError(f"{self.stage} job found the document at {doc.position}")

    # -- step 3 ---------------------------------------------------------------------------

    def _guard(self, doc: Document) -> list[Any]:
        return [
            documents.c.id == doc.id,
            documents.c.position == self.expects,
            documents.c.generation == doc.generation,
            documents.c.stage_status != "dead",
        ]

    async def _finish(self, job: StageJob, run_id: UUID, result: StageResult) -> Outcome:
        doc = job.document
        async with tenant_session(self.sessions, doc.tenant_id) as session, session.begin():
            if not await self._hold_run(session, run_id):
                return Outcome.FENCED
            moved = (
                await session.execute(
                    update(documents)
                    .where(*self._guard(doc))
                    .values(
                        position=result.position,
                        stage_status="ok",
                        failed_stage=None,
                        updated_at=func.now(),
                    )
                    .returning(documents.c.id)
                )
            ).one_or_none()
            if moved is not None:
                for artefact in result.artefacts:
                    await session.execute(
                        insert(artefacts).values(
                            tenant_id=doc.tenant_id,
                            document_id=doc.id,
                            generation=doc.generation,
                            kind=artefact.kind,
                            producer=artefact.producer,
                            page=artefact.page,
                            object_key=artefact.object_key,
                            sha256=artefact.sha256,
                            size_bytes=artefact.size_bytes,
                            metadata=artefact.metadata,
                        )
                    )
                await self._close_run(session, run_id, "succeeded")
                following = next_stage(result.position)
                if following is not None:
                    await enqueue(session, following, doc.id, doc.generation)
                return Outcome.SUCCEEDED
        # Nothing moved: the transaction above wrote nothing. Find out why.
        return await self._explain_no_change(job, run_id)

    async def _record_failure(
        self, job: StageJob, run_id: UUID, exc: BaseException
    ) -> Outcome | None:
        """Record `retrying` or `dead`. Returns an outcome, and swallows the error, only when the
        job turns out to be superseded or a duplicate."""
        doc = job.document
        retrying = self.job_will_retry(job, exc)
        status = "retrying" if retrying else "dead"
        error_class = type(exc).__name__
        async with tenant_session(self.sessions, doc.tenant_id) as session, session.begin():
            if not await self._hold_run(session, run_id):
                return Outcome.FENCED
            changed = (
                await session.execute(
                    update(documents)
                    .where(*self._guard(doc))
                    .values(stage_status=status, failed_stage=self.stage, updated_at=func.now())
                    .returning(documents.c.id)
                )
            ).one_or_none()
            if changed is not None:
                await self._close_run(session, run_id, status, error_class)
                log.warning(
                    "stage attempt failed: %s, %s",
                    error_class,
                    status,
                    extra={"document_id": str(doc.id), "stage": self.stage},
                )
                return None
        return await self._explain_no_change(job, run_id, error_class=error_class)

    def job_will_retry(self, job: StageJob, exc: BaseException) -> bool:
        return self.policy.will_retry(exc, job.job.attempt)

    async def _explain_no_change(
        self, job: StageJob, run_id: UUID, *, error_class: str | None = None
    ) -> Outcome:
        doc = job.document
        async with tenant_session(self.sessions, doc.tenant_id) as session, session.begin():
            row = (
                await session.execute(select(*_DOC_COLUMNS).where(documents.c.id == doc.id))
            ).one_or_none()
            if row is None:
                raise StageStateError("document vanished during the stage")
            now = Document(**row._asdict())
            outcome = self._classify(now, doc.generation)
            if outcome is None:
                # Same generation and position: only a dead stage (a concurrent manual change)
                # blocks the guard.
                if now.stage_status == "dead":
                    outcome = Outcome.SKIPPED
                else:
                    raise StageStateError("guarded update matched no row for no known reason")
            run_outcome = {Outcome.SUPERSEDED: "superseded", Outcome.SKIPPED: "dead"}
            await self._close_run(
                session, run_id, run_outcome.get(outcome, "duplicate"), error_class
            )
        return outcome

    async def _hold_run(self, session: AsyncSession, run_id: UUID) -> bool:
        """The fence: this run may write only while its stage run is still `running`. A newer
        run of the same job closes it first (`_start`), and the row lock taken here makes the
        two take turns."""
        held = (
            await session.execute(
                select(stage_runs.c.id)
                .where(stage_runs.c.id == run_id, stage_runs.c.outcome == "running")
                .with_for_update()
            )
        ).one_or_none()
        if held is None:
            log.warning("stage run already closed (a newer run took over); writing nothing")
        return held is not None

    async def _close_run(
        self, session: AsyncSession, run_id: UUID, outcome: str, error_class: str | None = None
    ) -> None:
        await session.execute(
            update(stage_runs)
            .where(stage_runs.c.id == run_id, stage_runs.c.outcome == "running")
            .values(outcome=outcome, error_class=error_class, finished_at=func.now())
        )


async def current_artefact(
    session: AsyncSession, document_id: UUID, kind: str, producer: str | None = None
) -> dict[str, Any] | None:
    """The document's newest artefact of a kind, whatever its generation: a re-extract at
    generation g+1 reads the parse output written at g (follow-up 5)."""
    query = (
        select(artefacts)
        .where(artefacts.c.document_id == document_id, artefacts.c.kind == kind)
        .order_by(artefacts.c.generation.desc(), artefacts.c.created_at.desc())
        .limit(1)
    )
    if producer is not None:
        query = query.where(artefacts.c.producer == producer)
    row = (await session.execute(query)).one_or_none()
    return None if row is None else dict(row._mapping)
