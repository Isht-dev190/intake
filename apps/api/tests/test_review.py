"""The review queue (S4.5) against real Postgres: a document goes through the real parse,
extract and validate stages to `needs_review`, then a reviewer claims, edits and decides its
task through the API."""

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import psycopg
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from intake_api.review import claim_next, reviewed_receipt
from intake_api.schema import review_tasks
from intake_api.stages import StageRunner
from intake_api.tenancy import tenant_session
from tests.conftest import TENANT_A, TENANT_B, ClientFor, SessionsFor, api_settings
from tests.test_extract import (  # noqa: F401 (fixtures)
    RECEIPT,
    ExtractRunner,
    Parsed,
    extract_for,
    parsed,
)
from tests.test_parse import new_upload, runner_for  # noqa: F401 (fixtures)
from tests.test_queue import _doc, _jobs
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


def _tasks(admin: psycopg.Connection, doc_id: UUID) -> list[dict[str, Any]]:
    cur = admin.execute(
        "SELECT t.*, s.stage AS run_stage, v.decision AS verdict_decision FROM review_tasks t"
        " JOIN stage_runs s ON s.id = t.stage_run_id"
        " JOIN validation_results v ON v.id = t.validation_result_id"
        " WHERE t.document_id = %s ORDER BY t.created_at",
        (doc_id,),
    )
    names = [c.name for c in cur.description or []]
    return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


def _edits(admin: psycopg.Connection, task_id: UUID) -> list[tuple[Any, ...]]:
    return admin.execute(
        "SELECT field_path, old_value, new_value, editor FROM review_edits"
        " WHERE task_id = %s ORDER BY seq",
        (task_id,),
    ).fetchall()


async def _post(client_for: ClientFor, path: str, body: dict[str, Any], **settings: Any) -> Any:
    async with client_for(api_settings(**settings)) as client:
        return await client.post(path, json=body)


async def _next(client_for: ClientFor, reviewer: str) -> Any:
    response = await _post(client_for, "/review/next", {"reviewer": reviewer})
    assert response.status_code == 200, response.text
    return response.json()["task"]


async def _claimed(client_for: ClientFor, doc_id: UUID, reviewer: str = "rev-a") -> str:
    task = await _next(client_for, reviewer)
    assert task is not None and task["task"]["document_id"] == str(doc_id)
    task_id: str = task["task"]["id"]
    return task_id


# -- creation and fetch-next --------------------------------------------------------------


async def test_a_needs_review_verdict_creates_one_task_and_an_accepted_one_none(
    needs_review: NeedsReview,
    extracted: Extracted,  # noqa: F811
    validator: StageRunner,  # noqa: F811
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await needs_review()
    assert _doc(admin_sql, doc_id) == ("needs_review", "ok", None, 1)
    [task] = _tasks(admin_sql, doc_id)
    assert (task["status"], task["generation"], task["run_stage"]) == ("open", 1, "validate")
    assert task["verdict_decision"] == "needs_review"
    assert (task["claimed_by"], task["corrected_output"]) == (None, None)

    accepted = await extracted(GROUNDED)
    await _run(validator, accepted)
    assert _doc(admin_sql, accepted)[0] == "accepted"
    assert _tasks(admin_sql, accepted) == []


async def test_fetch_next_claims_the_oldest_free_task_and_the_next_reviewer_gets_another(
    needs_review: NeedsReview, client_for: ClientFor
) -> None:
    first, second = await needs_review(), await needs_review()
    a = await _next(client_for, "rev-a")
    assert a["task"]["document_id"] == str(first)
    assert (a["task"]["claimed_by"], a["stale"]) == ("rev-a", False)
    assert a["task"]["receipt"] == RECEIPT and a["task"]["corrected"] is False
    assert a["result"]["validation"]["decision"] == "needs_review"
    # Fetching again returns the task this reviewer holds, not a new one.
    assert (await _next(client_for, "rev-a"))["task"]["id"] == a["task"]["id"]
    b = await _next(client_for, "rev-b")
    assert b["task"]["document_id"] == str(second)
    assert await _next(client_for, "rev-c") is None


async def test_a_concurrent_claim_skips_the_locked_task(
    needs_review: NeedsReview, sessions_for: SessionsFor
) -> None:
    """Two claims in flight at once: the second skips the row the first holds (SKIP LOCKED)
    rather than waiting for it or taking it too."""
    first, second = await needs_review(), await needs_review()
    api, more = sessions_for("api"), sessions_for("api")
    async with (
        tenant_session(api, TENANT_A) as one,
        one.begin(),
        tenant_session(api, TENANT_A) as two,
        two.begin(),
        tenant_session(more, TENANT_A) as three,
        three.begin(),
    ):
        claimed = [
            await claim_next(one, "rev-a"),
            await claim_next(two, "rev-b"),
            await claim_next(three, "rev-c"),
        ]
    query = select(review_tasks.c.document_id).where(review_tasks.c.id == claimed[0])
    async with tenant_session(api, TENANT_A) as session:
        assert (await session.execute(query)).scalar_one() == first
        query = select(review_tasks.c.document_id).where(review_tasks.c.id == claimed[1])
        assert (await session.execute(query)).scalar_one() == second
    assert claimed[2] is None


async def test_an_abandoned_claim_returns_to_the_queue(
    needs_review: NeedsReview, client_for: ClientFor, admin_sql: psycopg.Connection
) -> None:
    doc_id = await needs_review()
    task_id = await _claimed(client_for, doc_id, "rev-a")
    assert await _next(client_for, "rev-b") is None
    admin_sql.execute(
        "UPDATE review_tasks SET claimed_at = now() - interval '1 hour' WHERE id = %s", (task_id,)
    )
    taken = await _next(client_for, "rev-b")
    assert (taken["task"]["id"], taken["task"]["claimed_by"]) == (task_id, "rev-b")


async def test_a_task_whose_validate_run_did_not_finish_is_not_offered(
    needs_review: NeedsReview, client_for: ClientFor, admin_sql: psycopg.Connection
) -> None:
    """Validate writes the task before the runner's finish: a run that was then fenced or
    failed leaves a task row the document never reached."""
    doc_id = await needs_review()
    [task] = _tasks(admin_sql, doc_id)
    admin_sql.execute(
        "UPDATE stage_runs SET outcome = 'retrying' WHERE id = %s", (task["stage_run_id"],)
    )
    assert await _next(client_for, "rev-a") is None
    async with client_for(api_settings()) as client:
        assert (await client.get(f"/review/tasks/{task['id']}")).status_code == 404


# -- edits --------------------------------------------------------------------------------


async def test_an_edit_is_audited_and_the_model_output_is_kept(
    needs_review: NeedsReview, client_for: ClientFor, admin_sql: psycopg.Connection
) -> None:
    doc_id = await needs_review()
    task_id = await _claimed(client_for, doc_id)
    edits = [
        {"path": "total", "value": "5.00"},
        {"path": "line_items/0/price", "value": "5.00"},
        {"path": "tax", "value": "  "},  # blank is absent: unchanged, so not logged
        {"path": "line_items/1", "value": {"name": "MUFFIN"}},  # append
    ]
    response = await _post(
        client_for,
        f"/review/tasks/{task_id}/edit",
        {"generation": 1, "reviewer": "rev-a", "edits": edits},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    receipt = body["task"]["receipt"]
    assert body["task"]["corrected"] is True
    assert (receipt["total"], receipt["line_items"][0]["price"], receipt["tax"]) == (
        "5.00",
        "5.00",
        None,
    )
    assert receipt["line_items"][1] == {
        "name": "MUFFIN",
        "quantity": None,
        "unit_price": None,
        "price": None,
    }
    # The extraction is still the model's output; the reviewer's values live on the task.
    assert body["result"]["extraction"]["output"] == RECEIPT
    assert [(e["field_path"], e["old_value"], e["new_value"]) for e in body["edits"]] == [
        ("total", "4.50", "5.00"),
        ("line_items/0/price", "4.50", "5.00"),
        ("line_items/1", None, receipt["line_items"][1]),
    ]
    assert _edits(admin_sql, UUID(task_id)) == [
        ("total", "4.50", "5.00", "rev-a"),
        ("line_items/0/price", "4.50", "5.00", "rev-a"),
        ("line_items/1", None, receipt["line_items"][1], "rev-a"),
    ]
    [stored] = admin_sql.execute(
        "SELECT output FROM extraction_runs WHERE document_id = %s AND outcome = 'valid'",
        (doc_id,),
    ).fetchone() or [None]
    assert stored == RECEIPT
    # A second edit starts from the corrected receipt.
    response = await _post(
        client_for,
        f"/review/tasks/{task_id}/edit",
        {"generation": 1, "reviewer": "rev-a", "edits": [{"path": "total", "value": "5.50"}]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["edits"][-1]["old_value"] == "5.00"


@pytest.mark.parametrize(
    "edits",
    [
        [{"path": "total", "value": 5}],  # not printed text
        [{"path": "total", "value": {"amount": "5"}}],
        [{"path": "line_items/0/colour", "value": "red"}],  # no such field
        [{"path": "tip", "value": "1.00"}],
        [{"path": "line_items/5", "value": {}}],  # index past the end
        [{"path": "line_items", "value": "none"}],
        [{"path": "total", "value": "5"}, {"path": "total", "value": "6"}],  # overlap
        [{"path": "/total", "value": "5"}],  # not a path
    ],
)
async def test_an_edit_that_breaks_the_schema_is_422_and_saves_nothing(
    edits: list[dict[str, Any]],
    needs_review: NeedsReview,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await needs_review()
    task_id = await _claimed(client_for, doc_id)
    response = await _post(
        client_for,
        f"/review/tasks/{task_id}/edit",
        {"generation": 1, "reviewer": "rev-a", "edits": edits},
    )
    assert response.status_code == 422, response.text
    assert "red" not in response.text and "1.00" not in response.text  # values not echoed
    assert _edits(admin_sql, UUID(task_id)) == []
    [task] = _tasks(admin_sql, doc_id)
    assert task["corrected_output"] is None


# -- decisions ----------------------------------------------------------------------------


async def test_approve_accepts_the_document_with_the_reviewed_receipt(
    needs_review: NeedsReview,
    client_for: ClientFor,
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await needs_review()
    task_id = await _claimed(client_for, doc_id)
    edit = {"generation": 1, "reviewer": "rev-a", "edits": [{"path": "total", "value": "5.00"}]}
    assert (await _post(client_for, f"/review/tasks/{task_id}/edit", edit)).status_code == 200
    response = await _post(
        client_for, f"/review/tasks/{task_id}/approve", {"generation": 1, "reviewer": "rev-a"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["task"]["status"], body["task"]["decided_by"]) == ("approved", "rev-a")
    assert (body["result"]["position"], body["stale"]) == ("accepted", False)
    assert _doc(admin_sql, doc_id) == ("accepted", "ok", None, 1)
    queued = [j[0] for j in _jobs(admin_sql, doc_id)]
    assert queued[-1] == "deliver"
    # What delivery sends: the corrected receipt, read as the deliver role.
    async with tenant_session(sessions_for("deliver"), TENANT_A) as session:
        corrected = await reviewed_receipt(session, doc_id, 1)
    assert corrected == {**RECEIPT, "total": "5.00"}


async def test_approve_without_edits_leaves_no_corrected_receipt(
    needs_review: NeedsReview, client_for: ClientFor, sessions_for: SessionsFor
) -> None:
    doc_id = await needs_review()
    task_id = await _claimed(client_for, doc_id)
    response = await _post(
        client_for, f"/review/tasks/{task_id}/approve", {"generation": 1, "reviewer": "rev-a"}
    )
    assert response.status_code == 200, response.text
    async with tenant_session(sessions_for("api"), TENANT_A) as session:
        assert await reviewed_receipt(session, doc_id, 1) is None


async def test_approve_after_a_reprocess_is_refused_as_stale(
    needs_review: NeedsReview, client_for: ClientFor, admin_sql: psycopg.Connection
) -> None:
    """Follow-up 3: a re-extract while the review is open raises the generation; an approval
    of what the reviewer saw at generation 1 must not land on generation 2."""
    doc_id = await needs_review()
    task_id = await _claimed(client_for, doc_id)
    response = await _post(
        client_for, f"/documents/{doc_id}/reprocess", {"from_position": "parsed", "generation": 1}
    )
    assert response.status_code == 200, response.text
    for generation in (1, 2):
        decide = {"generation": generation, "reviewer": "rev-a"}
        response = await _post(client_for, f"/review/tasks/{task_id}/approve", decide)
        assert response.status_code == 409, response.text
        assert "stale" in response.json()["detail"]
        edit = {**decide, "edits": [{"path": "total", "value": "5.00"}]}
        assert (await _post(client_for, f"/review/tasks/{task_id}/edit", edit)).status_code == 409
    assert _doc(admin_sql, doc_id) == ("parsed", "ok", None, 2)
    [task] = _tasks(admin_sql, doc_id)
    assert task["status"] == "open"
    async with client_for(api_settings()) as client:
        shown = (await client.get(f"/review/tasks/{task_id}")).json()
    assert shown["stale"] is True
    assert await _next(client_for, "rev-a") is None


async def test_reject_moves_the_document_to_rejected_with_the_reason(
    needs_review: NeedsReview, client_for: ClientFor, admin_sql: psycopg.Connection
) -> None:
    doc_id = await needs_review()
    task_id = await _claimed(client_for, doc_id)
    response = await _post(
        client_for,
        f"/review/tasks/{task_id}/reject",
        {"generation": 1, "reviewer": "rev-a", "reason": "not a receipt"},
    )
    assert response.status_code == 200, response.text
    assert (response.json()["task"]["status"], response.json()["task"]["reason"]) == (
        "rejected",
        "not a receipt",
    )
    assert _doc(admin_sql, doc_id) == ("rejected", "ok", None, 1)
    reason = admin_sql.execute(
        "SELECT rejected_reason FROM documents WHERE id = %s", (doc_id,)
    ).fetchone()
    assert reason == ("not a receipt",)
    assert [j[0] for j in _jobs(admin_sql, doc_id)][-1] == "validate"  # nothing queued


async def test_a_reject_needs_a_reason(needs_review: NeedsReview, client_for: ClientFor) -> None:
    doc_id = await needs_review()
    task_id = await _claimed(client_for, doc_id)
    decide = {"generation": 1, "reviewer": "rev-a"}
    for body in (decide, {**decide, "reason": ""}):
        response = await _post(client_for, f"/review/tasks/{task_id}/reject", body)
        assert response.status_code == 422, response.text


async def test_a_decided_task_cannot_be_decided_or_edited_again(
    needs_review: NeedsReview, client_for: ClientFor, admin_sql: psycopg.Connection
) -> None:
    doc_id = await needs_review()
    task_id = await _claimed(client_for, doc_id)
    decide = {"generation": 1, "reviewer": "rev-a"}
    assert (await _post(client_for, f"/review/tasks/{task_id}/approve", decide)).status_code == 200
    again = await _post(client_for, f"/review/tasks/{task_id}/approve", decide)
    assert (again.status_code, again.json()["detail"]) == (409, "review task already approved")
    reject = await _post(client_for, f"/review/tasks/{task_id}/reject", {**decide, "reason": "x"})
    assert reject.status_code == 409
    edit = {**decide, "edits": [{"path": "total", "value": "5.00"}]}
    assert (await _post(client_for, f"/review/tasks/{task_id}/edit", edit)).status_code == 409
    assert _doc(admin_sql, doc_id) == ("accepted", "ok", None, 1)


async def test_a_task_claimed_by_another_reviewer_is_refused(
    needs_review: NeedsReview, client_for: ClientFor, admin_sql: psycopg.Connection
) -> None:
    doc_id = await needs_review()
    task_id = await _claimed(client_for, doc_id, "rev-a")
    decide = {"generation": 1, "reviewer": "rev-b"}
    response = await _post(client_for, f"/review/tasks/{task_id}/approve", decide)
    assert response.status_code == 409 and "another reviewer" in response.json()["detail"]
    assert _doc(admin_sql, doc_id)[0] == "needs_review"


# -- isolation and grants -----------------------------------------------------------------


async def test_another_tenant_cannot_see_or_act_on_the_task(
    needs_review: NeedsReview,
    client_for: ClientFor,
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await needs_review()
    [task] = _tasks(admin_sql, doc_id)
    task_id = task["id"]
    other = {"dev_tenant_id": TENANT_B}
    async with client_for(api_settings(**other)) as client:
        assert (await client.get(f"/review/tasks/{task_id}")).status_code == 404
        response = await client.post("/review/next", json={"reviewer": "rev-b"})
        assert response.json() == {"task": None}
    decide = {"generation": 1, "reviewer": "rev-b"}
    for action, body in (
        ("approve", decide),
        ("reject", {**decide, "reason": "x"}),
        ("edit", {**decide, "edits": [{"path": "total", "value": "5.00"}]}),
    ):
        response = await _post(client_for, f"/review/tasks/{task_id}/{action}", body, **other)
        assert response.status_code == 404, (action, response.text)
    assert _doc(admin_sql, doc_id) == ("needs_review", "ok", None, 1)
    assert _tasks(admin_sql, doc_id)[0]["status"] == "open"
    async with tenant_session(sessions_for("api"), TENANT_B) as session:
        query = select(review_tasks.c.id).where(review_tasks.c.id == task_id)
        assert (await session.execute(query)).all() == []


@pytest.mark.parametrize(
    ("role", "statement"),
    [
        ("validate", "UPDATE review_tasks SET status = 'approved'"),
        ("validate", "SELECT id FROM review_tasks"),
        (
            "api",
            "INSERT INTO review_tasks (tenant_id, document_id, generation, stage_run_id,"
            " validation_result_id) VALUES (:tenant, :doc, 1, :run, :verdict)",
        ),
        ("api", "UPDATE review_tasks SET document_id = :doc"),
        ("api", "UPDATE review_edits SET new_value = 'null'"),
        ("api", "DELETE FROM review_edits"),
        ("api", "DELETE FROM review_tasks"),
        ("deliver", "UPDATE review_tasks SET status = 'approved'"),
    ],
)
async def test_roles_cannot_change_what_they_only_read(
    role: str,
    statement: str,
    needs_review: NeedsReview,
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await needs_review()
    [task] = _tasks(admin_sql, doc_id)
    params = {
        "tenant": TENANT_A,
        "doc": doc_id,
        "run": task["stage_run_id"],
        "verdict": task["validation_result_id"],
    }
    with pytest.raises(DBAPIError, match="permission denied"):
        async with tenant_session(sessions_for(role), TENANT_A) as session, session.begin():
            await session.execute(text(statement), params)
