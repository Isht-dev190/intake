"""Cross-tenant reads through every route the web app calls (follow-up 108), against real
Postgres: a person signed in to tenant A, forwarding their session as the Next.js server does
(`Authorization: Bearer ises_...`), asks for tenant B's documents, results, review tasks, stage
runs, model calls, eval panel and Drive connection, and gets 404 or A's own (empty) view, never
B's rows; B's writes are refused with 404 and change nothing. A session of B sees its own rows
through the same routes first, so an empty answer for A means RLS, not a seed nobody can read.

The routes are the ones `apps/web/src/lib/{api,review,runs}.ts` and
`apps/web/src/app/integrations/drive/drive-api.ts` call. The API runs with no dev tenant and the
client is not loopback, so only the session gets in. Every account and row here is made by the
test; the eval panel's table is project-level by design (no tenant column, migration 0024), so
the check there is that both tenants get the same answer."""

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest

from intake_api.app import create_app
from intake_api.dbadmin import libpq_dsn
from intake_api.drive import DriveRuntime, DriveSettings
from intake_api.sessions import create_user
from tests.conftest import Db, SecretUrl, api_settings

pytestmark = pytest.mark.anyio

REMOTE = ("192.168.1.20", 40000)  # not loopback: no dev tenant fallback
NewTenant = Callable[[], UUID]


@dataclass(frozen=True)
class Seeded:
    tenant: UUID
    document: UUID
    filename: str
    stage_run: UUID
    model_call: UUID
    provider: str
    task: UUID
    folder: str


def _one(sql: psycopg.Connection, query: str, params: tuple[Any, ...]) -> UUID:
    row = sql.execute(query, params).fetchone()
    assert row is not None
    return UUID(str(row[0]))


def _seed(sql: psycopg.Connection, tenant: UUID) -> Seeded:
    """A document at needs_review with its extract and validate runs, a model call, an open
    review task and a Drive connection, each with markers unique to this tenant."""
    marker = uuid4().hex[:10]
    filename, provider, folder = f"x-{marker}.png", f"p-{marker}", f"folder{marker}"
    sha = uuid4().hex * 2
    doc = _one(
        sql,
        "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes, sha256,"
        " object_key, position) VALUES (%s, 'upload', %s, 'image/png', 10, %s, %s,"
        " 'needs_review') RETURNING id",
        (tenant, filename, sha, f"{tenant}/{sha}"),
    )
    extract = _one(
        sql,
        "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt, outcome,"
        " finished_at) VALUES (%s, %s, 1, 'extract', 1, 'succeeded', now()) RETURNING id",
        (tenant, doc),
    )
    call = _one(
        sql,
        "INSERT INTO extraction_runs (tenant_id, document_id, generation, stage_run_id, provider,"
        " model_requested, model_served, input_mode, thinking, prompt_hash, schema_version,"
        " pipeline_version, output, outcome, latency_ms, cost_usd) VALUES (%s, %s, 1, %s, %s,"
        " 'fake-model:1', 'fake-model:1', 'text', false, %s, 'receipt-v2', 'test', %s, 'valid',"
        " 400, 0) RETURNING id",
        (tenant, doc, extract, provider, "a" * 64, json.dumps({"total": "12.50"})),
    )
    check = _one(
        sql,
        "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt, outcome,"
        " finished_at) VALUES (%s, %s, 1, 'validate', 1, 'succeeded', now()) RETURNING id",
        (tenant, doc),
    )
    verdict = {"version": "rules-test", "decision": "needs_review", "fields": {}, "rules": []}
    result = _one(
        sql,
        "INSERT INTO validation_results (tenant_id, document_id, generation, stage_run_id,"
        " extraction_run_id, rules_version, decision, verdict) VALUES (%s, %s, 1, %s, %s,"
        " 'rules-test', 'needs_review', %s) RETURNING id",
        (tenant, doc, check, call, json.dumps(verdict)),
    )
    task = _one(
        sql,
        "INSERT INTO review_tasks (tenant_id, document_id, generation, stage_run_id,"
        " validation_result_id) VALUES (%s, %s, 1, %s, %s) RETURNING id",
        (tenant, doc, check, result),
    )
    sql.execute(
        "INSERT INTO drive_connections (tenant_id, scope, folder_id, connected_by)"
        " VALUES (%s, 'https://www.googleapis.com/auth/drive.readonly', %s, 'dev')",
        (tenant, folder),
    )
    return Seeded(tenant, doc, filename, extract, call, provider, task, folder)


@asynccontextmanager
async def _web_api() -> AsyncIterator[httpx.AsyncClient]:
    """The API as the web server reaches it, with Drive configured as absent (no client file is
    read) and no dev tenant."""
    app = create_app(api_settings(dev_tenant_id=None))
    app.state.drive = DriveRuntime(DriveSettings(), None)
    transport = httpx.ASGITransport(app=app, client=REMOTE)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client,
    ):
        yield client


async def _session(client: httpx.AsyncClient, migrator: str, tenant: UUID) -> dict[str, str]:
    email, password = f"x-{uuid4().hex[:10]}@example.test", uuid4().hex
    create_user(migrator, tenant, email, password)
    body = {"workspace": str(tenant), "email": email, "password": password, "transport": "token"}
    response = await client.post("/auth/sessions", json=body)
    assert response.status_code == 201, response.text
    return {"authorization": f"Bearer {response.json()['token']}"}


def _markers(s: Seeded) -> list[str]:
    return [str(s.document), s.filename, str(s.stage_run), str(s.model_call), s.provider]


# The web app's reads: path and query, as lib/api.ts, lib/runs.ts and lib/review.ts send them.
LISTS = (
    "/documents?limit=200",
    "/review/tasks?limit=200",
    "/runs/stages?limit=200",
    "/runs/models?limit=200",
    "/runs/summary?hours=24",
    "/integrations/google-drive",
)


@pytest.fixture
def migrator(db: Db) -> str:
    return SecretUrl(libpq_dsn(db.url("migrator")))


async def test_a_session_reads_none_of_another_tenants_rows_through_the_web_routes(
    new_tenant: NewTenant, admin_sql: psycopg.Connection, migrator: str
) -> None:
    mine, theirs = _seed(admin_sql, new_tenant()), _seed(admin_sql, new_tenant())
    async with _web_api() as client:
        me = await _session(client, migrator, mine.tenant)
        them = await _session(client, migrator, theirs.tenant)

        # Control: each session sees its own rows through every list route.
        for headers, own in ((me, mine), (them, theirs)):
            for path in LISTS:
                response = await client.get(path, headers=headers)
                assert response.status_code == 200, (path, response.text)
            seen = {
                "documents": (await client.get(LISTS[0], headers=headers)).text,
                "tasks": (await client.get(LISTS[1], headers=headers)).text,
                "stages": (await client.get(LISTS[2], headers=headers)).text,
                "models": (await client.get(LISTS[3], headers=headers)).text,
                "summary": (await client.get(LISTS[4], headers=headers)).text,
                "drive": (await client.get(LISTS[5], headers=headers)).text,
            }
            assert str(own.document) in seen["documents"] and own.filename in seen["documents"]
            assert str(own.task) in seen["tasks"]
            assert str(own.stage_run) in seen["stages"]
            assert str(own.model_call) in seen["models"]
            assert own.provider in seen["summary"]
            assert own.folder in seen["drive"]

        # A's lists, filters and the identity answer hold nothing of B's.
        for path in (
            *LISTS,
            f"/review/tasks?document_id={theirs.document}",
            f"/runs/models?provider={theirs.provider}",
            "/whoami",
        ):
            response = await client.get(path, headers=me)
            assert response.status_code == 200, (path, response.text)
            for marker in (*_markers(theirs), str(theirs.task), theirs.folder, str(theirs.tenant)):
                assert marker not in response.text, (path, marker)
        filtered = await client.get(f"/review/tasks?document_id={theirs.document}", headers=me)
        assert filtered.json() == {"items": [], "next_before": None}
        assert (await client.get("/whoami", headers=me)).json()["tenant_id"] == str(mine.tenant)

        # B's rows by ID: 404, the same answer as for an ID that doesn't exist.
        for path in (
            "/documents/{}",
            "/documents/{}/result",
            "/review/tasks/{}",
        ):
            own_id = theirs.task if path.startswith("/review") else theirs.document
            response = await client.get(path.format(own_id), headers=me)
            assert response.status_code == 404, (path, response.text)
            missing = await client.get(path.format(uuid4()), headers=me)
            assert (missing.status_code, missing.json()) == (404, response.json())
            for marker in _markers(theirs):
                assert marker not in response.text

        # The eval panel is project-level: both tenants get the same answer.
        mine_evals = await client.get("/runs/evals?limit=100", headers=me)
        their_evals = await client.get("/runs/evals?limit=100", headers=them)
        assert mine_evals.status_code == their_evals.status_code == 200
        assert mine_evals.json() == their_evals.json()
        for marker in _markers(theirs):
            assert marker not in mine_evals.text


async def test_a_session_changes_none_of_another_tenants_rows_through_the_web_routes(
    new_tenant: NewTenant, admin_sql: psycopg.Connection, migrator: str
) -> None:
    mine, theirs = _seed(admin_sql, new_tenant()), _seed(admin_sql, new_tenant())

    def state() -> tuple[Any, ...]:
        doc = admin_sql.execute(
            "SELECT position, stage_status, generation, updated_at FROM documents WHERE id = %s",
            (theirs.document,),
        ).fetchone()
        task = admin_sql.execute(
            "SELECT status, claimed_by, corrected_output, updated_at FROM review_tasks"
            " WHERE id = %s",
            (theirs.task,),
        ).fetchone()
        edits = admin_sql.execute(
            "SELECT count(*) FROM review_edits WHERE task_id = %s", (theirs.task,)
        ).fetchone()
        return doc, task, edits

    before = state()
    async with _web_api() as client:
        me = await _session(client, migrator, mine.tenant)
        writes = (
            (f"/documents/{theirs.document}/retry", {"generation": 1}),
            (
                f"/documents/{theirs.document}/reprocess",
                {"from_position": "received", "generation": 1},
            ),
            (
                f"/review/tasks/{theirs.task}/edit",
                {"generation": 1, "edits": [{"path": "total", "value": "1.00"}]},
            ),
            (f"/review/tasks/{theirs.task}/approve", {"generation": 1}),
            (f"/review/tasks/{theirs.task}/reject", {"generation": 1, "reason": "not mine"}),
        )
        for path, body in writes:
            response = await client.post(path, json=body, headers=me)
            assert response.status_code == 404, (path, response.text)
            for marker in _markers(theirs):
                assert marker not in response.text
        # Fetch-next claims A's own task, never B's.
        claimed = await client.post("/review/next", json={}, headers=me)
        assert claimed.status_code == 200, claimed.text
        assert claimed.json()["task"]["task"]["id"] == str(mine.task)
        again = await client.post("/review/next", json={}, headers=me)
        assert again.status_code == 200, again.text
        detail = again.json()["task"]
        # A's own task again (its claim refreshed), or none: never B's.
        assert detail is None or detail["task"]["id"] == str(mine.task)
    assert state() == before
