"""Runs and logs read API (S4.6): stage runs, model calls and the summary, tenant-scoped, with
filters, keyset pages and figures computed from the rows."""

from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from sqlalchemy import text

from intake_api.tenancy import tenant_session
from tests.conftest import ClientFor, SessionsFor, api_settings

pytestmark = pytest.mark.anyio

NewTenant = Callable[[], UUID]


def _document(sql: psycopg.Connection, tenant: UUID, name: str = "runs.pdf") -> UUID:
    row = sql.execute(
        "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes, sha256,"
        " object_key) VALUES (%s, 'upload', %s, 'application/pdf', 10, %s, %s) RETURNING id",
        (tenant, name, "1" * 64, f"{tenant}/{'1' * 64}"),
    ).fetchone()
    assert row is not None
    return UUID(str(row[0]))


def _stage_run(
    sql: psycopg.Connection,
    tenant: UUID,
    doc: UUID,
    *,
    stage: str = "parse",
    attempt: int = 1,
    outcome: str = "succeeded",
    error_class: str | None = None,
    hours_ago: float = 1,
    duration_ms: int | None = 1000,
) -> UUID:
    """A stage run that started `hours_ago` and took `duration_ms` (None: still running)."""
    row = sql.execute(
        "INSERT INTO stage_runs (tenant_id, document_id, generation, stage, attempt, outcome,"
        " error_class, started_at, finished_at)"
        " SELECT %(t)s, %(d)s, 1, %(stage)s, %(attempt)s, %(outcome)s, %(error)s, s,"
        "   s + %(ms)s * interval '1 millisecond'"
        " FROM (SELECT now() - %(h)s * interval '1 hour' AS s) w RETURNING id",
        {
            "t": tenant,
            "d": doc,
            "stage": stage,
            "attempt": attempt,
            "outcome": outcome,
            "error": error_class,
            "h": hours_ago,
            "ms": duration_ms,
        },
    ).fetchone()
    assert row is not None
    return UUID(str(row[0]))


def _model_call(
    sql: psycopg.Connection,
    tenant: UUID,
    doc: UUID,
    run: UUID,
    *,
    outcome: str = "valid",
    provider: str = "fake",
    latency_ms: int | None = 500,
    tokens: tuple[int, int] | None = (100, 20),
    cost: str = "0",
    hours_ago: float = 1,
) -> UUID:
    row = sql.execute(
        "INSERT INTO extraction_runs (tenant_id, document_id, generation, stage_run_id, provider,"
        " model_requested, model_served, input_mode, thinking, prompt_hash, schema_version,"
        " pipeline_version, output, outcome, error_class, input_tokens, output_tokens,"
        " latency_ms, cost_usd, created_at)"
        " VALUES (%(t)s, %(d)s, 1, %(run)s, %(provider)s, 'fake-model:1', 'fake-model:1', 'text',"
        " false, %(hash)s, 'receipt-v1', 'test', %(output)s, %(outcome)s, %(error)s, %(itok)s,"
        " %(otok)s, %(lat)s, %(cost)s, now() - %(h)s * interval '1 hour') RETURNING id",
        {
            "t": tenant,
            "d": doc,
            "run": run,
            "provider": provider,
            "hash": "a" * 64,
            "output": '{"total": "1.00"}' if outcome == "valid" else None,
            "outcome": outcome,
            "error": None if outcome == "valid" else "SchemaError",
            "itok": tokens[0] if tokens else None,
            "otok": tokens[1] if tokens else None,
            "lat": latency_ms,
            "cost": cost,
            "h": hours_ago,
        },
    ).fetchone()
    assert row is not None
    return UUID(str(row[0]))


async def _get(client: httpx.AsyncClient, path: str, **params: Any) -> Any:
    response = await client.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def test_stage_runs_are_listed_newest_first_with_their_duration(
    client_for: ClientFor, new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    doc = _document(admin_sql, tenant, "newest.pdf")
    old = _stage_run(admin_sql, tenant, doc, stage="parse", hours_ago=3, duration_ms=1500)
    running = _stage_run(
        admin_sql, tenant, doc, stage="extract", outcome="running", duration_ms=None
    )
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        body = await _get(client, "/runs/stages")
    assert [i["id"] for i in body["items"]] == [str(running), str(old)]
    assert body["next_before"] is None
    first, second = body["items"]
    assert (first["stage"], first["outcome"], first["duration_ms"]) == ("extract", "running", None)
    assert first["finished_at"] is None
    assert second["duration_ms"] == pytest.approx(1500)
    assert (second["filename"], second["document_id"]) == ("newest.pdf", str(doc))


async def test_stage_runs_filter_by_stage_and_outcome(
    client_for: ClientFor, new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    _stage_run(admin_sql, tenant, doc, stage="parse")
    retried = _stage_run(
        admin_sql, tenant, doc, stage="extract", outcome="retrying", error_class="TimeoutError"
    )
    done = _stage_run(admin_sql, tenant, doc, stage="extract", attempt=2, hours_ago=0.5)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        extract = await _get(client, "/runs/stages", stage="extract")
        failed = await _get(client, "/runs/stages", stage="extract", outcome="retrying")
        none = await _get(client, "/runs/stages", stage="validate")
    assert [i["id"] for i in extract["items"]] == [str(done), str(retried)]
    assert [(i["id"], i["error_class"]) for i in failed["items"]] == [
        (str(retried), "TimeoutError")
    ]
    assert none == {"items": [], "next_before": None}


async def test_stage_run_pages_cover_every_run_once(
    client_for: ClientFor, new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    made = [_stage_run(admin_sql, tenant, doc, attempt=n, hours_ago=n) for n in range(1, 6)]
    seen: list[str] = []
    pages = 0
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        params: dict[str, Any] = {"limit": 2}
        while True:
            body = await _get(client, "/runs/stages", **params)
            pages += 1
            seen += [i["id"] for i in body["items"]]
            if body["next_before"] is None:
                break
            params["before"] = body["next_before"]
    assert seen == [str(r) for r in made]  # newest (1 hour ago) first
    assert pages == 3


async def test_another_tenants_runs_are_not_visible(
    client_for: ClientFor, new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    owner, other = new_tenant(), new_tenant()
    doc = _document(admin_sql, owner)
    run = _stage_run(admin_sql, owner, doc, stage="extract")
    _model_call(admin_sql, owner, doc, run)
    async with client_for(api_settings(dev_tenant_id=other)) as client:
        stages = await _get(client, "/runs/stages")
        models = await _get(client, "/runs/models")
        summary = await _get(client, "/runs/summary")
    assert stages["items"] == [] and models["items"] == []
    assert (summary["counts"], summary["durations"], summary["models"]) == ([], [], [])
    async with client_for(api_settings(dev_tenant_id=owner)) as client:
        assert len((await _get(client, "/runs/models"))["items"]) == 1


async def test_an_empty_tenant_gets_empty_pages_and_an_empty_summary(
    client_for: ClientFor, new_tenant: NewTenant
) -> None:
    async with client_for(api_settings(dev_tenant_id=new_tenant())) as client:
        assert await _get(client, "/runs/stages") == {"items": [], "next_before": None}
        assert await _get(client, "/runs/models") == {"items": [], "next_before": None}
        summary = await _get(client, "/runs/summary", hours=6)
    assert summary["window_hours"] == 6
    assert (summary["counts"], summary["durations"], summary["models"]) == ([], [], [])
    assert summary["window_start"] < summary["window_end"]
    assert isinstance(summary["providers"], list)


async def test_the_summary_carries_the_provider_pauses(
    client_for: ClientFor, new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    """Follow-up 105: provider health is global, so every tenant's summary shows it; an entry
    carries the state, the pause's end and an error class, never a provider message."""
    name = f"runs-{uuid4().hex[:10]}"
    admin_sql.execute(
        "INSERT INTO provider_pauses (provider, consecutive_failures, pauses, paused_until,"
        " reason, probe_token, probe_until) VALUES (%s, 3, 2, now() - interval '5 seconds',"
        " 'ProviderUnavailableError 429', gen_random_uuid(), now() + interval '1 minute')",
        (name,),
    )
    try:
        async with client_for(api_settings(dev_tenant_id=new_tenant())) as client:
            summary = await _get(client, "/runs/summary")
        [entry] = [p for p in summary["providers"] if p["provider"] == name]
        assert entry["state"] == "probing"
        assert entry["reason"] == "ProviderUnavailableError 429"
        assert set(entry) == {"provider", "state", "paused_until", "reason"}
    finally:
        admin_sql.execute("DELETE FROM provider_pauses WHERE provider = %s", (name,))


async def test_summary_counts_and_percentiles_come_from_the_rows_in_the_window(
    client_for: ClientFor, new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    for attempt, ms in enumerate((1000, 2000, 3000, 4000), start=1):
        _stage_run(admin_sql, tenant, doc, stage="parse", attempt=attempt, duration_ms=ms)
    # Counted, but not in the durations: only succeeded runs are timed.
    _stage_run(admin_sql, tenant, doc, stage="parse", attempt=5, outcome="dead", duration_ms=9)
    # Outside a 24-hour window.
    _stage_run(admin_sql, tenant, doc, stage="parse", attempt=6, hours_ago=48, duration_ms=99999)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        day = await _get(client, "/runs/summary", hours=24)
        week = await _get(client, "/runs/summary", hours=24 * 7)
    assert day["counts"] == [
        {"stage": "parse", "outcome": "dead", "count": 1},
        {"stage": "parse", "outcome": "succeeded", "count": 4},
    ]
    [parse] = day["durations"]
    # percentile_cont over 1000..4000 ms: p50 halfway between 2000 and 3000; p95 at 2.85 of 3.
    assert parse["runs"] == 4
    assert parse["p50_ms"] == pytest.approx(2500)
    assert parse["p95_ms"] == pytest.approx(3850)
    assert week["counts"][1] == {"stage": "parse", "outcome": "succeeded", "count": 5}
    assert week["durations"][0]["runs"] == 5


async def test_model_calls_are_listed_without_output_and_totalled(
    client_for: ClientFor, new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    run = _stage_run(admin_sql, tenant, doc, stage="extract")
    valid = _model_call(admin_sql, tenant, doc, run, latency_ms=400, cost="0.001500")
    try:
        invalid = _model_call(
            admin_sql, tenant, doc, run, outcome="invalid", latency_ms=600, tokens=None, hours_ago=2
        )
        other = _model_call(admin_sql, tenant, doc, run, provider="other", hours_ago=3)
        async with client_for(api_settings(dev_tenant_id=tenant)) as client:
            calls = await _get(client, "/runs/models")
            only_invalid = await _get(client, "/runs/models", outcome="invalid")
            only_other = await _get(client, "/runs/models", provider="other")
            summary = await _get(client, "/runs/summary")
        assert [c["id"] for c in calls["items"]] == [str(valid), str(invalid), str(other)]
        first = calls["items"][0]
        assert "output" not in first
        assert (first["provider"], first["model_served"], first["prompt_hash"]) == (
            "fake",
            "fake-model:1",
            "a" * 64,
        )
        assert (first["input_tokens"], first["output_tokens"], first["cost_usd"]) == (
            100,
            20,
            "0.001500",
        )
        assert [c["id"] for c in only_invalid["items"]] == [str(invalid)]
        assert [c["id"] for c in only_other["items"]] == [str(other)]
        fake = next(m for m in summary["models"] if m["provider"] == "fake")
        assert (fake["calls"], fake["valid"], fake["latency_runs"]) == (2, 1, 2)
        # Token sums over the calls that recorded tokens; the invalid call recorded none.
        assert (fake["input_tokens"], fake["output_tokens"]) == (100, 20)
        assert fake["cost_usd"] == "0.001500"
        assert fake["p50_latency_ms"] == pytest.approx(500)
    finally:
        # Today's spend is global (`intake_model_spend_today`): leave none behind, or the $0
        # per-day cap refuses every later extract test in this database.
        admin_sql.execute("DELETE FROM extraction_runs WHERE document_id = %s", (doc,))


async def test_bad_filters_cursors_and_windows_are_refused(
    client_for: ClientFor, new_tenant: NewTenant
) -> None:
    async with client_for(api_settings(dev_tenant_id=new_tenant())) as client:
        refused = [
            await client.get("/runs/stages", params={"stage": "upload"}),
            await client.get("/runs/stages", params={"outcome": "failed"}),
            await client.get("/runs/stages", params={"before": "not-a-cursor"}),
            await client.get("/runs/stages", params={"limit": 0}),
            await client.get("/runs/models", params={"outcome": "succeeded"}),
            await client.get("/runs/models", params={"before": "bm8"}),
            await client.get("/runs/summary", params={"hours": 0}),
            await client.get("/runs/summary", params={"hours": 24 * 91}),
        ]
    assert [r.status_code for r in refused] == [422] * len(refused)


# -- indexes (follow-up 96) ----------------------------------------------------------------------

# The shapes `GET /runs/stages`, `GET /runs/summary` and `GET /runs/models` send: newest first on
# the keyset columns, a page past a cursor, and a window. RLS adds the tenant predicate.
_PLANS = [
    "SELECT id FROM stage_runs ORDER BY started_at DESC, id DESC LIMIT 51",
    "SELECT id FROM stage_runs WHERE (started_at, id) < (now(), gen_random_uuid())"
    " ORDER BY started_at DESC, id DESC LIMIT 51",
    "SELECT stage, count(*) FROM stage_runs WHERE started_at >= now() - interval '24 hours'"
    " GROUP BY stage",
    "SELECT id FROM extraction_runs WHERE (created_at, id) < (now(), gen_random_uuid())"
    " ORDER BY created_at DESC, id DESC LIMIT 51",
]

_KEYSET_INDEXES = {
    "stage_runs_tenant_started": "(tenant_id, started_at DESC, id DESC)",
    "extraction_runs_tenant_created": "(tenant_id, created_at DESC, id DESC)",
}


def test_the_run_tables_have_keyset_indexes_that_lead_with_the_tenant(
    admin_sql: psycopg.Connection,
) -> None:
    """Each index leads with the tenant (the RLS predicate) and then matches the keyset order, so
    a page can be one range of one index (that the planner picks it is the next tests)."""
    rows = admin_sql.execute(
        "SELECT c.relname, pg_get_indexdef(i.indexrelid) FROM pg_index i"
        " JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = ANY(%s)",
        (list(_KEYSET_INDEXES),),
    ).fetchall()
    found = {name: definition.partition(" USING btree ")[2] for name, definition in rows}
    assert found == _KEYSET_INDEXES


@pytest.mark.parametrize("query", _PLANS)
async def test_run_pages_use_a_tenant_index_under_rls(
    sessions_for: SessionsFor, new_tenant: NewTenant, query: str
) -> None:
    """As `api`, with the tenant set, each read is an index scan with the RLS predicate as an
    index condition. Sequential scans are off because a test table is tiny. Which tenant-led
    index the planner picks is not asserted: the tenant predicate is not a constant at plan time,
    so the planner estimates about one row per tenant and the indexes tie on cost; the choice
    then depends on what earlier tests left in the table's statistics."""
    async with tenant_session(sessions_for("api"), new_tenant()) as session, session.begin():
        await session.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join((await session.execute(text("EXPLAIN " + query))).scalars())
    assert "Seq Scan" not in plan, plan
    conditions = [line for line in plan.splitlines() if "Index Cond:" in line]
    assert any("tenant_id = " in line for line in conditions), plan  # not just a filter


# The keyset pages and the index that serves each in order. Without it the older tenant-led
# indexes (`(tenant_id, id)`, `(tenant_id, document_id)`) and `extraction_runs`' bare
# `created_at` index still give an index scan on the tenant, but need a Sort on top.
_PAGES = [
    (_PLANS[0], "stage_runs_tenant_started"),
    (_PLANS[1], "stage_runs_tenant_started"),
    (_PLANS[3], "extraction_runs_tenant_created"),
]


@pytest.mark.parametrize(("query", "index"), _PAGES)
async def test_a_run_page_is_read_in_order_from_its_keyset_index(
    sessions_for: SessionsFor, new_tenant: NewTenant, query: str, index: str
) -> None:
    """Sorts are priced out as well as sequential scans, so the planner takes a plan with no
    Sort if one exists, and only the follow-up 96 index gives one. This shows the index serves
    the page in order; that the planner prefers it at realistic volume is not measured."""
    async with tenant_session(sessions_for("api"), new_tenant()) as session, session.begin():
        for setting in ("enable_seqscan", "enable_sort", "enable_incremental_sort"):
            await session.execute(text(f"SET LOCAL {setting} = off"))
        plan = "\n".join((await session.execute(text("EXPLAIN " + query))).scalars())
    assert "Sort" not in plan, plan
    assert f" using {index} on " in plan, plan
