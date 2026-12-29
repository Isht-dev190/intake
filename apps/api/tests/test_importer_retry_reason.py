"""Follow-up 470: when `intake-import --retry` retries nothing, it says why from the document's
state, and for a held document dead at extract (which migration 0029 leaves dead) it names the
hold and the way on (`--reparse --extract`), against the real Postgres. Every document here is
made by the test."""

from uuid import uuid4

import psycopg
import pytest

from intake_api import importer
from intake_api.importer import DocumentState, import_file, no_retry_reason
from tests.conftest import SessionsFor
from tests.test_importer import MAX, StoreFor, _png

pytestmark = pytest.mark.anyio


def _dead_at(admin: psycopg.Connection, document_id: object, position: str) -> None:
    admin.execute(
        "DELETE FROM procrastinate_jobs WHERE args->>'document_id' = %s", (str(document_id),)
    )
    admin.execute(
        "UPDATE documents SET position = %s, stage_status = 'dead', failed_stage = 'extract'"
        " WHERE id = %s",
        (position, document_id),
    )


async def test_a_held_document_dead_at_extract_names_the_hold_and_the_way_on(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    sessions = sessions_for("importer")
    doc = await import_file(sessions, store_for("importer"), _png(), "r.png", max_bytes=MAX)
    _dead_at(admin_sql, doc.document_id, "parsed")
    assert await importer.retry_dead(sessions, doc.document_id) is None
    reason = no_retry_reason(await importer.document_state(sessions, doc.document_id))
    assert "held at parsed" in reason and "--reparse --extract" in reason


async def test_a_document_not_held_is_retried_and_one_without_a_dead_stage_says_so(
    sessions_for: SessionsFor, store_for: StoreFor, admin_sql: psycopg.Connection
) -> None:
    """Negative: the hold message is only for a held document; the others keep theirs."""
    sessions, store = sessions_for("importer"), store_for("importer")
    opted = await import_file(sessions, store, _png(), "o.png", max_bytes=MAX, extract=True)
    _dead_at(admin_sql, opted.document_id, "parsed")
    assert await importer.retry_dead(sessions, opted.document_id) == "extract"
    fresh = await import_file(sessions, store, _png(), "f.png", max_bytes=MAX)
    assert await importer.retry_dead(sessions, fresh.document_id) is None
    reason = no_retry_reason(await importer.document_state(sessions, fresh.document_id))
    assert reason == "no dead stage (at received, ok)"
    assert await importer.document_state(sessions, uuid4()) is None


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (None, "not a public-samples document"),
        (DocumentState("parsed", "ok", 1, False), "not a public-samples document"),
        (DocumentState("parsed", "waiting", 1, True), "no dead stage (at parsed, waiting)"),
        (DocumentState("received", "dead", 2, True), "dead at received, but its retry"),
        (DocumentState("parsed", "dead", 1, True, hold_at_parsed=False), "dead at parsed, but"),
        (DocumentState("parsed", "dead", 1, True), "held at parsed"),
    ],
)
def test_the_reason_for_each_state(state: DocumentState | None, expected: str) -> None:
    assert expected in no_retry_reason(state)
