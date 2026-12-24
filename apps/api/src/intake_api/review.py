"""The review queue (S4.5; D15 fetch-next, D16 review mode): open tasks for documents at
`needs_review`, the reviewer's field edits with an audit log, and approve or reject.

- A task is created by validate with its `needs_review` verdict (migration 0006) and counts
  only while that validate stage run is `succeeded` (`_LIVE`).
- Fetch-next claims the oldest open task of a document still at that task's generation and at
  `needs_review`, skipping tasks other reviewers hold (`FOR UPDATE SKIP LOCKED`). A claim lapses
  after `CLAIM_TTL`, so an abandoned task returns to the queue.
- Edits change `corrected_output`, the whole receipt validated as `Receipt`, and add one
  `review_edits` row per changed field. `extraction_runs.output` stays the model's output:
  reviewer values are never presented as model output (D36).
- Approve and reject are guarded transitions, not jobs (ADR 0012). Each request names the
  generation the reviewer saw; a document reprocessed since is refused with 409 (follow-up 3).
  Approve moves `needs_review` to `accepted` and enqueues the next stage, if it is built, in the
  same transaction; reject moves it to `rejected` with the reason.
- Reviewer names are self-reported until user accounts exist. Logs carry IDs and actions only,
  never field values.
"""

import logging
from datetime import datetime, timedelta
from typing import Annotated, Any, Final
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field, JsonValue, ValidationError, computed_field
from sqlalchemy import Row, func, insert, literal, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from intake_api.documents import Tenant, _db_error
from intake_api.queue import enqueue
from intake_api.results import ResultOut, load_result
from intake_api.schema import (
    documents,
    extraction_runs,
    review_edits,
    review_tasks,
    stage_runs,
    validation_results,
)
from intake_api.stages import next_stage
from intake_api.tenancy import tenant_session
from intake_schemas.receipt import Receipt

log = logging.getLogger(__name__)
router = APIRouter(prefix="/review", tags=["review"])

# How long a fetch-next claim holds a task for one reviewer (a first value).
CLAIM_TTL: Final = timedelta(minutes=15)
MAX_EDITS: Final = 50

Reviewer = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._@-]+$")]

# Only a task whose validate run finished counts (validate writes it before the runner's finish).
_LIVE = (
    select(review_tasks)
    .join(stage_runs, stage_runs.c.id == review_tasks.c.stage_run_id)
    .where(stage_runs.c.stage == "validate", stage_runs.c.outcome == "succeeded")
)


class NextRequest(BaseModel):
    reviewer: Reviewer


class FieldEdit(BaseModel):
    # A path into the receipt: `total`, `line_items/0/price`, `line_items/2` (2 = append),
    # or `line_items` for the whole list.
    path: str = Field(min_length=1, max_length=200, pattern=r"^[a-z_]+(/([a-z_]+|[0-9]{1,4}))*$")
    value: JsonValue


class EditRequest(BaseModel):
    generation: int
    reviewer: Reviewer
    edits: list[FieldEdit] = Field(min_length=1, max_length=MAX_EDITS)


class DecideRequest(BaseModel):
    # The generation the reviewer was shown; a document reprocessed since is refused (409).
    generation: int
    reviewer: Reviewer


class RejectRequest(DecideRequest):
    reason: str = Field(min_length=1, max_length=500)


class TaskOut(BaseModel):
    id: UUID
    document_id: UUID
    generation: int
    status: str
    claimed_by: str | None
    claimed_at: datetime | None
    decided_by: str | None
    decided_at: datetime | None
    reason: str | None
    created_at: datetime
    updated_at: datetime
    # True once the reviewer changed a field: `receipt` is then the corrected one, not the model's.
    corrected: bool
    # The receipt as the reviewer sees it now: the corrected one, else the extraction's output.
    receipt: dict[str, Any]


class EditOut(BaseModel):
    field_path: str
    old_value: JsonValue
    new_value: JsonValue
    editor: str
    created_at: datetime


class TaskDetail(BaseModel):
    task: TaskOut
    # The document's current result (extraction is the model's output, never the reviewer's).
    result: ResultOut
    edits: list[EditOut]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def stale(self) -> bool:
        """An open task whose document was reprocessed since: it can no longer be decided."""
        return self.task.status == "open" and (
            self.result.generation != self.task.generation or self.result.position != "needs_review"
        )


class NextOut(BaseModel):
    # Null when no open task is free.
    task: TaskDetail | None


# -- reads --------------------------------------------------------------------------------


async def _extraction_output(session: AsyncSession, validation_result_id: UUID) -> dict[str, Any]:
    """The extraction the task's verdict judged, as a normalised receipt."""
    output = (
        await session.execute(
            select(extraction_runs.c.output)
            .join(
                validation_results,
                validation_results.c.extraction_run_id == extraction_runs.c.id,
            )
            .where(validation_results.c.id == validation_result_id)
        )
    ).scalar_one()
    return Receipt.model_validate(output).model_dump(mode="json")


async def _receipt(session: AsyncSession, task: Row[Any]) -> dict[str, Any]:
    if task.corrected_output is not None:
        corrected: dict[str, Any] = task.corrected_output
        return corrected
    return await _extraction_output(session, task.validation_result_id)


async def _detail(session: AsyncSession, task_id: UUID) -> TaskDetail | None:
    task = (await session.execute(_LIVE.where(review_tasks.c.id == task_id))).one_or_none()
    if task is None:
        return None
    result = await load_result(session, task.document_id)
    if result is None:  # the task's document is always visible with it; never expected
        return None
    edits = (
        await session.execute(
            select(
                review_edits.c.field_path,
                review_edits.c.old_value,
                review_edits.c.new_value,
                review_edits.c.editor,
                review_edits.c.created_at,
            )
            .where(review_edits.c.task_id == task_id)
            .order_by(review_edits.c.seq)
        )
    ).all()
    out = TaskOut.model_validate(
        {
            **{k: v for k, v in task._mapping.items() if k in TaskOut.model_fields},
            "corrected": task.corrected_output is not None,
            "receipt": await _receipt(session, task),
        }
    )
    return TaskDetail(
        task=out, result=result, edits=[EditOut.model_validate(e._asdict()) for e in edits]
    )


async def _found(session: AsyncSession, task_id: UUID) -> TaskDetail:
    detail = await _detail(session, task_id)
    if detail is None:  # locked earlier in the same transaction: never expected
        raise HTTPException(status.HTTP_404_NOT_FOUND, "review task not found")
    return detail


async def claim_next(session: AsyncSession, reviewer: str) -> UUID | None:
    """Claim the oldest open task nobody else holds, in the session's transaction. A task this
    reviewer already holds comes back first, so fetching again (a page reload) is idempotent."""
    expired = func.now() - literal(CLAIM_TTL)
    ready = _LIVE.join(
        documents,
        (documents.c.id == review_tasks.c.document_id)
        & (documents.c.generation == review_tasks.c.generation),
    ).where(review_tasks.c.status == "open", documents.c.position == "needs_review")
    held: UUID | None = (
        await session.execute(
            ready.with_only_columns(review_tasks.c.id)
            .where(review_tasks.c.claimed_by == reviewer, review_tasks.c.claimed_at > expired)
            .order_by(review_tasks.c.created_at, review_tasks.c.id)
            .limit(1)
        )
    ).scalar_one_or_none()
    if held is not None:
        return held
    candidate = (
        ready.with_only_columns(review_tasks.c.id)
        .where((review_tasks.c.claimed_at.is_(None)) | (review_tasks.c.claimed_at <= expired))
        .order_by(review_tasks.c.created_at, review_tasks.c.id)
        .limit(1)
        .with_for_update(of=review_tasks, skip_locked=True)
        .scalar_subquery()
    )
    claimed: UUID | None = (
        await session.execute(
            update(review_tasks)
            .where(review_tasks.c.id == candidate)
            .values(claimed_by=reviewer, claimed_at=func.now(), updated_at=func.now())
            .returning(review_tasks.c.id)
        )
    ).scalar_one_or_none()
    return claimed


@router.post("/next", responses={503: {"description": "Database unavailable"}})
async def fetch_next(request: Request, tenant_id: Tenant, body: NextRequest) -> NextOut:
    """Claim the next task for this reviewer (D15 fetch-next); `task` is null when none is free."""
    try:
        async with (
            tenant_session(request.app.state.sessions, tenant_id) as session,
            session.begin(),
        ):
            task_id = await claim_next(session, body.reviewer)
            detail = None if task_id is None else await _detail(session, task_id)
    except DBAPIError as exc:
        raise _db_error(exc, "review next") from exc
    if detail is not None:
        log.info(
            "review task claimed",
            extra={"document_id": str(detail.task.document_id), "task_id": str(task_id)},
        )
    return NextOut(task=detail)


@router.get("/tasks/{task_id}", responses={404: {}, 503: {"description": "Database unavailable"}})
async def get_task(request: Request, tenant_id: Tenant, task_id: UUID) -> TaskDetail:
    try:
        async with tenant_session(request.app.state.sessions, tenant_id) as session:
            detail = await _detail(session, task_id)
    except DBAPIError as exc:
        raise _db_error(exc, "review task") from exc
    if detail is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "review task not found")
    return detail


# -- writes -------------------------------------------------------------------------------


async def _lock_open_task(
    session: AsyncSession, task_id: UUID, generation: int, reviewer: str
) -> Row[Any]:
    """The task, row-locked, if this reviewer may act on it at `generation`; else 404 or 409."""
    task = (
        await session.execute(
            _LIVE.add_columns(
                (review_tasks.c.claimed_at > func.now() - literal(CLAIM_TTL)).label("claim_live")
            )
            .where(review_tasks.c.id == task_id)
            .with_for_update(of=review_tasks)
        )
    ).one_or_none()
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "review task not found")
    if task.status != "open":
        raise HTTPException(status.HTTP_409_CONFLICT, f"review task already {task.status}")
    if task.claim_live and task.claimed_by != reviewer:
        raise HTTPException(status.HTTP_409_CONFLICT, "review task is claimed by another reviewer")
    current = (
        await session.execute(
            select(documents.c.generation, documents.c.position).where(
                documents.c.id == task.document_id
            )
        )
    ).one()
    if generation != task.generation or current != (task.generation, "needs_review"):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "stale generation: the document changed since this review was shown",
        )
    return task


class EditError(ValueError):
    pass


def _apply(receipt: dict[str, Any], path: str, value: JsonValue) -> None:
    *parents, last = path.split("/")
    node: Any = receipt
    for part in parents:
        node = _child(node, part, path)
    if isinstance(node, dict):
        if last not in node:
            raise EditError(f"{path}: no such field")
        node[last] = value
    elif isinstance(node, list) and last.isdigit():
        index = int(last)
        if index == len(node):
            node.append(value)
        elif index < len(node):
            node[index] = value
        else:
            raise EditError(f"{path}: index out of range")
    else:
        raise EditError(f"{path}: not a field")


def _child(node: Any, part: str, path: str) -> Any:
    if isinstance(node, dict) and part in node:
        return node[part]
    if isinstance(node, list) and part.isdigit() and int(part) < len(node):
        return node[int(part)]
    raise EditError(f"{path}: no such field")


def _get(receipt: dict[str, Any], path: str) -> JsonValue:
    node: Any = receipt
    for part in path.split("/"):
        if isinstance(node, dict):
            node = node.get(part)
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return None
    value: JsonValue = node
    return value


def _overlapping(paths: list[str]) -> bool:
    for i, a in enumerate(paths):
        for b in paths[i + 1 :]:
            if a == b or a.startswith(b + "/") or b.startswith(a + "/"):
                return True
    return False


@router.post("/tasks/{task_id}/edit", responses={404: {}, 409: {}, 422: {}, 503: {}})
async def edit_task(
    request: Request, tenant_id: Tenant, task_id: UUID, body: EditRequest
) -> TaskDetail:
    """Change fields of the receipt under review. The result must still be a valid `Receipt`
    (422 otherwise, nothing saved); each changed field is logged in `review_edits`."""
    paths = [e.path for e in body.edits]
    if _overlapping(paths):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "edits overlap: one per field")
    try:
        async with (
            tenant_session(request.app.state.sessions, tenant_id) as session,
            session.begin(),
        ):
            task = await _lock_open_task(session, task_id, body.generation, body.reviewer)
            before = await _receipt(session, task)
            draft = Receipt.model_validate(before).model_dump(mode="json")  # a deep copy
            try:
                for edit in body.edits:
                    _apply(draft, edit.path, edit.value)
                after = Receipt.model_validate(draft).model_dump(mode="json")
            except EditError as exc:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
            except ValidationError as exc:
                # Locations and messages only: never echo the submitted values.
                problems = exc.errors(include_input=False, include_url=False, include_context=False)
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, problems) from exc
            changed = [
                (path, _get(before, path), _get(after, path))
                for path in paths
                if _get(before, path) != _get(after, path)
            ]
            if changed:
                await session.execute(
                    insert(review_edits),
                    [
                        {
                            "tenant_id": tenant_id,
                            "task_id": task_id,
                            "field_path": path,
                            "old_value": old,
                            "new_value": new,
                            "editor": body.reviewer,
                        }
                        for path, old, new in changed
                    ],
                )
                await session.execute(
                    update(review_tasks)
                    .where(review_tasks.c.id == task_id)
                    .values(corrected_output=after, updated_at=func.now())
                )
            detail = await _found(session, task_id)
    except DBAPIError as exc:
        raise _db_error(exc, "review edit") from exc
    log.info(
        "review edit: %d field(s) changed",
        len(changed),
        extra={"document_id": str(task.document_id), "task_id": str(task_id)},
    )
    return detail


@router.post("/tasks/{task_id}/approve", responses={404: {}, 409: {}, 503: {}})
async def approve_task(
    request: Request, tenant_id: Tenant, task_id: UUID, body: DecideRequest
) -> TaskDetail:
    """Accept the document with the receipt as reviewed (ADR 0012: needs_review → accepted)."""
    return await _decide(request, tenant_id, task_id, body, "approved", "accepted", None)


@router.post("/tasks/{task_id}/reject", responses={404: {}, 409: {}, 503: {}})
async def reject_task(
    request: Request, tenant_id: Tenant, task_id: UUID, body: RejectRequest
) -> TaskDetail:
    """Reject the document with a reason (ADR 0012: needs_review → rejected; never delivered)."""
    return await _decide(request, tenant_id, task_id, body, "rejected", "rejected", body.reason)


async def _decide(
    request: Request,
    tenant_id: UUID,
    task_id: UUID,
    body: DecideRequest,
    task_status: str,
    position: str,
    reason: str | None,
) -> TaskDetail:
    try:
        async with (
            tenant_session(request.app.state.sessions, tenant_id) as session,
            session.begin(),
        ):
            task = await _lock_open_task(session, task_id, body.generation, body.reviewer)
            moved = (
                await session.execute(
                    update(documents)
                    .where(
                        documents.c.id == task.document_id,
                        documents.c.generation == task.generation,
                        documents.c.position == "needs_review",
                        documents.c.stage_status != "dead",
                    )
                    .values(
                        position=position,
                        stage_status="ok",
                        failed_stage=None,
                        rejected_reason=reason,
                        updated_at=func.now(),
                    )
                    .returning(documents.c.id)
                )
            ).one_or_none()
            if moved is None:  # the document row is checked under the task lock; a race only
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "stale generation: the document changed since this review was shown",
                )
            await session.execute(
                update(review_tasks)
                .where(review_tasks.c.id == task_id)
                .values(
                    status=task_status,
                    decided_by=body.reviewer,
                    decided_at=func.now(),
                    reason=reason,
                    updated_at=func.now(),
                )
            )
            following = next_stage(position)
            if following is not None:
                await enqueue(session, following, task.document_id, task.generation)
            detail = await _found(session, task_id)
    except DBAPIError as exc:
        raise _db_error(exc, f"review {task_status}") from exc
    log.info(
        "review task %s",
        task_status,
        extra={"document_id": str(task.document_id), "task_id": str(task_id)},
    )
    return detail


async def reviewed_receipt(
    session: AsyncSession, document_id: UUID, generation: int
) -> dict[str, Any] | None:
    """The reviewer-corrected receipt of an approved document generation, for delivery; None
    when no reviewer changed it (deliver then sends the extraction's output)."""
    corrected: dict[str, Any] | None = (
        await session.execute(
            _LIVE.with_only_columns(review_tasks.c.corrected_output).where(
                review_tasks.c.document_id == document_id,
                review_tasks.c.generation == generation,
                review_tasks.c.status == "approved",
            )
        )
    ).scalar_one_or_none()
    return corrected
