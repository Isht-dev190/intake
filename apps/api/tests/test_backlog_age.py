"""Follow-ups 197, 173 and 961 (migrations 0025, 0040): the maintenance worker's queue-age check
also reads the oldest due IMAP mailbox, pending Sheets export and pending Drive file, through
definer functions that return a count and an age only. Real Postgres; rows are synthetic and aged
far past anything another test leaves, so the shared database can't change the outcome."""

import json
import logging
import secrets
from collections.abc import Callable, Iterator
from datetime import timedelta
from uuid import UUID

import psycopg
import pytest

from intake_api.maintenance import backlog_ages, queue_age
from tests.conftest import SessionsFor

pytestmark = pytest.mark.anyio

AGE = timedelta(days=3000)  # older than any row another test leaves


@pytest.fixture
def backlog(
    admin_sql: psycopg.Connection, new_tenant: Callable[[], UUID]
) -> Iterator[tuple[UUID, str]]:
    """One active mailbox due for AGE, one Sheets row and one Drive file pending for AGE, in a
    new tenant."""
    tenant = new_tenant()
    name = f"aged-{secrets.token_hex(4)}"
    admin_sql.execute(
        "INSERT INTO imap_mailboxes (tenant_id, name, next_poll_at)"
        " VALUES (%s, %s, now() - make_interval(days => %s))",
        (tenant, name, AGE.days),
    )
    sha = secrets.token_hex(32)
    document = admin_sql.execute(
        "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes, sha256,"
        " object_key) VALUES (%s, 'upload', 'synthetic.pdf', 'application/pdf', 10, %s, %s)"
        " RETURNING id",
        (tenant, sha, f"{tenant}/{sha}"),
    ).fetchone()
    assert document is not None
    target = admin_sql.execute(
        "INSERT INTO sheets_targets (tenant_id, status, spreadsheet_id, sheet_title,"
        " header_written, connected_by) VALUES (%s, 'active', 'synthetic-sheet',"
        " 'Synthetic receipts', true, 'dev') RETURNING id",
        (tenant,),
    ).fetchone()
    assert target is not None
    admin_sql.execute(
        "INSERT INTO sheet_exports (tenant_id, target_id, document_id, generation, row_key,"
        " cells, created_at) VALUES (%s, %s, %s, 1, %s, %s, now() - make_interval(days => %s))",
        (
            tenant,
            target[0],
            document[0],
            f"intake:{UUID(str(document[0])).hex}:1",
            json.dumps(["synthetic"]),
            AGE.days,
        ),
    )
    output = admin_sql.execute(
        "INSERT INTO drive_outputs (tenant_id, target_id, status, folder_name, folder_id,"
        " connected_by) VALUES (%s, %s, 'active', 'Synthetic folder', 'synthFolder01', 'dev')"
        " RETURNING id",
        (tenant, target[0]),
    ).fetchone()
    assert output is not None
    admin_sql.execute(
        "INSERT INTO drive_files (tenant_id, output_id, document_id, generation, file_key, body,"
        " created_at) VALUES (%s, %s, %s, 1, %s, '{}', now() - make_interval(days => %s))",
        (tenant, output[0], document[0], f"{UUID(str(document[0])).hex}-1", AGE.days),
    )
    yield tenant, name
    admin_sql.execute("DELETE FROM drive_outputs WHERE tenant_id = %s", (tenant,))  # its file too
    admin_sql.execute("DELETE FROM sheet_exports WHERE tenant_id = %s", (tenant,))
    admin_sql.execute("DELETE FROM sheets_targets WHERE tenant_id = %s", (tenant,))
    admin_sql.execute("DELETE FROM imap_mailboxes WHERE tenant_id = %s", (tenant,))


async def test_the_queue_age_check_alerts_on_each_late_backlog(
    backlog: tuple[UUID, str], sessions_for: SessionsFor, caplog: pytest.LogCaptureFixture
) -> None:
    tenant, name = backlog
    maintenance = sessions_for("maintenance")
    ages = {a.backlog: a for a in await backlog_ages(maintenance)}
    assert ages["imap_mailboxes"].oldest >= AGE and ages["imap_mailboxes"].count >= 1
    assert ages["sheet_exports"].oldest >= AGE and ages["sheet_exports"].count >= 1
    assert ages["drive_files"].oldest >= AGE and ages["drive_files"].count >= 1

    threshold = AGE - timedelta(days=1)
    with caplog.at_level(logging.WARNING, logger="intake_api.maintenance"):
        late = await queue_age(
            maintenance,
            imap_threshold=threshold,
            sheets_threshold=threshold,
            drive_threshold=threshold,
        )
    assert sorted(a.backlog for a in late) == ["drive_files", "imap_mailboxes", "sheet_exports"]
    assert "oldest due IMAP mailbox" in caplog.text
    assert "oldest pending Sheets export" in caplog.text
    assert "oldest pending Drive file" in caplog.text
    # Ages and counts only: no tenant or mailbox in the alert.
    assert str(tenant) not in caplog.text and name not in caplog.text


async def test_no_alert_below_the_threshold_or_for_a_failed_mailbox_and_exported_rows(
    backlog: tuple[UUID, str],
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    tenant, _ = backlog
    maintenance = sessions_for("maintenance")
    longer = AGE + timedelta(days=1)
    late = await queue_age(
        maintenance, imap_threshold=longer, sheets_threshold=longer, drive_threshold=longer
    )
    assert late == []

    # A failed mailbox is the dead letter (Sentry once), not a poller that stopped; an exported
    # row waits for nothing, nor does a dead Drive file (its output's dead letter).
    admin_sql.execute("UPDATE imap_mailboxes SET status = 'failed' WHERE tenant_id = %s", (tenant,))
    admin_sql.execute(
        "UPDATE sheet_exports SET status = 'exported', exported_at = now() WHERE tenant_id = %s",
        (tenant,),
    )
    admin_sql.execute("UPDATE drive_files SET status = 'dead' WHERE tenant_id = %s", (tenant,))
    ages = {a.backlog: a for a in await backlog_ages(maintenance)}
    assert all(a.oldest < AGE for a in ages.values())


async def test_only_maintenance_reads_the_backlog_ages(sessions_for: SessionsFor) -> None:
    from sqlalchemy.exc import ProgrammingError

    for role in ("api", "deliver"):
        with pytest.raises(ProgrammingError, match="permission denied"):
            await backlog_ages(sessions_for(role))
