"""The document state machine and the stage runner (ADR 0012, ADR 0015).

A stage job runs in three steps, and never holds a transaction across its work:
1. start: read the document under the job's tenant, decide whether the job still applies, and
   record a `stage_runs` row;
2. work: the stage's own function, with no transaction open (it may call the object store, the
   parser or a model);
3. finish: one transaction that moves the document with a guarded update, stores the stage's
   artefacts, closes the stage run and enqueues the next stage. A failure instead records
   `retrying` or `dead` with the same guard. Work that raises `Deferred` (a spend cap, a
   provider quota) instead closes the run as `deferred`, sets the document `waiting` and
   schedules the same job for later. Deferred runs are not attempts: a stage's attempt count
   (`StageJob.run_attempt`) is its stage runs for the generation, deferred ones left out, since
   the stage last went dead (`attempts_used`): an operator's retry of a dead stage gives it a
   full set of attempts again, with queue retries and backoff, whatever its history.

When a guarded update changes no rows, the job re-reads the document: a newer generation means
it was superseded by a reprocess, a position already past the expected one means it is a
duplicate. Both end as logged successes that change nothing. Anything else is an error.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Final
from uuid import UUID

from sqlalchemy import Interval, ScalarSelect, func, insert, select, type_coerce, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api import logs
from intake_api.queue import (
    MAX_DEFERRED_WAIT,
    DeferralLimitReached,
    Deferred,
    JobInfo,
    PermanentError,
    RetryPolicy,
    enqueue,
    held_at_parsed,
    mark_retry,
)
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
# and enqueue-on-success both stop there. Deliver joined in 6.1 (ADR 0018).
ACTIVE_STAGES: Final = frozenset({"parse", "extract", "validate", "deliver"})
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
    # The stage is dead (only a manual retry moves it), or the job is an extract of a document
    # held at `parsed` (follow-up 471): no run is recorded and no work is done.
    SKIPPED = "skipped"
    # A newer run of the same job took over (this one stalled and was run again): this run
    # writes nothing. Delivery is at least once (`intake_api.queue`).
    FENCED = "fenced"
    # The work raised `Deferred`: the document waits and the same job is scheduled for later.
    DEFERRED = "deferred"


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
    # This stage's attempt for this generation, across jobs: its stage runs so far, deferred ones
    # left out, plus this one, counted from its last dead run (`attempts_used`). Retry decisions
    # use it, so a new job never resets the count; only a manual retry of a dead stage does.
    run_attempt: int
    run_id: UUID | None = None  # this attempt's `stage_runs` row, for records that cite it


StageWork = Callable[[StageJob], Awaitable[StageResult]]

_DOC_COLUMNS = [documents.c[f] for f in Document.__dataclass_fields__]


class StageStateError(PermanentError):
    """The document is in a state this job can't explain: a bug, never retried."""


# The clock a deferral is recorded by: given the recording transaction's session, its time.
Clock = Callable[[AsyncSession], Awaitable[datetime]]


async def database_now(session: AsyncSession) -> datetime:
    """The database's clock: the transaction's `now()`, the value `func.now()` writes in the
    same transaction."""
    value: datetime = (await session.execute(select(func.now()))).scalar_one()
    return value


def deferral_streak_start(
    document_id: Any, generation: Any, stage: Any, *, exclude_run: UUID | None = None
) -> ScalarSelect[Any]:
    """When the stage's current streak of deferrals began: the start of the first deferred run
    after its last other run of this generation (`exclude_run`, the run asking, left out); NULL
    when there is none. The deferral limit (`StageRunner.max_wait`) counts from it, and the
    result read shows it (follow-up 58). The arguments may be values or the outer query's
    columns (a correlated subquery).

    The inner "last other run" query matches the streak row's own columns, not the arguments:
    SQLAlchemy correlates a subquery only to the select directly around it, so outer columns
    there would add the outer table to the inner FROM and take every document's runs."""
    streak = stage_runs.alias("streak")
    other = stage_runs.alias("other")
    others = [
        other.c.document_id == streak.c.document_id,
        other.c.generation == streak.c.generation,
        other.c.stage == streak.c.stage,
        other.c.outcome != "deferred",
    ]
    if exclude_run is not None:
        others.append(other.c.id != exclude_run)
    last_other = select(func.coalesce(func.max(other.c.attempt), 0)).where(*others)
    return (
        select(func.min(streak.c.started_at))
        .where(
            streak.c.document_id == document_id,
            streak.c.generation == generation,
            streak.c.stage == stage,
            streak.c.outcome == "deferred",
            streak.c.attempt > last_other.scalar_subquery(),
        )
        .scalar_subquery()
    )


@dataclass
class StageRunner:
    """Runs one stage's jobs. `sessions` must connect as that stage's own database role."""

    stage: str
    work: StageWork
    sessions: async_sessionmaker[AsyncSession]
    policy: RetryPolicy = field(default_factory=RetryPolicy)
    timeout_s: float = 300.0
    # How long the stage may keep deferring before it goes dead (`queue.MAX_DEFERRED_WAIT`).
    max_wait: timedelta = MAX_DEFERRED_WAIT
    # Called once, after the commit, when this runner records the stage dead: not for a retry,
    # nor for a superseded, duplicate or fenced job (follow-up 151; the worker reports it to
    # Sentry). A hook that raises is logged and never changes the job's outcome.
    on_dead: Callable[[BaseException], None] | None = field(default=None, compare=False, repr=False)
    # The clock a deferral is scheduled and stamped by (follow-up 59): the database's, the clock
    # the API's `resumes_after` reads through the run's `finished_at`. Tests inject another.
    clock: Clock = field(default=database_now, compare=False, repr=False)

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
        # The one place a job starts: every line logged during it carries these (S7.2).
        with logs.bound(
            tenant_id=tenant_id, document_id=document_id, stage=self.stage, job_id=job.job_id
        ):
            return await self._run(job, tenant_id, document_id, generation)

    async def _run(
        self, job: JobInfo, tenant_id: UUID, document_id: UUID, generation: int
    ) -> Outcome:
        ctx = {"document_id": str(document_id), "stage": self.stage, "generation": generation}
        started = await self._start(job, tenant_id, document_id, generation)
        if isinstance(started, Outcome):
            log.info("stage job ends without work: %s", started, extra=ctx)
            return started
        stage_job, run_id = started
        logs.bind(run_id=run_id)
        try:
            try:
                async with asyncio.timeout(self.timeout_s):
                    result = await self.work(stage_job)
            except Deferred as deferred:
                # Not a failure; the current job ends succeeded and a new one waits for `until`.
                outcome = await self._defer(stage_job, run_id, deferred)
            else:
                if result.position not in self.allowed:
                    raise PermanentError(
                        f"{self.stage} may not move a document to {result.position}"
                    )
                # A failure in the finishing transaction (a bad artefact, a missing grant) is
                # recorded like any other, or the document would stay `ok` with no live job and
                # the sweeper would restart its attempts forever (review 1.3, H2).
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
            if self.stage == "extract" and await held_at_parsed(session, doc.id):
                return await self._refuse_held(session, doc)
            if doc.stage_status == "waiting":
                # A deferred job's time has come (or the sweeper requeued it): the stage runs
                # again, so the document is no longer waiting.
                await session.execute(
                    update(documents)
                    .where(*self._guard(doc), documents.c.stage_status == "waiting")
                    .values(stage_status="ok", failed_stage=None, updated_at=func.now())
                )
                doc = replace(doc, stage_status="ok", failed_stage=None)
            # `attempt` numbers the rows; `counted` is the stage's attempt, deferrals left out,
            # counted from the stage's last dead run (`attempts_used`).
            attempt = (
                await session.execute(
                    select(func.coalesce(func.max(stage_runs.c.attempt), 0) + 1).where(
                        stage_runs.c.document_id == document_id,
                        stage_runs.c.generation == generation,
                        stage_runs.c.stage == self.stage,
                    )
                )
            ).scalar_one()
            counted = await attempts_used(session, document_id, generation, self.stage) + 1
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
        return StageJob(self.stage, doc, job, counted, run_id), run_id

    async def _refuse_held(self, session: AsyncSession, doc: Document) -> Outcome:
        """An extract job for a document held at `parsed` (follow-ups 64, 471): refused at run
        time, before any stage run, input read or model call. Only a job queued before the hold
        gets here (0028 and 0029 cancel those still `todo`, and `intake_enqueue_stage` refuses
        new ones); one already `doing` while a migration ran, or a deferral's job scheduled
        before it, is the reachable case. A document left `waiting` or `retrying` by such a job
        goes back to `ok` at `parsed`, the state a held document is in after its parse (as
        `_defer` does for a held document): no job is coming for it, and the sweeper skips held
        documents at `parsed`. `intake-import --reparse --extract` is the way on."""
        if doc.stage_status != "ok":
            await session.execute(
                update(documents)
                .where(*self._guard(doc), documents.c.stage_status.in_(("waiting", "retrying")))
                .values(stage_status="ok", failed_stage=None, updated_at=func.now())
            )
        log.warning(
            "extract refused: the document is held at parsed; no model call",
            extra={"document_id": str(doc.id), "stage": self.stage},
        )
        return Outcome.SKIPPED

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
        # The queue follows this decision, not its own per-job count (follow-up 52).
        mark_retry(exc, retry=retrying)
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
        if changed is None:
            return await self._explain_no_change(job, run_id, error_class=error_class)
        if not retrying:
            self._report_dead(exc)
        return None

    def _report_dead(self, exc: BaseException) -> None:
        if self.on_dead is None:
            return
        try:
            self.on_dead(exc)
        except Exception as error:
            log.warning("dead-stage hook failed (%s)", type(error).__name__)

    def job_will_retry(self, job: StageJob, exc: BaseException) -> bool:
        # The stage's attempts are counted in stage runs, across jobs: a deferral's new job
        # starts again at Procrastinate attempt 1 and must not get a fresh set of attempts.
        # Procrastinate's own count is never higher for the same job, so the queue always
        # retries when this says `retrying`; when this says `dead`, `mark_retry` stops the
        # queue's own retry (follow-up 52), which would only find a dead stage and end SKIPPED.
        return self.policy.will_retry(exc, max(job.job.attempt, job.run_attempt))

    async def _defer(self, job: StageJob, run_id: UUID, deferred: Deferred) -> Outcome:
        """Record `waiting` and schedule the same job at `deferred.until`, with the same guard
        and fence as a failure. The new job can be created while this one runs: the queueing
        lock only covers jobs still waiting. If one is already waiting, that one runs.

        A stage that has already waited `max_wait` raises `DeferralLimitReached` instead,
        before anything is written: the runner records it as a permanent failure (dead).

        An extract of a document held at `parsed` (follow-ups 64, 431) is not re-queued:
        `enqueue` would queue nothing for it, and `waiting` with no job is a wait the sweeper
        never ends (it skips held documents at `parsed`). The document goes back to `ok` at
        `parsed`, the state a held document is in after its parse, and the run closes
        `deferred`; `intake-import --reparse --extract` is the way on. Since follow-up 471 the
        runner refuses a held document's extract at its start (`_refuse_held`), so this is a
        second line only: a hold is set only with a new generation (`intake-import --reparse`),
        which the guard then refuses as superseded."""
        doc = job.document
        async with tenant_session(self.sessions, doc.tenant_id) as session, session.begin():
            if not await self._hold_run(session, run_id):
                return Outcome.FENCED
            held = self.stage == "extract" and await held_at_parsed(session, doc.id)
            waited = None if held else await self._waited(session, doc, run_id)
            if waited is not None and waited >= self.max_wait:
                raise DeferralLimitReached(
                    f"still deferred ({deferred.reason}) after waiting {waited}"
                )
            status, failed_stage = ("ok", None) if held else ("waiting", self.stage)
            changed = (
                await session.execute(
                    update(documents)
                    .where(*self._guard(doc))
                    .values(stage_status=status, failed_stage=failed_stage, updated_at=func.now())
                    .returning(documents.c.id)
                )
            ).one_or_none()
            if changed is not None:
                # One clock for the schedule and what the API shows (follow-ups 59, 770): the
                # database's. A midnight deferral counts from this run's `started_at`, which is
                # never after the refusal, so a run refused just before midnight and recorded
                # just after it is not scheduled a day late; one that started before midnight
                # and was refused after it runs at once and defers again. `resumes_after`
                # reads the same `started_at`.
                recorded_at = await self.clock(session)
                until = deferred.until_on(await self._run_started_at(session, run_id))
                await self._close_run(
                    session, run_id, "deferred", deferred.reason, finished_at=recorded_at
                )
                ctx = {"document_id": str(doc.id), "stage": self.stage}
                if held:
                    log.warning(
                        "stage deferred (%s) but not re-queued: the document is held at parsed",
                        deferred.reason,
                        extra=ctx,
                    )
                    return Outcome.DEFERRED
                await enqueue(session, self.stage, doc.id, doc.generation, at=until)
                log.warning(
                    "stage deferred until %s: %s",
                    until.isoformat(),
                    deferred.reason,
                    extra=ctx,
                )
                return Outcome.DEFERRED
        return await self._explain_no_change(job, run_id, error_class=deferred.reason)

    async def _run_started_at(self, session: AsyncSession, run_id: UUID) -> datetime:
        started: datetime = (
            await session.execute(select(stage_runs.c.started_at).where(stage_runs.c.id == run_id))
        ).scalar_one()
        return started

    async def _waited(self, session: AsyncSession, doc: Document, run_id: UUID) -> timedelta | None:
        """How long this stage has been deferring, by the database clock: from the start of the
        first deferred run after its last other closed run (this generation) to now. None if
        this is the first deferral of the streak. A failed attempt in between ends the streak;
        attempts bound those."""
        start = deferral_streak_start(doc.id, doc.generation, self.stage, exclude_run=run_id)
        waited: timedelta | None = (
            await session.execute(select(type_coerce(func.now() - start, Interval)))
        ).scalar_one()
        return waited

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
        two take turns.

        A closed run was closed either by someone else (a newer run of the job in `_start`, or
        the sweeper: both write `WorkerLost`) or by this run itself, when its finishing commit
        went through but the reply was lost and the error came back here (follow-up 80). The
        log says which."""
        row = (
            await session.execute(
                select(stage_runs.c.outcome, stage_runs.c.error_class)
                .where(stage_runs.c.id == run_id)
                .with_for_update()
            )
        ).one_or_none()
        if row is not None and row.outcome == "running":
            return True
        ctx = {"stage": self.stage, "stage_run_id": str(run_id)}
        if row is None:
            log.warning("stage run not found; writing nothing", extra=ctx)
        elif row.error_class == "WorkerLost":
            log.warning(
                "stage run already closed by another run (a newer run or the sweeper took over);"
                " writing nothing",
                extra=ctx,
            )
        else:
            log.warning(
                "stage run already closed by its own earlier commit (outcome %s; the reply was"
                " lost); writing nothing",
                row.outcome,
                extra=ctx,
            )
        return False

    async def _close_run(
        self,
        session: AsyncSession,
        run_id: UUID,
        outcome: str,
        error_class: str | None = None,
        *,
        finished_at: datetime | None = None,
    ) -> None:
        await session.execute(
            update(stage_runs)
            .where(stage_runs.c.id == run_id, stage_runs.c.outcome == "running")
            .values(
                outcome=outcome,
                error_class=error_class,
                finished_at=func.now() if finished_at is None else finished_at,
            )
        )


async def attempts_used(
    session: AsyncSession, document_id: UUID, generation: int, stage: str
) -> int:
    """The attempts a stage has used at a generation: its stage runs, deferred ones left out,
    after its last run closed `dead`. Only a manual retry runs a dead stage again (ADR 0012), so
    the count starts again there: without the reset, the retried stage's first attempt would be
    attempt 6 of 5 and its first transient failure final (no queue retry, deliveries buried).
    The paths that mark a stage dead leave a `dead` run: the runner's own failure, the
    stalled-job handler and the sweeper (`maintenance._close_run_dead`: the last attempt closed
    `dead`, or a `SweptDead` marker run after a stale finished one; follow-up 140)."""
    same = [
        stage_runs.c.document_id == document_id,
        stage_runs.c.generation == generation,
        stage_runs.c.stage == stage,
    ]
    dead = stage_runs.alias("dead_run")
    last_dead = (
        select(func.coalesce(func.max(dead.c.attempt), 0))
        .where(
            dead.c.document_id == document_id,
            dead.c.generation == generation,
            dead.c.stage == stage,
            dead.c.outcome == "dead",
        )
        .scalar_subquery()
    )
    used: int = (
        await session.execute(
            select(func.count()).where(
                *same, stage_runs.c.outcome != "deferred", stage_runs.c.attempt > last_dead
            )
        )
    ).scalar_one()
    return used


async def current_artefact(
    session: AsyncSession,
    document_id: UUID,
    kind: str,
    producer: str | None = None,
    *,
    at_most_generation: int | None = None,
) -> dict[str, Any] | None:
    """The document's newest artefact of a kind, whatever its generation: a re-extract at
    generation g+1 reads the parse output written at g (follow-up 5). Extract reads its parsed
    text this way; with `at_most_generation`, the same rule for a generation that may not be
    the newest: the newest parse at or below g; for a generation that was extracted, the one it
    was extracted from, since a parse lands only at its own generation under the stage guard (the
    page-image and layout routes, follow-up 920). While a full reparse at g runs, or after it
    died at parse, it is g-1's."""
    query = (
        select(artefacts)
        .where(artefacts.c.document_id == document_id, artefacts.c.kind == kind)
        .order_by(artefacts.c.generation.desc(), artefacts.c.created_at.desc())
        .limit(1)
    )
    if producer is not None:
        query = query.where(artefacts.c.producer == producer)
    if at_most_generation is not None:
        query = query.where(artefacts.c.generation <= at_most_generation)
    row = (await session.execute(query)).one_or_none()
    return None if row is None else dict(row._mapping)


def same_parse(parsed: Mapping[str, Any], kind: str | tuple[str, ...]) -> Any:
    """The artefacts of `kind` that the parse which stored the parsed text `parsed` stored with
    it: the same document, generation and producer (one parse stage run writes them together,
    `parse.py`). Unordered: validate takes the newest layout, the page-image route the newest
    row per page."""
    kinds = (kind,) if isinstance(kind, str) else kind
    return select(artefacts).where(
        artefacts.c.document_id == parsed["document_id"],
        artefacts.c.generation == parsed["generation"],
        artefacts.c.producer == parsed["producer"],
        artefacts.c.kind.in_(kinds),
    )
