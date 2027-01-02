"""`GET /overview` (U13), against real Postgres: the caller's documents counted by position, by
stage status and by ADR 0012's status word, every known value present; nothing of another tenant
is counted; a request without a credential from off the loopback is refused, never answered with
the dev tenant's counts.

Every tenant and document here is made by the test."""

from collections.abc import Callable
from uuid import UUID, uuid4

import psycopg
import pytest

from intake_api.apikeys import create_key
from intake_api.dbadmin import libpq_dsn
from tests.conftest import ClientFor, Db, api_settings

pytestmark = pytest.mark.anyio

NewTenant = Callable[[], UUID]
REMOTE = ("192.168.1.20", 40000)  # not loopback: only a credential gets in


def _document(
    sql: psycopg.Connection,
    tenant: UUID,
    position: str = "received",
    stage_status: str = "ok",
    failed_stage: str | None = None,
) -> None:
    digest = uuid4().hex * 2
    sql.execute(
        "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes, sha256,"
        " object_key, position, stage_status, failed_stage, rejected_reason)"
        " VALUES (%s, 'upload', 'o.png', 'image/png', 10, %s, %s, %s, %s, %s, %s)",
        (
            tenant,
            digest,
            f"{tenant}/{digest}",
            position,
            stage_status,
            failed_stage,
            "unreadable" if position == "rejected" else None,
        ),
    )


async def test_counts_the_tenants_documents_by_position_status_and_word(
    client_for: ClientFor, new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    for _ in range(3):
        _document(admin_sql, tenant, "needs_review")
    _document(admin_sql, tenant, "received", "dead", "parse")
    _document(admin_sql, tenant, "parsed", "retrying", "extract")
    _document(admin_sql, tenant, "parsed", "waiting", "extract")
    _document(admin_sql, tenant, "rejected")
    _document(admin_sql, tenant, "delivered")
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        response = await client.get("/overview")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["tenant_id"] == str(tenant)
    assert body["documents"] == 8
    assert body["by_position"] == {
        "received": 1,
        "parsed": 2,
        "extracted": 0,
        "validated": 0,
        "needs_review": 3,
        "accepted": 0,
        "rejected": 1,
        "delivered": 1,
    }
    assert body["by_stage_status"] == {"ok": 5, "retrying": 1, "waiting": 1, "dead": 1}
    assert body["status_labels"] == {
        "Needs review": 3,
        "Failed": 1,
        "Retrying": 1,
        "Waiting": 1,
        "Rejected": 1,
        "Delivered": 1,
    }
    assert body["counted_at"]


async def test_an_empty_tenant_has_every_count_at_zero(
    client_for: ClientFor, new_tenant: NewTenant
) -> None:
    tenant = new_tenant()
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        body = (await client.get("/overview")).json()
    assert body["documents"] == 0
    assert set(body["by_position"].values()) == {0}
    assert set(body["by_stage_status"].values()) == {0}
    assert body["status_labels"] == {}


async def test_another_tenants_documents_are_never_counted(
    client_for: ClientFor, new_tenant: NewTenant, admin_sql: psycopg.Connection, db: Db
) -> None:
    mine, theirs = new_tenant(), new_tenant()
    _document(admin_sql, mine, "needs_review")
    for _ in range(4):
        _document(admin_sql, theirs, "needs_review")
    _document(admin_sql, theirs, "received", "dead", "parse")
    key, _ = create_key(libpq_dsn(db.url("migrator")), mine, "overview test")
    async with client_for(api_settings(dev_tenant_id=None), client=REMOTE) as client:
        response = await client.get("/overview", headers={"authorization": f"Bearer {key}"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["tenant_id"] == str(mine)
    assert body["documents"] == 1
    assert body["by_position"]["needs_review"] == 1
    assert body["by_stage_status"]["dead"] == 0


async def test_no_credential_off_the_loopback_is_refused(client_for: ClientFor) -> None:
    async with client_for(api_settings(), client=REMOTE) as client:
        response = await client.get("/overview")
    assert response.status_code in (401, 403)
    assert "by_position" not in response.text


# -- follow-up 303: review tasks counted as the review queue offers them ----------------------


def _id(sql: psycopg.Connection, query: str, params: tuple[object, ...]) -> UUID:
    row = sql.execute(query, params).fetchone()
    assert row is not None
    return UUID(str(row[0]))


def _review_document(
    sql: psycopg.Connection,
    tenant: UUID,
    *,
    generation: int = 1,
    task_generation: int | None = 1,
    validate_outcome: str = "succeeded",
    task_status: str = "open",
    claimed: str | None = None,
) -> None:
    """A document at needs_review with its extract and validate runs and, unless
    `task_generation` is None, one review task. `claimed` is a SQL interval ago."""
    digest = uuid4().hex * 2
    doc = _id(
        sql,
        "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes, sha256,"
        " object_key, position, generation) VALUES (%s, 'upload', 'o.png', 'image/png', 10,"
        " %s, %s, 'needs_review', %s) RETURNING id",
        (tenant, digest, f"{tenant}/{digest}", generation),
    )
    if task_generation is None:
        return
    extract = _id(
        sql,
        "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt, outcome,"
        " finished_at) VALUES (%s, %s, %s, 'extract', 1, 'succeeded', now()) RETURNING id",
        (tenant, doc, task_generation),
    )
    call = _id(
        sql,
        "INSERT INTO extraction_runs (tenant_id, document_id, generation, stage_run_id, provider,"
        " model_requested, model_served, input_mode, thinking, prompt_hash, schema_version,"
        " pipeline_version, output, outcome, latency_ms, cost_usd) VALUES (%s, %s, %s, %s,"
        " 'fake', 'fake-model:1', 'fake-model:1', 'text', false, %s, 'receipt-v2', 'test',"
        " '{}', 'valid', 1, 0) RETURNING id",
        (tenant, doc, task_generation, extract, "a" * 64),
    )
    check = _id(
        sql,
        "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt, outcome,"
        " finished_at) VALUES (%s, %s, %s, 'validate', 1, %s, now()) RETURNING id",
        (tenant, doc, task_generation, validate_outcome),
    )
    result = _id(
        sql,
        "INSERT INTO validation_results (tenant_id, document_id, generation, stage_run_id,"
        " extraction_run_id, rules_version, decision, verdict) VALUES (%s, %s, %s, %s, %s,"
        " 'rules-test', 'needs_review', '{}') RETURNING id",
        (tenant, doc, task_generation, check, call),
    )
    sql.execute(
        "INSERT INTO review_tasks (tenant_id, document_id, generation, stage_run_id,"
        " validation_result_id, status, claimed_by, claimed_at, decided_by, decided_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, now() - %s::interval, %s,"
        " CASE WHEN %s THEN NULL ELSE now() END)",
        (
            tenant,
            doc,
            task_generation,
            check,
            result,
            task_status,
            None if claimed is None else "user:someone",
            claimed,
            None if task_status == "open" else "user:someone",
            task_status == "open",
        ),
    )


async def test_review_tasks_are_counted_as_the_review_queue_offers_them(
    client_for: ClientFor, new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    tenant, other = new_tenant(), new_tenant()
    _review_document(admin_sql, tenant)  # free
    _review_document(admin_sql, tenant, claimed="1 minute")  # held by a reviewer
    _review_document(admin_sql, tenant, claimed="1 hour")  # its claim lapsed: free again
    # Negative: at needs_review, but with nothing the queue would offer.
    _review_document(admin_sql, tenant, task_generation=None)  # no task at all
    _review_document(admin_sql, tenant, validate_outcome="retrying")  # validate unfinished
    _review_document(admin_sql, tenant, generation=2)  # the task is an older generation's
    _review_document(admin_sql, tenant, task_status="approved")  # decided
    for _ in range(3):
        _review_document(admin_sql, other)  # another tenant's: never counted
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        body = (await client.get("/overview")).json()
    assert body["by_position"]["needs_review"] == 7
    assert body["review_tasks"] == {"open": 3, "free": 2}


async def test_an_empty_tenant_has_no_review_tasks(
    client_for: ClientFor, new_tenant: NewTenant
) -> None:
    async with client_for(api_settings(dev_tenant_id=new_tenant())) as client:
        body = (await client.get("/overview")).json()
    assert body["review_tasks"] == {"open": 0, "free": 0}
