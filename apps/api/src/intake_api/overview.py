"""The overview's counts (U13): how many of the caller's documents are at each position and in
each stage status, for the home page's figures.

- `GET /overview`: one grouped count of the tenant's documents by (position, stage_status), read
  in a tenant session as the `api` role. RLS (ADR 0017) decides what exists, so nothing of
  another tenant is counted, and the public-samples rows stay hidden (migration 0009).
- The answer carries the totals per position and per stage status, every known value present
  (zero when none), so each figure the web app shows matches one inbox view's filter exactly
  (a view filters by one of the two; `lib/inbox.ts` VIEWS). `status_labels` counts ADR 0012's
  single word (`documents.status_label`) as well, for a client that shows that word.
- `counted_at` is the database's `now()` in the same transaction, so a figure says when it was
  true. Every number is a count of rows; nothing is estimated.
"""

from collections import Counter
from datetime import datetime
from typing import get_args
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError

from intake_api.documents import Position, StageStatus, Tenant, _db_error, status_label
from intake_api.schema import documents
from intake_api.tenancy import tenant_session

router = APIRouter(tags=["overview"])

POSITIONS: tuple[str, ...] = get_args(Position)
STAGE_STATUSES: tuple[str, ...] = get_args(StageStatus)


class OverviewOut(BaseModel):
    tenant_id: UUID
    # When the counts were taken (the database's clock, in the counting transaction).
    counted_at: datetime
    documents: int
    # Every position and stage status the API knows, zero when no document is there.
    by_position: dict[str, int]
    by_stage_status: dict[str, int]
    # ADR 0012's one word per document (a failing stage outranks the position); only words
    # some document has.
    status_labels: dict[str, int]


@router.get("/overview", responses={401: {}, 403: {}, 503: {"description": "Database unavailable"}})
async def overview(request: Request, tenant_id: Tenant) -> OverviewOut:
    """The caller's document counts, for the home page. One query, grouped by position and
    stage status; the web app links each figure to the inbox view that lists those documents."""
    query = select(
        documents.c.position, documents.c.stage_status, func.count().label("count")
    ).group_by(documents.c.position, documents.c.stage_status)
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            counted_at = (await session.execute(select(func.now()))).scalar_one()
            rows = (await session.execute(query)).all()
    except DBAPIError as exc:
        raise _db_error(exc, "overview") from exc
    by_position = dict.fromkeys(POSITIONS, 0)
    by_stage_status = dict.fromkeys(STAGE_STATUSES, 0)
    labels: Counter[str] = Counter()
    for position, stage_status, count in rows:
        # A value outside the known sets (a newer migration) is still counted under its name.
        by_position[position] = by_position.get(position, 0) + count
        by_stage_status[stage_status] = by_stage_status.get(stage_status, 0) + count
        try:
            labels[status_label(position, stage_status)] += count
        except KeyError:
            labels[position] += count
    return OverviewOut(
        tenant_id=tenant_id,
        counted_at=counted_at,
        documents=sum(by_position.values()),
        by_position=by_position,
        by_stage_status=by_stage_status,
        status_labels=dict(labels),
    )
