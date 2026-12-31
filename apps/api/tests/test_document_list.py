"""`GET /documents` (follow-ups 15 and 91): keyset pages over documents that share one
timestamp, the `position` and `stage_status` filters applied before a page is cut, and the
indexes that serve each order (EXPLAIN as `api` under RLS); and the retry and reprocess queue
handling of follow-up 22. Against real Postgres."""

from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import Select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DBAPIError

from intake_api.documents import list_query
from intake_api.queue import enqueue
from intake_api.tenancy import tenant_session
from tests.conftest import ClientFor, SessionsFor, api_settings

pytestmark = pytest.mark.anyio

NewTenant = Callable[[], UUID]


def _insert(
    admin: psycopg.Connection,
    tenant: UUID,
    count: int,
    *,
    position: str = "received",
    stage_status: str = "ok",
    generation: int = 1,
) -> list[str]:
    """`count` documents in one transaction, so they share `created_at` (now())."""
    failed = None if stage_status == "ok" else "parse"
    rejected = "test" if position == "rejected" else None
    ids: list[str] = []
    with admin.transaction():
        for _ in range(count):
            digest = uuid4().hex * 2
            row = admin.execute(
                "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes,"
                " sha256, object_key, position, stage_status, failed_stage, rejected_reason,"
                " generation) VALUES (%s, 'upload', 'r.png', 'image/png', 1, %s, %s, %s, %s, %s,"
                " %s, %s) RETURNING id",
                (
                    tenant,
                    digest,
                    f"{tenant}/{digest}",
                    position,
                    stage_status,
                    failed,
                    rejected,
                    generation,
                ),
            ).fetchone()
            assert row is not None
            ids.append(str(row[0]))
    return ids


async def _all_pages(
    client: httpx.AsyncClient, limit: int, **filters: str
) -> tuple[list[str], list[int]]:
    seen: list[str] = []
    sizes: list[int] = []
    cursor = None
    while True:
        params: dict[str, Any] = {"limit": limit, **filters}
        if cursor:
            params["before"] = cursor
        response = await client.get("/documents", params=params)
        assert response.status_code == 200, response.text
        page = response.json()
        seen += [d["id"] for d in page["items"]]
        sizes.append(len(page["items"]))
        cursor = page["next_before"]
        if cursor is None:
            return seen, sizes


async def test_documents_sharing_a_timestamp_page_without_gaps_or_repeats(
    client_for: ClientFor, new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    ids = _insert(admin_sql, tenant, 7)
    stamps = admin_sql.execute(
        "SELECT count(DISTINCT created_at) FROM documents WHERE tenant_id = %s", (tenant,)
    ).fetchone()
    assert stamps == (1,)  # one timestamp: only the id orders them
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        seen, sizes = await _all_pages(client, 2)
    assert seen == sorted(ids, key=UUID, reverse=True)
    assert sizes == [2, 2, 2, 1]


async def test_filters_apply_before_the_page_is_cut(
    client_for: ClientFor, new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    dead = _insert(admin_sql, tenant, 3, stage_status="dead")
    review = _insert(admin_sql, tenant, 2, position="needs_review")
    _insert(admin_sql, tenant, 5)  # newer, matching neither filter
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        failed, sizes = await _all_pages(client, 2, stage_status="dead")
        assert failed == sorted(dead, key=UUID, reverse=True) and sizes == [2, 1]
        needs_review, _ = await _all_pages(client, 1, position="needs_review")
        assert sorted(needs_review) == sorted(review)
        both, _ = await _all_pages(client, 5, position="received", stage_status="dead")
        assert sorted(both) == sorted(dead)
        none, _ = await _all_pages(client, 5, position="delivered")
        assert none == []
        # 6.6: by source (every document here came in by upload).
        uploads, _ = await _all_pages(client, 20, source="upload")
        assert len(uploads) == 10
        emails, _ = await _all_pages(client, 5, source="email")
        assert emails == []
        # Negative: values outside the column's states are refused, not ignored.
        for params in ({"position": "nowhere"}, {"stage_status": "lost"}, {"source": "fax"}):
            assert (await client.get("/documents", params=params)).status_code == 422


def _sql(query: Select[Any]) -> str:
    dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    compiled = query.compile(dialect=dialect, compile_kwargs={"literal_binds": True})
    return str(compiled)


_PAGES = [
    ({}, "documents_inbox"),
    ({"position": "needs_review"}, "documents_inbox_position"),
    ({"stage_status": "dead"}, "documents_inbox_stage_status"),
    ({"source": "email"}, "documents_inbox_source"),  # migration 0035
]


@pytest.mark.parametrize(("filters", "index"), _PAGES)
async def test_each_list_order_is_read_from_its_index_under_rls(
    sessions_for: SessionsFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    filters: dict[str, str],
    index: str,
) -> None:
    """As `api`, with sequential scans and sorts priced out, the page is read in order from its
    migration 0017 index with no Sort; that the planner prefers it at realistic volume is not
    measured. On an empty tenant the general inbox index with a filter costs the same as the
    filtered index, so the choice was arbitrary (it failed on CI): the tenant gets rows that
    match neither filter and the table fresh statistics, which makes the filtered index cheaper."""
    tenant = new_tenant()
    _insert(admin_sql, tenant, 200, position="parsed")
    admin_sql.execute("ANALYZE documents")
    query = _sql(
        list_query(
            51,
            position=filters.get("position"),
            stage_status=filters.get("stage_status"),
            source=filters.get("source"),
        )
    )
    async with tenant_session(sessions_for("api"), tenant) as session, session.begin():
        for setting in ("enable_seqscan", "enable_sort", "enable_incremental_sort"):
            await session.execute(text(f"SET LOCAL {setting} = off"))
        plan = "\n".join((await session.execute(text("EXPLAIN " + query))).scalars())
    assert "Sort" not in plan, plan
    assert f" using {index} on documents" in plan, plan


# -- follow-up 22: retry and reprocess against the queue --------------------------------------


def _jobs(admin: psycopg.Connection, doc_id: str) -> list[tuple[str, int, str]]:
    rows = admin.execute(
        "SELECT task_name, (args->>'generation')::int, status::text FROM procrastinate_jobs"
        " WHERE args->>'document_id' = %s ORDER BY id",
        (doc_id,),
    ).fetchall()
    return [(str(r[0]), int(r[1]), str(r[2])) for r in rows]


async def _enqueue(sessions_for: SessionsFor, tenant: UUID, doc_id: str, stage: str) -> int:
    async with tenant_session(sessions_for("api"), tenant) as session, session.begin():
        job = await enqueue(session, stage, UUID(doc_id), 1)
    assert job is not None
    return job


async def test_a_retry_with_its_stage_still_queued_is_409_and_changes_nothing(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
) -> None:
    tenant = new_tenant()
    [doc_id] = _insert(admin_sql, tenant, 1, stage_status="dead")
    job = await _enqueue(sessions_for, tenant, doc_id, "parse")  # a queue retry left over
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        refused = await client.post(f"/documents/{doc_id}/retry", json={"generation": 1})
        assert refused.status_code == 409, refused.text
        state = admin_sql.execute(
            "SELECT stage_status, failed_stage FROM documents WHERE id = %s", (doc_id,)
        ).fetchone()
        assert state == ("dead", "parse")  # rolled back with the refused enqueue
        assert _jobs(admin_sql, doc_id) == [("intake.parse", 1, "todo")]
        # Once that job is gone, the retry goes through and queues its own.
        admin_sql.execute(
            "UPDATE procrastinate_jobs SET status = 'cancelled' WHERE id = %s", (job,)
        )
        retried = await client.post(f"/documents/{doc_id}/retry", json={"generation": 1})
        assert retried.status_code == 200, retried.text
    assert _jobs(admin_sql, doc_id)[-1] == ("intake.parse", 1, "todo")


async def test_a_reprocess_cancels_the_old_generations_waiting_job(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
) -> None:
    tenant, other = new_tenant(), new_tenant()
    [doc_id] = _insert(admin_sql, tenant, 1, position="parsed")
    [their_doc] = _insert(admin_sql, other, 1, position="parsed")
    job = await _enqueue(sessions_for, tenant, doc_id, "extract")
    await _enqueue(sessions_for, other, their_doc, "extract")
    # A queue retry scheduled minutes ahead, holding the document's `ordered` lock.
    admin_sql.execute(
        "UPDATE procrastinate_jobs SET scheduled_at = now() + interval '5 minutes' WHERE id = %s",
        (job,),
    )
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        response = await client.post(
            f"/documents/{doc_id}/reprocess", json={"from_position": "received", "generation": 1}
        )
    assert response.status_code == 200, response.text
    assert _jobs(admin_sql, doc_id) == [
        ("intake.extract", 1, "cancelled"),
        ("intake.parse", 2, "todo"),
    ]
    # Negative: another tenant's job for its own document is untouched.
    assert _jobs(admin_sql, their_doc) == [("intake.extract", 1, "todo")]


async def test_the_cancel_function_needs_the_current_generation_and_leaves_running_jobs(
    new_tenant: NewTenant, admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    tenant = new_tenant()
    [doc_id] = _insert(admin_sql, tenant, 1, position="parsed", generation=2)
    async with tenant_session(sessions_for("api"), tenant) as session, session.begin():
        await enqueue(session, "extract", UUID(doc_id), 2)
    admin_sql.execute(
        "UPDATE procrastinate_jobs SET args = jsonb_set(args, '{generation}', '1'),"
        " status = 'doing' WHERE args->>'document_id' = %s",
        (doc_id,),
    )  # a running job of generation 1
    cancel = text("SELECT intake_cancel_superseded_jobs(:d, :g)")
    async with tenant_session(sessions_for("api"), tenant) as session, session.begin():
        assert (await session.execute(cancel, {"d": doc_id, "g": 2})).scalar_one() == 0
    assert _jobs(admin_sql, doc_id) == [("intake.extract", 1, "doing")]
    # Negative: not the current generation, or another tenant's document: refused.
    for as_tenant, generation in ((tenant, 3), (new_tenant(), 2)):
        with pytest.raises(DBAPIError, match="no document"):
            async with tenant_session(sessions_for("api"), as_tenant) as s, s.begin():
                await s.execute(cancel, {"d": doc_id, "g": generation})
