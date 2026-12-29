"""The read-only review task list, `GET /review/tasks` (follow-up 125), against real Postgres:
documents go through the real parse, extract and validate stages to `needs_review`."""

import json
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.dialects import postgresql

from intake_api.review import list_tasks_query
from intake_api.tenancy import tenant_session
from tests.conftest import TENANT_B, ClientFor, Db, SessionsFor, api_settings
from tests.test_export_recorded import (
    DATASET_NAME,
    PUBLIC,
    REJECTION,
    _document,
    _extracted,
    _options,
    clean_public_samples,  # noqa: F401 (fixture)
    export,
    exporter_settings,
)
from tests.test_extract import extract_for, parsed  # noqa: F401 (fixtures)
from tests.test_parse import new_upload, runner_for  # noqa: F401 (fixtures)
from tests.test_review import NeedsReview, _claimed, _empty_queue, _post, needs_review  # noqa: F401
from tests.test_validate import extracted, validator  # noqa: F401 (fixtures)

pytestmark = pytest.mark.anyio


async def _list(client_for: ClientFor, **params: Any) -> Any:
    async with client_for(api_settings(**params.pop("settings", {}))) as client:
        response = await client.get("/review/tasks", params=params)
    return response


async def test_the_list_pages_newest_first_and_shows_edits_and_decisions(
    needs_review: NeedsReview,  # noqa: F811
    client_for: ClientFor,
) -> None:
    first, second = await needs_review(), await needs_review()
    task_id = await _claimed(client_for, first)
    edited = await _post(
        client_for,
        f"/review/tasks/{task_id}/edit",
        {"generation": 1, "reviewer": "rev-a", "edits": [{"path": "total", "value": "5.00"}]},
    )
    assert edited.status_code == 200, edited.text
    approved = await _post(
        client_for, f"/review/tasks/{task_id}/approve", {"generation": 1, "reviewer": "rev-a"}
    )
    assert approved.status_code == 200, approved.text

    page = await _list(client_for, limit=1)
    assert page.status_code == 200, page.text
    body = page.json()
    assert len(body["items"]) == 1 and body["next_before"] is not None
    newest = body["items"][0]
    assert newest["document_id"] == str(second)
    assert (newest["status"], newest["corrected"], newest["edits"]) == ("open", False, 0)
    assert newest["claimed_by"] is None  # listing claimed nothing

    older = (await _list(client_for, limit=1, before=body["next_before"])).json()["items"][0]
    assert older["document_id"] == str(first)
    assert (older["status"], older["corrected"], older["edits"]) == ("approved", True, 1)
    assert older["decided_by"] == "rev-a"

    # Filters apply before the page is cut.
    open_ids = {i["document_id"] for i in (await _list(client_for, status="open")).json()["items"]}
    assert str(second) in open_ids and str(first) not in open_ids
    one_doc = (await _list(client_for, document_id=str(first), generation=1)).json()["items"]
    assert [i["id"] for i in one_doc] == [task_id]
    assert (await _list(client_for, document_id=str(first), generation=2)).json()["items"] == []


async def test_another_tenant_lists_none_of_these_tasks(
    needs_review: NeedsReview,  # noqa: F811
    client_for: ClientFor,
) -> None:
    doc_id = await needs_review()
    response = await _list(
        client_for, document_id=str(doc_id), settings={"dev_tenant_id": TENANT_B}
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"items": [], "next_before": None}


@pytest.mark.parametrize(
    "params",
    [{"before": "not-a-cursor"}, {"status": "claimed"}, {"limit": 0}, {"generation": 0}],
)
async def test_a_bad_query_is_a_422(client_for: ClientFor, params: dict[str, Any]) -> None:
    response = await _list(client_for, **params)
    assert response.status_code == 422


# -- the showcase export carries review tasks without reviewer names (follow-up 125) ---------


@pytest.mark.usefixtures("clean_public_samples")
async def test_the_export_carries_review_tasks_and_edits_but_no_reviewer(
    db: Db, admin_sql: psycopg.Connection
) -> None:
    """Before the fix the snapshot's `review` was `{"exported": false}` and held no task. The
    export reads public-samples as the `exporter` role (follow-up 123)."""
    tenant = PUBLIC
    doc = _document(admin_sql, tenant, DATASET_NAME, "rejected", REJECTION)
    _extracted(admin_sql, tenant, doc)
    reviewer = f"user:{uuid4().hex[:12]}"
    validate_run, verdict = admin_sql.execute(
        "SELECT stage_run_id, id FROM validation_results WHERE document_id = %s", (doc,)
    ).fetchone() or (None, None)
    task = admin_sql.execute(
        "INSERT INTO review_tasks (tenant_id, document_id, generation, stage_run_id,"
        " validation_result_id, status, claimed_by, claimed_at, corrected_output, decided_by,"
        " decided_at, reason) VALUES (%s, %s, 1, %s, %s, 'rejected', %s, now(), %s, %s, now(),"
        " %s) RETURNING id",
        (
            tenant,
            doc,
            validate_run,
            verdict,
            reviewer,
            json.dumps({"total": "13.00", "line_items": []}),
            reviewer,
            REJECTION,
        ),
    ).fetchone()
    assert task is not None
    admin_sql.execute(
        "INSERT INTO review_edits (tenant_id, task_id, field_path, old_value, new_value, editor)"
        " VALUES (%s, %s, 'total', '\"12.50\"', '\"13.00\"', %s)",
        (tenant, task[0], reviewer),
    )
    async with export.exporter_client(exporter_settings(db)) as client:
        snapshot = await export.export_snapshot(client, _options())

    text = json.dumps(snapshot)
    assert reviewer not in text and REJECTION not in text
    [exported] = snapshot["review"]["tasks"]
    assert (exported["id"], exported["document_id"]) == (str(task[0]), str(doc))
    assert (exported["status"], exported["corrected"]) == ("rejected", True)
    assert [(e["field_path"], e["old_value"], e["new_value"]) for e in exported["edits"]] == [
        ("total", "12.50", "13.00")
    ]
    dropped = snapshot["stripped"]["dropped_fields"]
    assert {"claimed_by", "claimed_at", "decided_by", "reason"} <= set(dropped["review_tasks"])
    assert "editor" in dropped["review_edits"]
    export.validate_snapshot(snapshot)
    # A task naming its reviewer is refused by the schema check.
    snapshot["review"]["tasks"][0]["decided_by"] = reviewer
    with pytest.raises(export.SnapshotError):
        export.validate_snapshot(snapshot)


@pytest.mark.parametrize("task_status", [None, "accepted", "rejected"])
async def test_the_list_is_read_in_order_from_its_index_for_any_status(
    sessions_for: SessionsFor, new_tenant: Callable[[], UUID], task_status: str | None
) -> None:
    """Follow-up 165: as `api` under RLS, with sequential scans and sorts priced out, a page of
    the tenant-wide list, or of a status other than `open`, is read in order from migration
    0033's `review_tasks_list` with no Sort (`review_tasks_open` holds open tasks only). That
    the planner prefers it at realistic volume is not measured."""
    dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    query = str(
        list_tasks_query(51, task_status=task_status).compile(
            dialect=dialect, compile_kwargs={"literal_binds": True}
        )
    )
    async with tenant_session(sessions_for("api"), new_tenant()) as session, session.begin():
        for setting in ("enable_seqscan", "enable_sort", "enable_incremental_sort"):
            await session.execute(text(f"SET LOCAL {setting} = off"))
        plan = "\n".join((await session.execute(text("EXPLAIN " + query))).scalars())
    assert "Sort" not in plan, plan
    assert " using review_tasks_list on review_tasks" in plan, plan
