"""The bounds on deferral (review M2): a stage can't wait forever, and a waiting document says
why it waits, against real Postgres and Procrastinate."""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

import psycopg
import pytest

from intake_api.queue import MAX_DEFERRED_WAIT, DeferralLimitReached
from intake_api.stages import Outcome, StageRunner
from tests.conftest import ClientFor, SessionsFor, api_settings
from tests.test_deferral import _deferring, _good, _later, _run_as_worker, _scheduled, _slow
from tests.test_queue import NO_WAIT, _doc, _runs, new_doc  # noqa: F401 (fixtures)

NewDoc = Callable[..., Awaitable[UUID]]


def _backdate_first_deferral(admin: psycopg.Connection, doc_id: UUID, by: timedelta) -> None:
    """Simulate time: the document's first deferred run started `by` ago."""
    admin.execute(
        "UPDATE stage_runs SET started_at = now() - %s, finished_at = now() - %s"
        " WHERE id = (SELECT id FROM stage_runs WHERE document_id = %s AND outcome = 'deferred'"
        " ORDER BY attempt LIMIT 1)",
        (by, by, doc_id),
    )


async def test_a_stage_that_keeps_deferring_past_the_limit_goes_dead(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    doc_id = await new_doc()
    deferring = StageRunner("parse", _deferring(_later()), sessions_for("parse_driver"), NO_WAIT)
    assert await _run_as_worker(deferring, admin_sql, doc_id) is Outcome.DEFERRED
    assert await _run_as_worker(deferring, admin_sql, doc_id) is Outcome.DEFERRED
    # Negative: a day short of the limit, it still waits.
    _backdate_first_deferral(admin_sql, doc_id, MAX_DEFERRED_WAIT - timedelta(days=1))
    assert await _run_as_worker(deferring, admin_sql, doc_id) is Outcome.DEFERRED
    assert _doc(admin_sql, doc_id) == ("received", "waiting", "parse", 1)
    # Past it, the next deferral is a permanent failure: dead, nothing scheduled.
    _backdate_first_deferral(admin_sql, doc_id, MAX_DEFERRED_WAIT + timedelta(minutes=1))
    with pytest.raises(DeferralLimitReached):
        await _run_as_worker(deferring, admin_sql, doc_id)
    assert _doc(admin_sql, doc_id) == ("received", "dead", "parse", 1)
    assert [(r[3], r[4]) for r in _runs(admin_sql, doc_id)] == [
        ("deferred", "SpendCapReached"),
        ("deferred", "SpendCapReached"),
        ("deferred", "SpendCapReached"),
        ("dead", "DeferralLimitReached"),
    ]
    assert _scheduled(admin_sql, doc_id) == []


async def test_a_failed_attempt_ends_the_waiting_streak(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    """The limit counts one unbroken run of deferrals: an old deferral before a real attempt
    doesn't count against a new streak (attempts bound those)."""
    doc_id = await new_doc()
    sessions = sessions_for("parse_driver")
    deferring = StageRunner("parse", _deferring(_later()), sessions, NO_WAIT)
    assert await _run_as_worker(deferring, admin_sql, doc_id) is Outcome.DEFERRED
    _backdate_first_deferral(admin_sql, doc_id, MAX_DEFERRED_WAIT + timedelta(days=1))
    with pytest.raises(TimeoutError):
        await _run_as_worker(StageRunner("parse", _slow, sessions, NO_WAIT), admin_sql, doc_id)
    admin_sql.execute(
        "UPDATE procrastinate_jobs SET status = 'todo' WHERE id = (SELECT max(id) FROM"
        " procrastinate_jobs WHERE args->>'document_id' = %s)",
        (str(doc_id),),
    )
    assert await _run_as_worker(deferring, admin_sql, doc_id, attempt=2) is Outcome.DEFERRED
    assert _doc(admin_sql, doc_id) == ("received", "waiting", "parse", 1)


async def test_a_waiting_document_says_why_and_when_it_resumes(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    capped, limited, fine = await new_doc(), await new_doc(), await new_doc()
    sessions = sessions_for("parse_driver")
    await _run_as_worker(
        StageRunner("parse", _deferring(_later()), sessions, NO_WAIT), admin_sql, capped
    )
    await _run_as_worker(
        StageRunner("parse", _deferring(_later(), "ProviderUnavailableError"), sessions, NO_WAIT),
        admin_sql,
        limited,
    )
    await _run_as_worker(StageRunner("parse", _good, sessions, NO_WAIT), admin_sql, fine)
    deferred_at = admin_sql.execute(
        "SELECT finished_at FROM stage_runs WHERE document_id = %s", (capped,)
    ).fetchone()
    assert deferred_at is not None
    next_midnight = datetime.combine(
        deferred_at[0].astimezone(UTC).date() + timedelta(days=1), datetime.min.time(), UTC
    )
    async with client_for(api_settings()) as client:
        shown = (await client.get(f"/documents/{capped}")).json()
        assert (shown["stage_status"], shown["waiting_reason"]) == ("waiting", "SpendCapReached")
        assert datetime.fromisoformat(shown["waiting_since"]) == deferred_at[0]
        assert datetime.fromisoformat(shown["resumes_after"]) == next_midnight
        # A quota's Retry-After isn't stored: the reason is known, the time is not.
        quota = (await client.get(f"/documents/{limited}")).json()
        assert (quota["waiting_reason"], quota["resumes_after"]) == (
            "ProviderUnavailableError",
            None,
        )
        # Negative: a document that isn't waiting has no waiting reason, though it has runs.
        ok = (await client.get(f"/documents/{fine}")).json()
        assert (ok["stage_status"], ok["waiting_reason"], ok["resumes_after"]) == (
            "ok",
            None,
            None,
        )
        # The result read, which the document page uses, says the same.
        result = (await client.get(f"/documents/{capped}/result")).json()
        assert (result["waiting_reason"], result["resumes_after"]) == (
            "SpendCapReached",
            shown["resumes_after"],
        )
        assert (await client.get(f"/documents/{fine}/result")).json()["waiting_reason"] is None
        # The list shows the same, from one query.
        page = (await client.get("/documents", params={"limit": 200})).json()
        listed = {item["id"]: item["waiting_reason"] for item in page["items"]}
        assert listed[str(capped)] == "SpendCapReached"
        assert listed[str(fine)] is None


async def test_a_per_run_cap_is_told_apart_from_the_per_day_cap(
    new_doc: NewDoc,  # noqa: F811
    sessions_for: SessionsFor,
    client_for: ClientFor,
    admin_sql: psycopg.Connection,
) -> None:
    """Follow-up 58: the per-run cap defers under its own class (`RunSpendCapReached`). The
    result read, which the document page uses, names it and still shows its next try (the same
    midnight as the per-day cap, which the page says doesn't reset it); the inbox's
    `resumes_after` leaves it out. Negative: the per-day cap keeps its class and its time."""
    run_capped, day_capped = await new_doc(), await new_doc()
    sessions = sessions_for("parse_driver")
    await _run_as_worker(
        StageRunner("parse", _deferring(_later(), "RunSpendCapReached"), sessions, NO_WAIT),
        admin_sql,
        run_capped,
    )
    await _run_as_worker(
        StageRunner("parse", _deferring(_later()), sessions, NO_WAIT), admin_sql, day_capped
    )
    async with client_for(api_settings()) as client:
        run_result = (await client.get(f"/documents/{run_capped}/result")).json()
        day_result = (await client.get(f"/documents/{day_capped}/result")).json()
        run_shown = (await client.get(f"/documents/{run_capped}")).json()
        day_shown = (await client.get(f"/documents/{day_capped}")).json()
    assert run_result["waiting_reason"] == "RunSpendCapReached"
    assert day_result["waiting_reason"] == "SpendCapReached"
    assert run_result["resumes_after"] is not None
    assert run_result["resumes_after"] == day_result["resumes_after"] == day_shown["resumes_after"]
    assert (run_shown["waiting_reason"], run_shown["resumes_after"]) == (
        "RunSpendCapReached",
        None,
    )
