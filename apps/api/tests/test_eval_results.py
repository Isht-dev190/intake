"""Published eval results (S4.6, follow-up 97): the importer's append-only write, the API's
read-only `GET /runs/evals`, and the grants between them, against real Postgres (ADR 0009).

Rows come from records the harness builds here with scripted predictions on hand-written truth
(never docs/runs/ files): `intake_evals.publish.published_row` turns them into rows exactly as
the publish CLI does. No real record is published into any database by these tests.
"""

from collections.abc import Iterator
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from psycopg import errors
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from intake_api.dbadmin import libpq_dsn
from intake_api.eval_results import PUBLISHED_COLUMNS
from intake_evals.harness import PURPOSE_FOR_SPLIT, RunConfig, run_eval
from intake_evals.publish import PublishRefused, publish_row, published_row, unpublish_row
from intake_evals.types import ModelCall, Prediction, Sample
from intake_schemas.receipt import Receipt
from tests.conftest import ClientFor, Db, SessionsFor, api_settings

pytestmark = pytest.mark.anyio

SAMPLES = (
    Sample("t-0001", "dev", Path("unused"), Receipt(subtotal="10.000", total="11.000")),
    Sample("t-0002", "dev", Path("unused"), Receipt(total="5.000", cash="10.000")),
)
CONFIG = RunConfig(
    name="test/scripted",
    purpose=PURPOSE_FOR_SPLIT["dev"],
    provider="fake",
    input_mode="text-first",
    thinking=False,
    split="dev",
    model_requested="fake-model",
    prompt_sha256="a" * 64,
    dataset="cord-v2",
    dataset_revision="test-revision",
    overlay_version="v0",
    overlay_sha256="b" * 64,
    labels_audited=False,
    sample_seed=0,
    repeats=3,
    notes="test record: scripted predictions on hand-written truth; never published",
)


def _record(run_id: str, started: datetime, *, wrong_in_repeat: int = 2) -> dict[str, Any]:
    calls: dict[str, int] = {}

    def extract(sample: Sample) -> Prediction:
        repeat = calls[sample.id] = calls.get(sample.id, 0) + 1
        update = {"total": "0"} if repeat == wrong_in_repeat and sample.id == "t-0001" else {}
        receipt = sample.truth.model_copy(update=update)
        # Every call made in the run: publish refuses replayed or unknown provenance (611).
        return Prediction(
            sample.id,
            receipt,
            0.25,
            Decimal(0),
            None,
            model_served="fake-model",
            calls=(ModelCall("first", False, f"{started:%Y-%m-%d}"),),
        )

    ticks = iter(float(i) for i in range(1000))
    record = run_eval(
        RunConfig(**asdict(CONFIG)),
        SAMPLES,
        extract,
        now=started,
        git=lambda: ("abc1234", True),
        clock=lambda: next(ticks),
    )
    record["run_id"] = run_id
    return record


def _row(n: int, *, days_ago: int = 0, sha: str | None = None) -> dict[str, Any]:
    started = datetime(2026, 12, 20, 9, 0, tzinfo=UTC) - timedelta(days=days_ago)
    run_id = f"eval-{started:%Y%m%d-%H%M%S}-000-{n:04x}"
    return published_row(_record(run_id, started), sha or f"{n:064x}", historical=False)


@pytest.fixture(autouse=True)
def _no_results(db: Db) -> Iterator[None]:
    """The table is project-level (one set for every tenant): each test starts and ends empty."""
    with psycopg.connect(libpq_dsn(db.admin), autocommit=True) as conn:
        conn.execute("DELETE FROM eval_results")
        yield
        conn.execute("DELETE FROM eval_results")


async def _get(client: httpx.AsyncClient, **params: Any) -> Any:
    response = await client.get("/runs/evals", params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def test_publish_is_idempotent_by_run_id_and_sha256(sessions_for: SessionsFor) -> None:
    importer = sessions_for("importer")
    row = _row(1)
    assert await publish_row(importer, row) == "inserted"
    assert await publish_row(importer, row) == "unchanged"
    with pytest.raises(PublishRefused, match="never changes"):
        await publish_row(importer, row | {"record_sha256": "f" * 64})
    async with importer() as session:
        stored = (await session.execute(text("SELECT record_sha256 FROM eval_results"))).all()
    assert [r[0] for r in stored] == [row["record_sha256"]]


async def test_the_api_serves_the_records_numbers_with_their_run_id(
    sessions_for: SessionsFor, client_for: ClientFor
) -> None:
    row = _row(2)
    await publish_row(sessions_for("importer"), row)
    async with client_for(api_settings()) as client:
        body = await _get(client)
    assert body["next_before"] is None
    [item] = body["items"]
    assert set(PUBLISHED_COLUMNS) <= set(item)
    assert item["run_id"] == row["run_id"] and item["record_sha256"] == row["record_sha256"]
    assert item["field_accuracy"] == row["field_accuracy"]
    assert item["fully_correct"] == row["fully_correct"]
    assert item["field_accuracy_per_repeat"] == row["field_accuracy_per_repeat"]
    assert (item["working_tree_dirty"], item["labels_audited"], item["historical"]) == (
        True,
        False,
        False,
    )
    assert datetime.fromisoformat(item["run_date"]) == row["run_date"]


async def test_every_tenant_sees_the_same_project_level_results(
    sessions_for: SessionsFor, client_for: ClientFor, new_tenant: Any
) -> None:
    await publish_row(sessions_for("importer"), _row(3))
    seen = []
    for tenant in (new_tenant(), new_tenant()):
        async with client_for(api_settings(dev_tenant_id=tenant)) as client:
            seen.append([i["run_id"] for i in (await _get(client))["items"]])
    assert seen[0] == seen[1] and len(seen[0]) == 1


async def test_pages_run_newest_first_and_cover_every_result_once(
    sessions_for: SessionsFor, client_for: ClientFor
) -> None:
    importer = sessions_for("importer")
    rows = [_row(10 + n, days_ago=n) for n in range(5)]
    for row in reversed(rows):
        await publish_row(importer, row)
    seen: list[str] = []
    pages = 0
    async with client_for(api_settings()) as client:
        params: dict[str, Any] = {"limit": 2}
        while True:
            body = await _get(client, **params)
            pages += 1
            seen += [i["run_id"] for i in body["items"]]
            if body["next_before"] is None:
                break
            params["before"] = body["next_before"]
        assert (
            await client.get("/runs/evals", params={"before": "not-a-cursor"})
        ).status_code == 422
        assert (await client.get("/runs/evals", params={"limit": 0})).status_code == 422
    assert seen == [r["run_id"] for r in rows]
    assert pages == 3


async def test_an_empty_table_is_an_empty_page(client_for: ClientFor) -> None:
    async with client_for(api_settings()) as client:
        assert await _get(client) == {"items": [], "next_before": None}


def _refused(db: Db, role: str, statement: str, params: Any = ()) -> None:
    with (
        psycopg.connect(libpq_dsn(db.url(role))) as conn,
        pytest.raises(errors.InsufficientPrivilege),
    ):
        conn.execute(statement, params)


async def test_the_api_reads_only_and_no_role_changes_a_published_rows_values(
    db: Db, sessions_for: SessionsFor
) -> None:
    row = _row(4)
    await publish_row(sessions_for("importer"), row)
    run_id = row["run_id"]
    _refused(db, "api", "INSERT INTO eval_results (run_id) VALUES (%s)", (run_id[:-4] + "ffff",))
    for role in ("api", "importer"):
        _refused(db, role, "UPDATE eval_results SET historical = true WHERE run_id = %s", (run_id,))
        _refused(db, role, "DELETE FROM eval_results WHERE run_id = %s", (run_id,))
    for role in ("extract", "deliver", "maintenance"):
        _refused(db, role, "SELECT count(*) FROM eval_results")


async def test_the_database_refuses_what_the_publish_checks_refuse(
    db: Db, sessions_for: SessionsFor
) -> None:
    """The table's CHECKs hold even for a row the CLI never built: a fixture's purpose, too few
    repeats, a malformed run ID or rate. A CHECK refusal is the CLI's `PublishRefused` (exit 2),
    not a traceback (review of 2026-12-27, Low): a parser version with a space, as a future
    `tesseract 5.5.0 (eng)` would be, is refused the same way."""
    importer = sessions_for("importer")
    base = _row(5)
    bad = [
        {"purpose": "test fixture (not a result)"},
        {"split": "test"},  # the dev purpose on the test split
        {"repeats": 2},
        {"run_id": "fixture-gate-baseline"},
        {"record_sha256": "not-a-sha"},
        {"field_accuracy": {"mean": 1}},
        {"parser_version": "tesseract 5.5.0 (eng)"},
    ]
    for change in bad:
        with pytest.raises(PublishRefused, match="database refused") as refused:
            await publish_row(importer, base | change)
        assert isinstance(refused.value.__cause__, IntegrityError)
    with psycopg.connect(libpq_dsn(db.admin)) as conn:
        assert conn.execute("SELECT count(*) FROM eval_results").fetchone() == (0,)


def test_rows_only_name_the_published_columns() -> None:
    assert set(_row(6)) == set(PUBLISHED_COLUMNS)


# -- withdrawal (migration 0025, follow-up 204) ---------------------------------------------

REASON = "labels of two samples found wrong in the audit of 2026-12-28; re-run pending"


async def test_a_withdrawn_result_is_kept_hidden_by_default_and_shown_with_its_reason(
    db: Db, sessions_for: SessionsFor, client_for: ClientFor
) -> None:
    importer = sessions_for("importer")
    kept, withdrawn = _row(20), _row(21, days_ago=1)
    for row in (kept, withdrawn):
        await publish_row(importer, row)
    assert await unpublish_row(importer, withdrawn["run_id"], REASON) == "withdrawn"
    async with client_for(api_settings()) as client:
        default = await _get(client)
        everything = await _get(client, include_withdrawn="true")
    assert [i["run_id"] for i in default["items"]] == [kept["run_id"]]
    assert default["items"][0]["withdrawn_at"] is None
    assert [i["run_id"] for i in everything["items"]] == [kept["run_id"], withdrawn["run_id"]]
    shown = everything["items"][1]
    assert shown["withdrawn_reason"] == REASON and shown["withdrawn_at"] is not None
    assert shown["field_accuracy"] == withdrawn["field_accuracy"]  # history unchanged
    with psycopg.connect(libpq_dsn(db.admin)) as conn:
        assert conn.execute("SELECT count(*) FROM eval_results").fetchone() == (2,)


async def test_a_withdrawal_is_final_and_a_second_one_changes_nothing(
    db: Db, sessions_for: SessionsFor
) -> None:
    importer = sessions_for("importer")
    row = _row(22)
    await publish_row(importer, row)
    assert await unpublish_row(importer, row["run_id"], REASON) == "withdrawn"
    assert await unpublish_row(importer, row["run_id"], "another reason") == "already withdrawn"
    # A re-publish of the same record leaves it withdrawn, and says so (fixer review of
    # 2026-12-27: "unchanged" alone read as if the result were back on the page).
    again = await publish_row(importer, row)
    assert again.startswith("unchanged (withdrawn ") and again.endswith(f": {REASON}; not shown)")
    with psycopg.connect(libpq_dsn(db.url("importer"))) as conn:
        for statement in (
            "UPDATE eval_results SET withdrawn_at = NULL, withdrawn_reason = NULL"
            " WHERE run_id = %s",
            "UPDATE eval_results SET withdrawn_reason = 'rewritten' WHERE run_id = %s",
        ):
            with pytest.raises(errors.ObjectNotInPrerequisiteState), conn.transaction():
                conn.execute(statement, (row["run_id"],))
    with psycopg.connect(libpq_dsn(db.admin)) as conn:
        stored = conn.execute(
            "SELECT withdrawn_reason FROM eval_results WHERE run_id = %s", (row["run_id"],)
        ).fetchone()
    assert stored == (REASON,)


async def test_unpublish_refuses_an_unknown_run_and_a_reason_that_is_not_plain_text(
    db: Db, sessions_for: SessionsFor
) -> None:
    importer = sessions_for("importer")
    row = _row(23)
    await publish_row(importer, row)
    with pytest.raises(PublishRefused, match="not published"):
        await unpublish_row(importer, row["run_id"][:-4] + "ffff", REASON)
    for reason in ("", " padded", "x" * 501, "line\nbreak", "bidi \u202e trick", "zero\u200bwidth"):
        with pytest.raises(PublishRefused, match="reason"):
            await unpublish_row(importer, row["run_id"], reason)
    # The table refuses them too, for a writer that skips the CLI's check.
    with psycopg.connect(libpq_dsn(db.url("importer"))) as conn:
        for reason in ("", " padded", "x" * 501, "line\nbreak", "bidi \u202e trick", None):
            with pytest.raises(errors.CheckViolation), conn.transaction():
                conn.execute(
                    "UPDATE eval_results SET withdrawn_at = now(), withdrawn_reason = %s"
                    " WHERE run_id = %s",
                    (reason, row["run_id"]),
                )
    with psycopg.connect(libpq_dsn(db.admin)) as conn:
        assert conn.execute(
            "SELECT count(*) FROM eval_results WHERE withdrawn_at IS NOT NULL"
        ).fetchone() == (0,)


async def test_only_the_importer_withdraws_and_only_the_two_columns(
    db: Db, sessions_for: SessionsFor
) -> None:
    row = _row(24)
    await publish_row(sessions_for("importer"), row)
    withdraw = (
        "UPDATE eval_results SET withdrawn_at = now(), withdrawn_reason = 'x' WHERE run_id = %s"
    )
    _refused(db, "api", withdraw, (row["run_id"],))
    _refused(
        db,
        "importer",
        "UPDATE eval_results SET withdrawn_at = now(), withdrawn_reason = 'x', failed_calls = 0"
        " WHERE run_id = %s",
        (row["run_id"],),
    )
