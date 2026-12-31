"""Runs and logs (S4.6): read-only views of the pipeline's own records for the dashboard.

- `GET /runs/stages`: the tenant's stage runs, newest first, in keyset pages, filtered by stage
  and outcome. Each row carries its duration when the run finished.
- `GET /runs/summary`: over a window of hours, stage runs counted by stage and outcome, and
  per stage the p50 and p95 duration of its succeeded runs; model calls per provider and model
  with token, cost and latency totals. Every figure is computed by Postgres from the rows in
  the window (`percentile_cont`), with the number of rows behind it, so a percentile of three
  runs reads as such. It also carries `providers`: each model provider whose pause no success
  has cleared yet (`containment.ProviderState`: state, the pause's end, an error class; ADR
  0015, follow-up 105). Provider health is global, not the tenant's, and holds no tenant data.
- `GET /runs/models`: the tenant's extraction runs (model calls), newest first, in keyset
  pages: what `extraction_runs` records, without the model's output (document data).

Everything is read in a tenant session as the `api` role: RLS (ADR 0017) decides what exists,
and the public-samples rows stay hidden from the API (migration 0009). Eval results are not
here: they are run records in the repository (docs/runs/), not database rows, so the web app
shows its accuracy panel empty until an eval writes its results somewhere the API reads.
"""

import base64
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel
from sqlalchemy import ColumnElement, Float, Select, cast, extract, func, select, tuple_
from sqlalchemy.exc import DBAPIError

from intake_api.containment import ProviderState, provider_states
from intake_api.documents import Tenant, _db_error, _parse_cursor
from intake_api.schema import documents, extraction_runs, stage_runs
from intake_api.tenancy import tenant_session

router = APIRouter(prefix="/runs", tags=["runs"])

StageName = Literal["parse", "extract", "validate", "deliver"]
# migration 0004: stage_runs_outcome_check.
StageOutcome = Literal[
    "running", "succeeded", "retrying", "dead", "superseded", "duplicate", "deferred"
]
# migration 0003: extraction_runs outcome check.
ModelOutcome = Literal["valid", "invalid", "error", "refused"]

# The longest summary window: 90 days.
MAX_WINDOW_HOURS = 24 * 90

_RESPONSES: dict[int | str, dict[str, Any]] = {
    422: {"description": "Invalid filter or cursor"},
    503: {"description": "Database unavailable"},
}


def _encode_cursor(at: datetime, row_id: UUID) -> str:
    # The same shape as documents.py `_cursor`, so `_parse_cursor` reads it.
    raw = f"{at.isoformat()}_{row_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _duration_ms() -> ColumnElement[float]:
    return cast(extract("epoch", stage_runs.c.finished_at - stage_runs.c.started_at), Float) * 1000


# -- stage runs ---------------------------------------------------------------------------


class StageRunOut(BaseModel):
    id: UUID
    document_id: UUID
    # Untrusted document data: render as text only.
    filename: str
    generation: int
    stage: str
    attempt: int
    outcome: str
    error_class: str | None
    started_at: datetime
    finished_at: datetime | None
    # Null while the run hasn't finished.
    duration_ms: float | None


class StageRunPage(BaseModel):
    items: list[StageRunOut]
    # Opaque cursor: pass as `before` for the next page; null on the last page.
    next_before: str | None


@router.get("/stages", responses=_RESPONSES)
async def list_stage_runs(
    request: Request,
    tenant_id: Tenant,
    stage: StageName | None = None,
    outcome: StageOutcome | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: Annotated[str | None, Query(description="next_before from the last page")] = None,
    document_id: Annotated[UUID | None, Query(description="one document's runs only")] = None,
) -> StageRunPage:
    """Newest first. With `document_id`, that document's timeline across its generations (6.6:
    the MCP server's `get_document`), served by `stage_runs_document` (migration 0001)."""
    query = (
        select(
            stage_runs.c.id,
            stage_runs.c.document_id,
            documents.c.filename,
            stage_runs.c.generation,
            stage_runs.c.stage,
            stage_runs.c.attempt,
            stage_runs.c.outcome,
            stage_runs.c.error_class,
            stage_runs.c.started_at,
            stage_runs.c.finished_at,
            _duration_ms().label("duration_ms"),
        )
        .select_from(
            stage_runs.join(
                documents,
                (documents.c.tenant_id == stage_runs.c.tenant_id)
                & (documents.c.id == stage_runs.c.document_id),
            )
        )
        .order_by(stage_runs.c.started_at.desc(), stage_runs.c.id.desc())
        .limit(limit + 1)
    )
    if stage is not None:
        query = query.where(stage_runs.c.stage == stage)
    if outcome is not None:
        query = query.where(stage_runs.c.outcome == outcome)
    if document_id is not None:
        query = query.where(stage_runs.c.document_id == document_id)
    if before is not None:
        at, row_id = _parse_cursor(before)
        query = query.where(tuple_(stage_runs.c.started_at, stage_runs.c.id) < (at, row_id))
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            rows = (await session.execute(query)).all()
    except DBAPIError as exc:
        raise _db_error(exc, "stage runs") from exc
    items = [StageRunOut.model_validate(r._asdict()) for r in rows[:limit]]
    last = items[-1] if len(rows) > limit else None
    return StageRunPage(
        items=items, next_before=_encode_cursor(last.started_at, last.id) if last else None
    )


# -- summary ------------------------------------------------------------------------------


class OutcomeCount(BaseModel):
    stage: str
    outcome: str
    count: int


class StageDuration(BaseModel):
    stage: str
    # How many succeeded, finished runs in the window the percentiles are computed from.
    runs: int
    p50_ms: float
    p95_ms: float


class ModelTotals(BaseModel):
    provider: str
    model_requested: str
    calls: int
    valid: int
    # Sums over the calls that recorded them; null when none did.
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: Decimal
    # Over the calls that recorded a latency (`latency_runs` of them); null when none did.
    latency_runs: int
    p50_latency_ms: float | None
    p95_latency_ms: float | None


class RunSummary(BaseModel):
    window_hours: int
    # The window, by the database clock: runs that started (or calls recorded) in it.
    window_start: datetime
    window_end: datetime
    counts: list[OutcomeCount]
    durations: list[StageDuration]
    models: list[ModelTotals]
    # Now, not over the window: providers paused, being probed, or whose pause has ended with
    # no probe yet (the next call probes). [] when every provider is healthy.
    providers: list[ProviderState]


def _percentile(fraction: float, expr: ColumnElement[Any]) -> ColumnElement[Any]:
    return func.percentile_cont(fraction).within_group(expr)


@router.get("/summary", responses=_RESPONSES)
async def summary(
    request: Request,
    tenant_id: Tenant,
    hours: Annotated[int, Query(ge=1, le=MAX_WINDOW_HOURS)] = 24,
) -> RunSummary:
    window = timedelta(hours=hours)
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            # One `now()` for the whole transaction: every query sees the same window.
            end = (await session.execute(select(func.now()))).scalar_one()
            start = end - window
            counts = (
                await session.execute(
                    select(stage_runs.c.stage, stage_runs.c.outcome, func.count().label("count"))
                    .where(stage_runs.c.started_at >= start)
                    .group_by(stage_runs.c.stage, stage_runs.c.outcome)
                    .order_by(stage_runs.c.stage, stage_runs.c.outcome)
                )
            ).all()
            duration = _duration_ms()
            durations = (
                await session.execute(
                    select(
                        stage_runs.c.stage,
                        func.count().label("runs"),
                        _percentile(0.5, duration).label("p50_ms"),
                        _percentile(0.95, duration).label("p95_ms"),
                    )
                    .where(
                        stage_runs.c.started_at >= start,
                        stage_runs.c.outcome == "succeeded",
                        stage_runs.c.finished_at.is_not(None),
                    )
                    .group_by(stage_runs.c.stage)
                    .order_by(stage_runs.c.stage)
                )
            ).all()
            models = (await session.execute(_model_totals(start))).all()
            providers = await provider_states(session)
    except DBAPIError as exc:
        raise _db_error(exc, "run summary") from exc
    return RunSummary(
        window_hours=hours,
        window_start=start,
        window_end=end,
        counts=[OutcomeCount.model_validate(r._asdict()) for r in counts],
        durations=[StageDuration.model_validate(r._asdict()) for r in durations],
        models=[ModelTotals.model_validate(r._asdict()) for r in models],
        providers=providers,
    )


def _model_totals(start: datetime) -> Select[*tuple[Any, ...]]:
    er = extraction_runs.c
    return (
        select(
            er.provider,
            er.model_requested,
            func.count().label("calls"),
            func.count().filter(er.outcome == "valid").label("valid"),
            func.sum(er.input_tokens).label("input_tokens"),
            func.sum(er.output_tokens).label("output_tokens"),
            func.coalesce(func.sum(er.cost_usd), 0).label("cost_usd"),
            func.count(er.latency_ms).label("latency_runs"),
            _percentile(0.5, cast(er.latency_ms, Float)).label("p50_latency_ms"),
            _percentile(0.95, cast(er.latency_ms, Float)).label("p95_latency_ms"),
        )
        .where(er.created_at >= start)
        .group_by(er.provider, er.model_requested)
        .order_by(er.provider, er.model_requested)
    )


# -- model calls --------------------------------------------------------------------------


class ModelCallOut(BaseModel):
    id: UUID
    document_id: UUID
    generation: int
    stage_run_id: UUID | None
    provider: str
    model_requested: str
    model_served: str | None
    model_digest: str | None
    input_mode: str
    thinking: bool
    prompt_hash: str
    schema_version: str
    pipeline_version: str
    max_output_tokens: int | None
    finish_reason: str | None
    input_truncated: bool
    outcome: str
    repair_attempts: int
    error_class: str | None
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int | None
    cost_usd: Decimal
    created_at: datetime


class ModelCallPage(BaseModel):
    items: list[ModelCallOut]
    next_before: str | None


# The model's output is document data, not a run property: it is never listed here.
_MODEL_COLUMNS = [extraction_runs.c[name] for name in ModelCallOut.model_fields]


@router.get("/models", responses=_RESPONSES)
async def list_model_calls(
    request: Request,
    tenant_id: Tenant,
    outcome: ModelOutcome | None = None,
    provider: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: Annotated[str | None, Query(description="next_before from the last page")] = None,
) -> ModelCallPage:
    er = extraction_runs.c
    query = select(*_MODEL_COLUMNS).order_by(er.created_at.desc(), er.id.desc()).limit(limit + 1)
    if outcome is not None:
        query = query.where(er.outcome == outcome)
    if provider is not None:
        query = query.where(er.provider == provider)
    if before is not None:
        at, row_id = _parse_cursor(before)
        query = query.where(tuple_(er.created_at, er.id) < (at, row_id))
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            rows = (await session.execute(query)).all()
    except DBAPIError as exc:
        raise _db_error(exc, "model calls") from exc
    items = [ModelCallOut.model_validate(r._asdict()) for r in rows[:limit]]
    last = items[-1] if len(rows) > limit else None
    return ModelCallPage(
        items=items, next_before=_encode_cursor(last.created_at, last.id) if last else None
    )
