"""A reprocess closes the old generation's open review task as `superseded` (follow-up 67),
against real Postgres: the document goes through the real parse, extract and validate stages to
`needs_review` first."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import psycopg
import pytest

from intake_api.dbadmin import libpq_dsn
from intake_api.documents import SUPERSEDED_REASON
from intake_api.stages import StageRunner
from tests.conftest import ClientFor, Db, api_settings
from tests.test_extract import (  # noqa: F401 (fixtures)
    ExtractRunner,
    Parsed,
    extract_for,
    parsed,
)
from tests.test_parse import new_upload, runner_for  # noqa: F401 (fixtures)
from tests.test_queue import _doc
from tests.test_validate import (  # noqa: F401 (fixtures)
    GROUNDED,
    Extracted,
    _run,
    extracted,
    validator,
)

pytestmark = pytest.mark.anyio

NeedsReview = Callable[[], Awaitable[UUID]]


@pytest.fixture(autouse=True)
def _empty_queue(admin_sql: psycopg.Connection) -> None:
    """Tenant A's queue holds only this test's tasks: close any left open by earlier tests."""
    admin_sql.execute(
        "UPDATE review_tasks SET status = 'rejected', decided_by = 'test-setup',"
        " decided_at = now(), reason = 'closed before a review test' WHERE status = 'open'"
    )


@pytest.fixture
def needs_review(extracted: Extracted, validator: StageRunner) -> NeedsReview:  # noqa: F811
    """A document validated to `needs_review` (the default parse text never prints 4.50)."""

    async def make() -> UUID:
        doc_id = await extracted()
        await _run(validator, doc_id)
        return doc_id

    return make


def _task(admin: psycopg.Connection, doc_id: UUID) -> dict[str, Any]:
    cur = admin.execute("SELECT * FROM review_tasks WHERE document_id = %s", (doc_id,))
    names = [c.name for c in cur.description or []]
    [row] = cur.fetchall()
    return dict(zip(names, row, strict=True))


async def _post(client_for: ClientFor, path: str, body: dict[str, Any]) -> Any:
    async with client_for(api_settings()) as client:
        return await client.post(path, json=body)


async def _next(client_for: ClientFor, reviewer: str) -> Any:
    response = await _post(client_for, "/review/next", {"reviewer": reviewer})
    assert response.status_code == 200, response.text
    return response.json()["task"]


async def _reprocess(
    client_for: ClientFor, doc_id: UUID, from_position: str, generation: int
) -> Any:
    return await _post(
        client_for,
        f"/documents/{doc_id}/reprocess",
        {"from_position": from_position, "generation": generation},
    )


@pytest.mark.parametrize("from_position", ["received", "parsed"])
async def test_a_reprocess_closes_the_open_task_as_superseded(
    from_position: str,
    needs_review: NeedsReview,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await needs_review()
    claimed = await _next(client_for, "rev-a")
    assert claimed is not None and claimed["task"]["document_id"] == str(doc_id)
    task_id = claimed["task"]["id"]

    response = await _reprocess(client_for, doc_id, from_position, 1)
    assert response.status_code == 200, response.text
    assert _doc(admin_sql, doc_id) == (from_position, "ok", None, 2)

    task = _task(admin_sql, doc_id)
    assert (task["status"], task["reason"], task["decided_by"]) == (
        "superseded",
        SUPERSEDED_REASON,
        None,
    )
    assert task["decided_at"] is not None
    assert task["claimed_by"] == "rev-a"  # who held it stays on record

    # Never offered again, to its holder or anyone else, and every action on it is refused.
    assert await _next(client_for, "rev-a") is None
    assert await _next(client_for, "rev-b") is None
    for generation in (1, 2):
        decide = {"generation": generation, "reviewer": "rev-a"}
        approve = await _post(client_for, f"/review/tasks/{task_id}/approve", decide)
        assert approve.status_code == 409, approve.text
        edit = {**decide, "edits": [{"path": "total", "value": "5.00"}]}
        assert (await _post(client_for, f"/review/tasks/{task_id}/edit", edit)).status_code == 409
    async with client_for(api_settings()) as client:
        shown = (await client.get(f"/review/tasks/{task_id}")).json()
    assert shown["task"]["status"] == "superseded"
    assert shown["stale"] is False  # decided, not waiting on a reviewer
    assert _doc(admin_sql, doc_id) == (from_position, "ok", None, 2)


async def test_a_refused_reprocess_leaves_the_task_open(
    needs_review: NeedsReview, client_for: ClientFor, admin_sql: psycopg.Connection
) -> None:
    doc_id = await needs_review()
    response = await _reprocess(client_for, doc_id, "parsed", 2)  # stale generation
    assert response.status_code == 409, response.text
    task = _task(admin_sql, doc_id)
    assert (task["status"], task["decided_at"], task["reason"]) == ("open", None, None)
    assert (await _next(client_for, "rev-a"))["task"]["id"] == str(task["id"])


async def test_a_decided_task_keeps_its_decision_through_a_reprocess(
    needs_review: NeedsReview, client_for: ClientFor, admin_sql: psycopg.Connection
) -> None:
    doc_id = await needs_review()
    task_id = (await _next(client_for, "rev-a"))["task"]["id"]
    approved = await _post(
        client_for, f"/review/tasks/{task_id}/approve", {"generation": 1, "reviewer": "rev-a"}
    )
    assert approved.status_code == 200, approved.text
    before = _task(admin_sql, doc_id)

    response = await _reprocess(client_for, doc_id, "parsed", 1)
    assert response.status_code == 200, response.text
    after = _task(admin_sql, doc_id)
    assert after["status"] == "approved"
    assert (after["decided_by"], after["decided_at"]) == (
        before["decided_by"],
        before["decided_at"],
    )


@pytest.mark.parametrize(
    ("decided", "reason", "decided_by"),
    [
        (True, None, None),  # no reason
        (True, "x", "someone"),  # superseded is nobody's decision
        (False, "x", None),  # no decided_at
    ],
)
async def test_the_database_refuses_an_incomplete_superseded_task(
    decided: bool,
    reason: str | None,
    decided_by: str | None,
    needs_review: NeedsReview,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await needs_review()
    with pytest.raises(psycopg.errors.CheckViolation):
        admin_sql.execute(
            "UPDATE review_tasks SET status = 'superseded',"
            " decided_at = CASE WHEN %s::boolean THEN now() END, reason = %s, decided_by = %s"
            " WHERE document_id = %s",
            (decided, reason, decided_by, doc_id),
        )


# -- lock order (review finding: document row first, then task rows, on every path) --------


async def _waiting_on_a_lock(admin: psycopg.Connection, count: int = 1) -> None:
    """Until `count` other backends of this database wait on a row lock."""
    for _ in range(200):
        row = admin.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
            " AND wait_event_type = 'Lock'"
        ).fetchone()
        if row is not None and row[0] >= count:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the request never waited on the document row")


def _task_is_unlocked(admin: psycopg.Connection, task_id: UUID | str) -> bool:
    try:
        admin.execute("SELECT id FROM review_tasks WHERE id = %s FOR UPDATE NOWAIT", (task_id,))
    except psycopg.errors.LockNotAvailable:
        return False
    return True


@pytest.mark.parametrize("action", ["approve", "reject", "edit", "reprocess"])
async def test_every_path_locks_the_document_before_the_task(
    action: str,
    db: Db,
    needs_review: NeedsReview,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    """The deterministic half of the deadlock the reviewer found: while another transaction
    holds the document row, a decision or a reprocess waits on it holding no task lock. With
    the old order (task first), the NOWAIT probe below failed."""
    doc_id = await needs_review()
    task_id = (await _next(client_for, "rev-a"))["task"]["id"]
    body: dict[str, Any] = {"generation": 1, "reviewer": "rev-a"}
    path = f"/review/tasks/{task_id}/{action}"
    if action == "reject":
        body["reason"] = "unreadable"
    elif action == "edit":
        body["edits"] = [{"path": "total", "value": "5.00"}]
    elif action == "reprocess":
        path = f"/documents/{doc_id}/reprocess"
        body = {"from_position": "parsed", "generation": 1}
    with psycopg.connect(libpq_dsn(db.admin)) as holder:
        holder.execute("SELECT id FROM documents WHERE id = %s FOR NO KEY UPDATE", (doc_id,))
        pending = asyncio.ensure_future(_post(client_for, path, body))
        try:
            await _waiting_on_a_lock(admin_sql)
            assert _task_is_unlocked(admin_sql, task_id)
        finally:
            holder.rollback()
        response = await pending
    assert response.status_code == 200, response.text


async def test_a_decision_racing_a_reprocess_never_deadlocks(
    db: Db,
    needs_review: NeedsReview,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    """Both wait on the document row, so one goes first and the other sees its result: the
    approve wins (the task stays approved), or the reprocess wins (the approve gets 409 and the
    task is superseded). Never a 503 from a detected deadlock."""
    doc_id = await needs_review()
    task_id = (await _next(client_for, "rev-a"))["task"]["id"]
    with psycopg.connect(libpq_dsn(db.admin)) as holder:
        holder.execute("SELECT id FROM documents WHERE id = %s FOR NO KEY UPDATE", (doc_id,))
        approve = asyncio.ensure_future(
            _post(
                client_for,
                f"/review/tasks/{task_id}/approve",
                {"generation": 1, "reviewer": "rev-a"},
            )
        )
        reprocess = asyncio.ensure_future(_reprocess(client_for, doc_id, "parsed", 1))
        try:
            await _waiting_on_a_lock(admin_sql, count=2)
        finally:
            holder.rollback()
        approved, reprocessed = await asyncio.gather(approve, reprocess)
    assert reprocessed.status_code == 200, reprocessed.text
    status = _task(admin_sql, doc_id)["status"]
    if approved.status_code == 200:
        assert status == "approved"
    else:
        assert approved.status_code == 409, approved.text
        assert status == "superseded"
    assert _doc(admin_sql, doc_id)[3] == 2
