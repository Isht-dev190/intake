"""Published eval results (S4.6, follow-up 97): the table the /runs accuracy panel reads.

Eval results are run records in the repository (`docs/runs/eval-*.json`); the UI reads the
database only (CLAUDE.md §5). `python -m intake_evals publish <record>` (`intake_evals.publish`)
re-scores a record with the harness and, as the `importer` role, copies its summary into
`eval_results` (migration 0024); this module holds the table, that insert, and the read.

- `GET /runs/evals`: the published results, newest run first, in keyset pages. Every number is
  the record's own (rates as `{mean, spread, best, worst}` with exact fractions, and each
  repeat's field accuracy), never computed here, and each row carries its run ID and the
  sha256 of its record file, so every figure the page shows traces to a recorded run.
- The table is project-level, not tenant-owned (no `tenant_id`, no RLS; migration 0024's
  docstring says why): every tenant's caller sees the same rows. A caller must still be
  authenticated (`Tenant`); the read runs in its tenant session like every other read.
"""

import base64
from datetime import datetime
from typing import Annotated, Any, Final, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    FetchedValue,
    Integer,
    Table,
    Text,
    Uuid,
    select,
    tuple_,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from intake_api.documents import Tenant, _db_error, _parse_cursor
from intake_api.schema import metadata
from intake_api.tenancy import tenant_session

eval_results = Table(
    "eval_results",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=FetchedValue()),
    Column("run_id", Text, nullable=False, unique=True),
    Column("record_sha256", Text, nullable=False),
    Column("run_date", DateTime(timezone=True), nullable=False),
    Column("purpose", Text, nullable=False),
    Column("split", Text, nullable=False),
    Column("config_name", Text, nullable=False),
    Column("provider", Text, nullable=False),
    Column("model_requested", Text),
    Column("model_digest_requested", Text),
    Column("models_served", ARRAY(Text), nullable=False),
    Column("input_mode", Text, nullable=False),
    Column("thinking", Boolean, nullable=False),
    Column("prompt_sha256", Text),
    Column("parser_version", Text),
    Column("pipeline_sha", Text, nullable=False),
    Column("working_tree_dirty", Boolean, nullable=False),
    Column("metric_version", Text, nullable=False),
    Column("normalisation_version", Text, nullable=False),
    Column("schema_version", Text, nullable=False),
    Column("schema_sha256", Text, nullable=False),
    Column("dataset", Text, nullable=False),
    Column("dataset_revision", Text),
    Column("overlay_version", Text),
    Column("labels_audited", Boolean, nullable=False),
    Column("sample_count", Integer, nullable=False),
    Column("repeats", Integer, nullable=False),
    Column("field_accuracy", JSONB),
    Column("fully_correct", JSONB),
    Column("field_accuracy_per_repeat", JSONB, nullable=False),
    Column("failed_calls", Integer, nullable=False),
    Column("historical", Boolean, nullable=False),
    Column("published_at", DateTime(timezone=True), nullable=False, server_default=FetchedValue()),
)

# The columns a publish writes: every column but the two the database fills.
PUBLISHED_COLUMNS: Final = frozenset(
    c.name for c in eval_results.c if c.name not in ("id", "published_at")
)

PublishOutcome = Literal["inserted", "unchanged"]


class PublishConflictError(Exception):
    """A row with this run ID exists with another record sha256: a run record never changes
    (docs/runs/README.md), so two different files claim one run. Nothing is written."""


async def insert_result(session: AsyncSession, row: dict[str, Any]) -> PublishOutcome:
    """Insert one published result, idempotent by run ID and record sha256.

    The same run ID with the same sha256 again is `unchanged` (nothing written); with another
    sha256 it raises `PublishConflictError`. Runs in the caller's transaction.
    """
    if set(row) != PUBLISHED_COLUMNS:
        raise ValueError(f"a published row has exactly the columns {sorted(PUBLISHED_COLUMNS)}")
    statement = (
        pg_insert(eval_results)
        .values(**row)
        .on_conflict_do_nothing(index_elements=["run_id"])
        .returning(eval_results.c.id)
    )
    if (await session.execute(statement)).first() is not None:
        return "inserted"
    existing = (
        await session.execute(
            select(eval_results.c.record_sha256).where(eval_results.c.run_id == row["run_id"])
        )
    ).scalar_one()
    if existing != row["record_sha256"]:
        raise PublishConflictError(
            f"{row['run_id']} is already published from a record with sha256 {existing}; this "
            f"file's is {row['record_sha256']}: a run record never changes"
        )
    return "unchanged"


# -- the read -----------------------------------------------------------------------------

router = APIRouter(prefix="/runs", tags=["runs"])

_RESPONSES: dict[int | str, dict[str, Any]] = {
    422: {"description": "Invalid cursor"},
    503: {"description": "Database unavailable"},
}


class Fraction(BaseModel):
    num: int
    den: int
    # The record's float, for reading; `num / den` is the exact value.
    value: float


class RateSpread(BaseModel):
    """`intake_evals.metrics.mean_and_spread` as the record stores it."""

    mean: Fraction
    # Best minus worst repeat.
    spread: Fraction
    best: float
    worst: float


class RepeatRate(BaseModel):
    repeat: int
    # Null when the repeat scored no field.
    field_accuracy: Fraction | None


class EvalResultOut(BaseModel):
    id: UUID
    run_id: str
    record_sha256: str
    run_date: datetime
    purpose: str
    split: str
    config_name: str
    provider: str
    model_requested: str | None
    model_digest_requested: str | None
    models_served: list[str]
    input_mode: str
    thinking: bool
    prompt_sha256: str | None
    parser_version: str | None
    pipeline_sha: str
    working_tree_dirty: bool
    metric_version: str
    normalisation_version: str
    schema_version: str
    schema_sha256: str
    dataset: str
    dataset_revision: str | None
    overlay_version: str | None
    labels_audited: bool
    sample_count: int
    repeats: int
    # Null when a repeat scored nothing (the record's own null).
    field_accuracy: RateSpread | None
    fully_correct: RateSpread | None
    field_accuracy_per_repeat: list[RepeatRate]
    failed_calls: int
    # A record of a retired metric, normalisation or schema version, published without a
    # re-score by the current code.
    historical: bool
    published_at: datetime


class EvalResultPage(BaseModel):
    items: list[EvalResultOut]
    # Opaque cursor: pass as `before` for the next page; null on the last page.
    next_before: str | None


def _encode_cursor(at: datetime, row_id: UUID) -> str:
    # documents.py's cursor shape, so `_parse_cursor` reads it.
    raw = f"{at.isoformat()}_{row_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


_COLUMNS = [eval_results.c[name] for name in EvalResultOut.model_fields]


@router.get("/evals", responses=_RESPONSES)
async def list_eval_results(
    request: Request,
    tenant_id: Tenant,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before: Annotated[str | None, Query(description="next_before from the last page")] = None,
) -> EvalResultPage:
    er = eval_results.c
    query = select(*_COLUMNS).order_by(er.run_date.desc(), er.id.desc()).limit(limit + 1)
    if before is not None:
        at, row_id = _parse_cursor(before)
        query = query.where(tuple_(er.run_date, er.id) < (at, row_id))
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            rows = (await session.execute(query)).all()
    except DBAPIError as exc:
        raise _db_error(exc, "eval results") from exc
    items = [EvalResultOut.model_validate(r._asdict()) for r in rows[:limit]]
    last = items[-1] if len(rows) > limit else None
    return EvalResultPage(
        items=items, next_before=_encode_cursor(last.run_date, last.id) if last else None
    )
