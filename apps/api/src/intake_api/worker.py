"""Worker processes: `intake-worker <stage>` runs one stage's queue as that stage's own database
role (ADR 0012 bulkheads, ADR 0017); `intake-worker maintenance` runs the periodic upkeep."""

import argparse
import asyncio
import logging
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

import procrastinate
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api import containment, logs, maintenance, observability, queue
from intake_api.blobstore import open_inventory, open_s3
from intake_api.db import create_engine
from intake_api.dbadmin import libpq_dsn
from intake_api.deliver import DeliverStage, WebhookSender, WebhookSettings, new_client
from intake_api.extract import ExtractStage, default_input_mode, spent_today
from intake_api.parse import ParserClient, ParseStage
from intake_api.providers import (
    ProviderRouter,
    SpendGuard,
    load_provider_settings,
    load_providers,
    spend_guard,
)
from intake_api.settings import Settings, load_settings
from intake_api.stages import Outcome, StageJob, StageRunner, StageWork
from intake_api.tenancy import session_factory
from intake_api.validate import ValidateStage

log = logging.getLogger(__name__)

# The database role (and object-store identity) each stage runs as.
STAGE_ROLES: Mapping[str, str] = {
    "parse": "parse_driver",
    "extract": "extract",
    "validate": "validate",
    "deliver": "deliver",
}


def _report_dead(exc: BaseException) -> None:
    # Looked up at call time, so a test that replaces `observability.capture_dead` sees it.
    observability.capture_dead(exc)


def _report_dead_export(exc: BaseException) -> None:
    """A push that ended without a retry (6.6, follow-up 961): no stage, so a task tag."""
    observability.capture_dead(exc, tags={"task": "export"})


@dataclass
class _FailureDecision:
    """What the runner decided for the failure it is recording in this job (`job_will_retry`):
    the exception and whether the queue retries it."""

    exc: BaseException | None = None
    retrying: bool = False


# One per job (`ReportingStageRunner.run`): the runner serves concurrent jobs, each its own task.
_DECISION: ContextVar[_FailureDecision | None] = ContextVar("intake_failure_decision", default=None)


class ReportingStageRunner(StageRunner):
    """The stage runner, reporting to Sentry (S7.1; a no-op while it is off): each job is a
    trace of its own, and a stage that goes dead is reported once, through the runner's public
    `on_dead` hook (called after the commit, only when this runner records the stage dead; not
    for a retry, nor a superseded, duplicate or fenced job; follow-up 151). A failure the queue
    will retry is not reported, so a stage with three attempts costs one event, not three, of
    the plan's 5,000 a month. The stalled-job handler and the sweeper report the stages they end
    dead themselves (`maintenance`); an operator's action is not reported.

    The job's span gets its outcome here (follow-up 235): the `Outcome` the runner returns, or,
    for a job that raised, `retrying` or `dead` as the runner recorded the failure (its
    `job_will_retry` decision, once the same exception comes back out of the run, so recorded),
    and `failed` (`stage_span`) for anything else that raised: an error before a stage run
    existed, or one while recording the failure, which the queue retries as it would any."""

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.on_dead is None:
            self.on_dead = _report_dead

    async def run(
        self, job: queue.JobInfo, tenant_id: UUID, document_id: UUID, generation: int
    ) -> Outcome:
        with observability.stage_span(self.stage, document_id, job.attempt):
            return await super().run(job, tenant_id, document_id, generation)

    async def _run(
        self, job: queue.JobInfo, tenant_id: UUID, document_id: UUID, generation: int
    ) -> Outcome:
        # Inside `run`'s log context, so the span also gets the job's and the run's IDs.
        decision = _FailureDecision()
        token = _DECISION.set(decision)
        try:
            outcome = await super()._run(job, tenant_id, document_id, generation)
        except BaseException as exc:
            if decision.exc is exc:
                observability.note_stage_outcome(
                    observability.RETRYING if decision.retrying else observability.DEAD
                )
            raise
        finally:
            _DECISION.reset(token)
        observability.note_stage_outcome(outcome)
        return outcome

    def job_will_retry(self, job: StageJob, exc: BaseException) -> bool:
        retrying = super().job_will_retry(job, exc)
        decision = _DECISION.get()
        if decision is not None:
            decision.exc, decision.retrying = exc, retrying
        return retrying


@asynccontextmanager
async def stage_work(
    stage: str,
    settings: Settings,
    sessions: async_sessionmaker[AsyncSession],
    policy: queue.RetryPolicy | None = None,
) -> AsyncIterator[StageWork]:
    """The work function of each built stage, with the clients it holds open. Stages join as they
    are built. `policy` is the runner's (deliver marks rows dead when the runner won't retry);
    without one, the stage's own (`queue.retry_policy`)."""
    if stage == "parse":
        async with open_s3(settings) as store:
            yield ParseStage(
                store, ParserClient(settings.parser_url, timeout_s=settings.parser_timeout_s)
            )
        return
    if stage == "extract" and settings.extract_mode == "rules":
        # The rules baseline: no provider keys are loaded and the router is empty, so even a
        # bug that reached the provider path could call nothing. The guard is never consulted.
        if settings.extract_provider is not None or settings.extract_thinking:
            raise SystemExit("INTAKE_EXTRACT_PROVIDER and _THINKING have no effect in rules mode")
        async with open_s3(settings) as store:
            yield ExtractStage(
                store,
                ProviderRouter([]),
                SpendGuard(
                    per_run_cap_usd=Decimal(0),
                    per_day_cap_usd=Decimal(0),
                    spent_today=spent_today(sessions),
                ),
                sessions,
                mode="rules",
                pipeline_version=settings.pipeline_version,
            )
        return
    if stage == "extract":
        # Model keys are loaded here only, from the extract service's own credentials.
        provider_settings = load_provider_settings("extract")
        providers = load_providers(provider_settings)
        if not providers:
            raise SystemExit("no model provider configured (INTAKE_OLLAMA_URL or a Gemini key)")
        names = {p.config.name for p in providers}
        if settings.extract_provider is not None and settings.extract_provider not in names:
            # A typo would otherwise send every document dead (review 1.5, L7).
            raise SystemExit(f"INTAKE_EXTRACT_PROVIDER names no configured provider: {names}")
        log.info(
            "extract input modes: %s (%s)",
            ", ".join(
                f"{p.config.name} {settings.extract_mode or default_input_mode(p.config.kind)}"
                for p in providers
            ),
            "INTAKE_EXTRACT_MODE" if settings.extract_mode else "each provider's default",
        )
        async with open_s3(settings) as store:
            extract = ExtractStage(
                store,
                ProviderRouter(providers),
                spend_guard(provider_settings, spent_today(sessions)),
                sessions,
                mode=settings.extract_mode,
                thinking=settings.extract_thinking,
                preferred_provider=settings.extract_provider,
                pipeline_version=settings.pipeline_version,
                # ADR 0015 §2.3: the provider pause, shared by every extract worker.
                pauses=containment.ProviderPauses(
                    sessions, pause_on_quota=settings.extract_pause_on_quota
                ),
                free_probes=settings.extract_free_probes,
            )
            try:
                yield extract
            finally:
                # A wake still running after the last job (follow-up 472), within its own bound;
                # a SIGKILL meanwhile cuts it short and the rest keep their schedule.
                await extract.settle()
        return
    if stage == "validate":
        # Read-only artefact keys: validate grounds each value in the parsed text (D36).
        async with open_s3(settings) as store:
            yield ValidateStage(store, sessions, ocr_tolerance=settings.validate_ocr_tolerance)
        return
    if stage == "deliver":
        # Webhook secrets are readable by the `deliver` role only (ADR 0018); no object store.
        webhooks = WebhookSettings()
        async with new_client(webhooks) as client:
            sender = WebhookSender(
                client,
                allow_loopback=webhooks.allow_loopback,
                loopback_ports=webhooks.allowed_loopback_ports,
            )
            # S6.5 (ADR 0025) and 6.6 (ADR 0026): the same stage, also writing the Google Sheets
            # row and the Drive output file of the accepted generation when the tenant has them
            # (`intake_api.connectors`).
            from intake_api.connectors import DeliverStageWithConnectors

            yield DeliverStageWithConnectors(sessions, sender, policy or queue.retry_policy(stage))
        return
    raise SystemExit(f"stage {stage!r} is not built yet")


def reported_task(
    task: str, run: Callable[[], Awaitable[object]]
) -> Callable[[], Awaitable[object]]:
    """A periodic maintenance task that reports an exception raised out of itself to Sentry
    (`capture_task_failure`, tag `task`; a no-op while it is off) and raises it again, so
    Procrastinate still logs the job failed and the next pass runs as before (follow-up 151).

    Reported once per failure streak in this process: the first failure is reported, the ones
    after it only once a pass has succeeded again. `sweep`, `stalled` and `queue_age` run every
    minute, so a persistent fault (a missing grant, a bug) would otherwise send up to 60 events
    an hour each and use up the process's hourly cap that dead-stage reports share. A report
    that itself fails is logged and the task's own error is raised, not the report's."""
    failing = False

    async def reported() -> object:
        nonlocal failing
        try:
            result = await run()
        except Exception as exc:
            if not failing:
                failing = True
                try:
                    observability.capture_task_failure(exc, task)
                except Exception as error:
                    log.warning("task-failure report failed (%s)", type(error).__name__)
            raise
        failing = False
        return result

    return reported


def register_exports(
    app: procrastinate.App,
    sessions: async_sessionmaker[AsyncSession],
    sender: WebhookSender,
    policy: queue.RetryPolicy,
) -> None:
    """6.6 (ADR 0026): pushes of a delivered document's output, on their own queue, with the
    deliver stage's sender, role and policy (`intake_api.exports`)."""
    from intake_api.exports import ExportJob

    export = ExportJob(sessions, sender, policy, on_dead=_report_dead_export)
    queue.register_export(app, export, policy)


def register_maintenance(
    app: procrastinate.App,
    sessions: async_sessionmaker[AsyncSession],
    policy: queue.RetryPolicy | None = None,
    inventory: maintenance.ObjectInventory | None = None,
    permit: maintenance.SweepPermit | None = None,
) -> None:
    """The maintenance worker's periodic tasks. The sweeper and the stalled-job handler cap each
    stage by its own policy (`queue.retry_policy`), as that stage's worker does; `policy`
    overrides that for every stage (tests). With an `inventory` (the maintenance keys' view of
    the object store), the orphan sweep too, in delete mode (follow-up 18, ADR 0013 amendment
    of 2026-12-27), its cursors kept in this process between passes; each pass deletes only
    under a `permit` its database matches (`maintenance.sweep_refusal`). An exception a task
    raises out of itself is reported once per failure streak, then raised again
    (`reported_task`, follow-up 151)."""

    def periodic(name: str, cron: str, run: Callable[[], Awaitable[object]]) -> None:
        queue.register_periodic(app, name, cron, reported_task(name, run))

    periodic(
        "sweep",
        "* * * * *",
        lambda: maintenance.sweep(
            sessions, max_attempts=None if policy is None else policy.max_attempts
        ),
    )
    periodic("stalled", "* * * * *", lambda: maintenance.handle_stalled(app, sessions, policy))
    periodic("cleanup", "17 * * * *", lambda: maintenance.cleanup(app))
    # ADR 0015 §2.3: alert on the age of each stage's oldest due job, not only on queue length;
    # then the IMAP, Sheets and Drive backlogs outside the job queue (follow-ups 197, 173, 257,
    # 961).
    periodic("queue_age", "* * * * *", lambda: maintenance.queue_age(sessions))
    # Follow-up 540: ended rate-limit counters (write, `imap:`, `read:`, `cb:`), migration 0031.
    periodic(
        "rate_limits",
        maintenance.RATE_LIMIT_CRON,
        lambda: maintenance.prune_rate_limits(sessions),
    )
    # Follow-up 174: every tenant's queued Drive revokes past the deadline each disconnect
    # stored on its row (migration 0034); no Drive setting is read here.
    periodic(
        "drive_revokes",
        maintenance.DRIVE_REVOKE_EXPIRY_CRON,
        lambda: maintenance.expire_drive_revokes(sessions),
    )
    # Follow-up 168: finished Sheets revokes past their keep window, migration 0034.
    periodic(
        "sheets_revokes",
        maintenance.SHEETS_REVOKE_PRUNE_CRON,
        lambda: maintenance.prune_sheets_revokes(sessions),
    )
    if inventory is not None:
        cursors = maintenance.OrphanCursors()
        periodic(
            "orphans",
            maintenance.ORPHAN_SWEEP_CRON,
            lambda: maintenance.sweep_orphan_buckets(sessions, inventory, cursors, permit),
        )


def orphan_sweep_off(settings: Settings) -> str | None:
    """Why the maintenance worker doesn't schedule the orphan sweep at all, or None if it does
    (each pass still checks the database, `maintenance.sweep_refusal`)."""
    if settings.orphan_sweep == "off":
        return "INTAKE_ORPHAN_SWEEP is off"
    if settings.s3_access_key_id is None or settings.s3_secret_access_key is None:
        # Keys from `intake-dev credentials` (ADR 0013 amendment of 2026-12-27).
        return "the maintenance service has no object-store keys"
    return None


async def run(name: str, concurrency: int) -> None:
    role = STAGE_ROLES.get(name, "maintenance")
    settings = load_settings(role)
    logs.configure(logging.INFO, settings.log_format)
    observability.init("worker", queue=name)
    engine = create_engine(settings.database_url)
    sessions = session_factory(engine)
    app = queue.create_app(libpq_dsn(settings.database_url), pool_max=concurrency + 2)
    queues = [name]
    async with AsyncExitStack() as stack:
        stack.push_async_callback(engine.dispose)
        if name == "maintenance":
            inventory = None
            off = orphan_sweep_off(settings)
            if off is not None:
                log.warning("orphan sweep off: %s", off)
            else:
                inventory = await stack.enter_async_context(open_inventory(settings))
            register_maintenance(
                app,
                sessions,
                inventory=inventory,
                permit=maintenance.SweepPermit.from_settings(settings),
            )
        if name != "maintenance":
            # The stage's own attempts and backoff (ADR 0015 amendment 2026-12-27): the same
            # numbers the sweeper and the stalled-job handler cap this stage by.
            policy = queue.retry_policy(name)
            work = await stack.enter_async_context(stage_work(name, settings, sessions, policy))
            runner = ReportingStageRunner(name, work, sessions, policy)
            # One policy for the handler's retrying/dead decision and the queue's retry (L6).
            queue.register_stage(app, name, runner, runner.policy)
            if name == "deliver" and isinstance(work, DeliverStage):
                register_exports(app, sessions, work.sender, policy)
                queues.append(queue.EXPORT_QUEUE)
        log.info("worker starting", extra={"queue": name, "role": role})
        await queue.run_worker(app, queues, concurrency=concurrency)


# `intake-worker drive` (S6.2, ADR 0024 P4; follow-up 146): the Google Drive poller. It is the
# API service's own process, as the `api` role with the API's object-store keys and OAuth client
# file (`load_settings("api")`), not a Procrastinate queue: the connection rows are its schedule,
# lease and dead letter. `--once` runs one round and exits.
DRIVE_COMMAND = "drive"

# `intake-worker sheets` (S6.5, ADR 0025): the Google Sheets exporter. It is the deliver
# service's own process, as the `deliver` role with the deliver service's credentials folder
# (its OAuth client file; the refresh tokens are readable by `deliver` only). Like the Drive
# poller, its target rows are its schedule, lease and dead letter. `--once` runs one round.
SHEETS_COMMAND = "sheets"

# `intake-worker imap` (S6.3, ADR 0022 amendment): the IMAP mailbox poller. Like the Drive
# poller it is the API service's own process (the `api` role, the API's object-store keys); the
# mailbox config and passwords come from its own folder (`INTAKE_IMAP_CONFIG_DIR`), which the
# API itself never mounts. The mailbox rows are its cursor, lease and dead letter.
IMAP_COMMAND = "imap"


def main() -> None:
    parser = argparse.ArgumentParser(prog="intake-worker")
    parser.add_argument(
        "queue",
        choices=[*STAGE_ROLES, "maintenance", DRIVE_COMMAND, SHEETS_COMMAND, IMAP_COMMAND],
    )
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument(
        "--once", action="store_true", help="drive, sheets, imap: one round, then exit"
    )
    args = parser.parse_args()
    # psycopg's async mode can't run on Windows' default ProactorEventLoop.
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    if args.queue == DRIVE_COMMAND:
        from intake_api.drive import run_poller

        raise SystemExit(asyncio.run(run_poller(once=args.once), loop_factory=loop_factory))
    if args.queue == SHEETS_COMMAND:
        from intake_api.sheets import run_exporter

        raise SystemExit(asyncio.run(run_exporter(once=args.once), loop_factory=loop_factory))
    if args.queue == IMAP_COMMAND:
        from intake_api.imap import run_poller as run_imap_poller

        raise SystemExit(asyncio.run(run_imap_poller(once=args.once), loop_factory=loop_factory))
    asyncio.run(run(args.queue, args.concurrency), loop_factory=loop_factory)
