"""A disconnect's queued Sheets revoke (follow-up 168; `INTAKE_SHEETS_REVOKE_ON_DISCONNECT`, the
ADR 0025 amendment of 2026-12-30, proposed and off by default), against real Postgres, with
Google replaced by the scripted transport of `test_sheets` plus its revoke endpoint: no request
leaves the machine. Tokens are synthetic and made at run time."""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl
from uuid import UUID

import httpx
import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError

from intake_api import observability, sheets
from intake_api.sheets import SheetsSettings
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID, tenant_session
from tests.conftest import SessionsFor
from tests.test_sheets import (
    REFRESH,
    FakeGoogle,
    _api,
    _connect,
    _exporter,
    _target,
)

pytestmark = pytest.mark.anyio

STATUS = "/integrations/google-sheets"
ON = SheetsSettings(revoke_on_disconnect=True)
OLDER = "synthetic-older-refresh-token"


@dataclass
class RevokingGoogle(FakeGoogle):
    """`test_sheets.FakeGoogle` with Google's revoke endpoint: the answers in order (a status
    and a JSON body, or "timeout"); 200 once they run out."""

    revoke_answers: list[tuple[int, dict[str, Any]] | str] = field(default_factory=list)

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com" and request.url.path == "/revoke":
            self.requests.append(request)
            answer = self.revoke_answers.pop(0) if self.revoke_answers else (200, {})
            if answer == "timeout":
                raise httpx.ReadTimeout("synthetic", request=request)
            assert isinstance(answer, tuple)
            return httpx.Response(answer[0], json=answer[1])
        return super().handler(request)

    def revokes(self) -> list[httpx.Request]:
        return [
            r
            for r in self.requests
            if r.url.host == "oauth2.googleapis.com" and r.url.path == "/revoke"
        ]


def _revokes(admin: psycopg.Connection, tenant: UUID) -> list[tuple[Any, ...]]:
    return admin.execute(
        "SELECT status, refresh_token, consecutive_failures, last_error_class,"
        " finished_at IS NOT NULL FROM sheets_revokes WHERE tenant_id = %s ORDER BY created_at",
        (tenant,),
    ).fetchall()


def _due_now(admin: psycopg.Connection, tenant: UUID) -> None:
    admin.execute(
        "UPDATE sheets_revokes SET next_run_at = now() - interval '1 second'"
        " WHERE tenant_id = %s AND status = 'pending'",
        (tenant,),
    )


def _count(admin: psycopg.Connection, table: str, tenant: UUID) -> int:
    row = admin.execute(
        f"SELECT count(*) FROM {table} WHERE tenant_id = %s",  # noqa: S608 (fixed names)
        (tenant,),
    ).fetchone()
    assert row is not None
    return int(row[0])


def _live_drive(admin: psycopg.Connection, tenant: UUID) -> None:
    admin.execute(
        "INSERT INTO drive_connections (tenant_id, scope, folder_id, connected_by)"
        " VALUES (%s, 'https://www.googleapis.com/auth/drive.readonly', 'synthFolder', 'dev')",
        (tenant,),
    )


async def _disconnect(tenant: UUID, google: FakeGoogle, admin: psycopg.Connection) -> None:
    """A target with an older and a newer token, disconnected with the setting on."""
    target = _target(admin, tenant, token=OLDER)
    admin.execute(
        "INSERT INTO sheets_tokens (tenant_id, target_id, refresh_token, created_at)"
        " VALUES (%s, %s, %s, now() + interval '1 second')",
        (tenant, target, REFRESH),
    )
    async with _api(tenant, google, ON) as client:
        assert (await client.delete(STATUS)).status_code == 204


async def test_off_by_default_a_disconnect_queues_no_revoke(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    """Negative, ADR 0025 as accepted: the default deletes the target and its tokens and
    revokes nothing."""
    tenant, google = new_tenant(), RevokingGoogle()
    _target(admin_sql, tenant)
    async with _api(tenant, google) as client:
        assert (await client.delete(STATUS)).status_code == 204
        status = (await client.get(STATUS)).json()
    assert _revokes(admin_sql, tenant) == []
    assert _count(admin_sql, "sheets_tokens", tenant) == 0
    assert (status["revoke"], status["action"]) == (None, "connect a Google account")
    # The exporter's revoke pass, which runs whatever the setting, finds nothing of this
    # tenant's to send (review L11: the off path is harmless).
    assert [x for x in await _due(sessions_for, google) if x[0] == tenant] == []
    assert google.revokes() == []


async def test_a_queued_revoke_sends_the_newest_token_then_forgets_it(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    tenant, google = new_tenant(), RevokingGoogle()
    await _disconnect(tenant, google, admin_sql)
    # The request made no Google call; the target and its tokens are gone; the newest token
    # waits in the revoke, which the status shows without it.
    assert google.requests == []
    assert _count(admin_sql, "sheets_targets", tenant) == 0
    assert _count(admin_sql, "sheets_tokens", tenant) == 0
    assert _revokes(admin_sql, tenant) == [("pending", REFRESH, 0, None, False)]
    async with _api(tenant, google, ON) as client:
        pending = (await client.get(STATUS)).json()
    assert pending["revoke"]["status"] == "pending"
    assert "refresh_token" not in pending["revoke"]
    assert REFRESH not in str(pending)

    async with _exporter(sessions_for, google) as exporter:
        [(_, revoke_id)] = [x for x in await exporter.revokes_due() if x[0] == tenant]
        result = await exporter.revoke(tenant, revoke_id)
        assert (result.outcome, result.calls) == ("revoked", 1)
        assert (await exporter.revoke(tenant, revoke_id)).outcome == "not_due"
    [sent] = google.revokes()
    assert REFRESH not in str(sent.url)  # in the form body, never the URL
    assert dict(parse_qsl(sent.content.decode())) == {"token": REFRESH}
    assert _revokes(admin_sql, tenant) == [("revoked", None, 0, None, True)]


async def test_a_transient_failure_backs_off_and_is_retried(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    tenant, google = new_tenant(), RevokingGoogle()
    google.revoke_answers = [(503, {"error": "backend_error"}), "timeout"]
    await _disconnect(tenant, google, admin_sql)
    [(_, revoke_id)] = [x for x in await _due(sessions_for, google) if x[0] == tenant]
    async with _exporter(sessions_for, google) as exporter:
        first = await exporter.revoke(tenant, revoke_id)
        assert (first.outcome, first.error_class) == ("revoke_retrying", "GoogleUnavailable")
        assert (await exporter.revoke(tenant, revoke_id)).outcome == "not_due"  # backing off
        _due_now(admin_sql, tenant)
        second = await exporter.revoke(tenant, revoke_id)
        assert (second.outcome, second.error_class) == ("revoke_retrying", "GoogleTimeout")
        assert _revokes(admin_sql, tenant)[0][:4] == ("pending", REFRESH, 2, "GoogleTimeout")
        _due_now(admin_sql, tenant)
        assert (await exporter.revoke(tenant, revoke_id)).outcome == "revoked"
    assert len(google.revokes()) == 3
    assert _revokes(admin_sql, tenant)[0][:2] == ("revoked", None)


@pytest.mark.parametrize(
    ("answers", "settings", "error_class"),
    [
        ([(400, {"error": "unauthorized_client"})], {}, "RevokeRefused"),
        ([(500, {}), (500, {})], {"max_failures": 2}, "GoogleUnavailable"),
    ],
)
async def test_a_refused_or_failing_revoke_ends_failed_and_says_so(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    monkeypatch: pytest.MonkeyPatch,
    answers: list[tuple[int, dict[str, Any]]],
    settings: dict[str, Any],
    error_class: str,
) -> None:
    """A refusal ends it at once, a transient error after `max_failures` in a row: `failed`,
    the token cleared anyway, one dead-letter report, and the status says to remove the access
    by hand."""
    reported: list[BaseException] = []
    monkeypatch.setattr(observability, "capture_dead", reported.append)
    tenant, google = new_tenant(), RevokingGoogle(revoke_answers=list(answers))
    await _disconnect(tenant, google, admin_sql)
    [(_, revoke_id)] = [x for x in await _due(sessions_for, google) if x[0] == tenant]
    async with _exporter(sessions_for, google, **settings) as exporter:
        for _ in answers[:-1]:
            assert (await exporter.revoke(tenant, revoke_id)).outcome == "revoke_retrying"
            _due_now(admin_sql, tenant)
        last = await exporter.revoke(tenant, revoke_id)
    assert (last.outcome, last.error_class) == ("revoke_failed", error_class)
    assert _revokes(admin_sql, tenant)[0][:2] == ("failed", None)
    assert [str(e) for e in reported] == [error_class]
    async with _api(tenant, google, ON) as client:
        status = (await client.get(STATUS)).json()
    assert status["revoke"]["status"] == "failed"
    assert error_class in status["action"]
    assert "myaccount.google.com/connections" in status["action"]


async def test_google_saying_the_token_is_already_invalid_counts_as_revoked(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    tenant, google = (
        new_tenant(),
        RevokingGoogle(revoke_answers=[(400, {"error": "invalid_token"})]),
    )
    await _disconnect(tenant, google, admin_sql)
    [(_, revoke_id)] = [x for x in await _due(sessions_for, google) if x[0] == tenant]
    async with _exporter(sessions_for, google) as exporter:
        assert (await exporter.revoke(tenant, revoke_id)).outcome == "revoked"
    assert _revokes(admin_sql, tenant)[0][:2] == ("revoked", None)


async def test_a_live_drive_connection_skips_the_revoke_with_no_google_call(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    """The mirror of Drive's `skipped_shared`: Drive uses the same OAuth client, and Google's
    revoke may end that grant too. Negative: once Drive is disconnected, a revoke runs."""
    tenant, google = new_tenant(), RevokingGoogle()
    _live_drive(admin_sql, tenant)
    await _disconnect(tenant, google, admin_sql)
    [(_, revoke_id)] = [x for x in await _due(sessions_for, google) if x[0] == tenant]
    async with _exporter(sessions_for, google) as exporter:
        report = await exporter.revoke(tenant, revoke_id)
    assert (report.outcome, report.calls) == ("revoke_skipped", 0)
    assert google.revokes() == []
    assert _revokes(admin_sql, tenant) == [("skipped_shared", None, 0, None, True)]
    async with _api(tenant, google, ON) as client:
        status = (await client.get(STATUS)).json()
    assert "Google Drive intake uses the same app access" in status["action"]

    other, google_b = new_tenant(), RevokingGoogle()
    admin_sql.execute(
        "INSERT INTO drive_connections (tenant_id, status, scope, connected_by, disconnected_at)"
        " VALUES (%s, 'disconnected', 'https://www.googleapis.com/auth/drive.readonly', 'dev',"
        " now())",
        (other,),
    )
    await _disconnect(other, google_b, admin_sql)
    [(_, other_id)] = [x for x in await _due(sessions_for, google_b) if x[0] == other]
    async with _exporter(sessions_for, google_b) as exporter:
        assert (await exporter.revoke(other, other_id)).outcome == "revoked"


async def test_connecting_again_supersedes_a_queued_revoke(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    """The new grant may be the same account's: a revoke still queued would end it too. It is
    `superseded`, its token cleared, and the exporter sends nothing."""
    tenant, google = new_tenant(), RevokingGoogle()
    await _disconnect(tenant, google, admin_sql)
    async with _api(tenant, google, ON) as client:
        assert (await _connect(client, google)).status_code == 200
    assert _revokes(admin_sql, tenant) == [("superseded", None, 0, None, True)]
    assert [x for x in await _due(sessions_for, google) if x[0] == tenant] == []
    assert google.revokes() == []


async def test_the_api_never_reads_a_queued_token_and_tenants_see_their_own_revokes(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    """Negative (CLAUDE.md §8, RLS): `api` may read a revoke's status but not its token, and
    can't run the due list; `deliver` sees one tenant's revokes at a time."""
    first, second = new_tenant(), new_tenant()
    google = RevokingGoogle()
    await _disconnect(first, google, admin_sql)
    async with tenant_session(sessions_for("api"), first) as session:
        assert (await session.execute(text("SELECT status FROM sheets_revokes"))).all()
    async with tenant_session(sessions_for("api"), first) as session:
        with pytest.raises(DBAPIError, match="permission denied"):
            await session.execute(text("SELECT refresh_token FROM sheets_revokes"))
    async with sessions_for("api")() as session:
        with pytest.raises(DBAPIError, match="permission denied"):
            await session.execute(text("SELECT * FROM intake_sheets_revokes_due(10)"))
    async with tenant_session(sessions_for("api"), first) as session:
        with pytest.raises(DBAPIError, match="permission denied"):  # supersedes via a definer
            await session.execute(text("UPDATE sheets_revokes SET status = 'superseded'"))
    async with tenant_session(sessions_for("deliver"), second) as session:
        rows = (await session.execute(text("SELECT id FROM sheets_revokes"))).all()
    assert rows == []
    async with tenant_session(sessions_for("deliver"), second) as session:
        with pytest.raises(DBAPIError, match="permission denied"):
            await session.execute(text("SELECT * FROM intake_sheets_queue_revoke()"))
    async with tenant_session(sessions_for("deliver"), second) as session:
        with pytest.raises(DBAPIError, match="permission denied"):
            await session.execute(text("SELECT * FROM intake_sheets_supersede_revokes()"))


_CLAIM = text("SELECT lease, token, failures FROM intake_sheets_claim_revoke(:id, :lease_s)")


async def _claim(
    sessions_for: SessionsFor, tenant: UUID, revoke_id: UUID, lease_s: int = 600
) -> list[Any]:
    async with tenant_session(sessions_for("deliver"), tenant) as session, session.begin():
        return list((await session.execute(_CLAIM, {"id": revoke_id, "lease_s": lease_s})).all())


async def test_deliver_reaches_a_token_only_through_its_claim(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    """Review M2: `deliver` reads every column of a revoke but its token, which only the claim
    returns, once, for a pending revoke of the caller's tenant that is due. Negative: a direct
    SELECT is refused, and the claim returns nothing for a revoke not yet due, one already
    leased, another tenant's, or with no tenant set; a lease out of bounds is refused."""
    tenant, other, google = new_tenant(), new_tenant(), RevokingGoogle()
    await _disconnect(tenant, google, admin_sql)
    [(revoke_id,)] = admin_sql.execute(
        "SELECT id FROM sheets_revokes WHERE tenant_id = %s", (tenant,)
    ).fetchall()
    async with tenant_session(sessions_for("deliver"), tenant) as session:
        with pytest.raises(DBAPIError, match="permission denied"):
            await session.execute(text("SELECT refresh_token FROM sheets_revokes"))
    async with tenant_session(sessions_for("deliver"), tenant) as session:
        assert (await session.execute(text("SELECT status FROM sheets_revokes"))).all() == [
            ("pending",)
        ]
    admin_sql.execute(
        "UPDATE sheets_revokes SET next_run_at = now() + interval '1 hour' WHERE id = %s",
        (revoke_id,),
    )
    assert await _claim(sessions_for, tenant, revoke_id) == []  # not due
    _due_now(admin_sql, tenant)
    assert await _claim(sessions_for, other, revoke_id) == []  # another tenant's
    async with sessions_for("deliver")() as session:
        with pytest.raises(DBAPIError, match="no tenant for this claim"):
            await session.execute(_CLAIM, {"id": revoke_id, "lease_s": 600})
    for lease_s in (0, 3601):
        with pytest.raises(DBAPIError, match="a lease is 1 to 3600 seconds"):
            await _claim(sessions_for, tenant, revoke_id, lease_s)
    [(lease, token, failures)] = await _claim(sessions_for, tenant, revoke_id)
    assert (token, failures) == (REFRESH, 0)
    assert admin_sql.execute(
        "SELECT run_lease, next_run_at > now() + interval '9 minutes' FROM sheets_revokes"
        " WHERE id = %s",
        (revoke_id,),
    ).fetchone() == (lease, True)
    assert await _claim(sessions_for, tenant, revoke_id) == []  # leased
    async with _exporter(sessions_for, google) as exporter:
        assert (await exporter.revoke(tenant, revoke_id)).outcome == "not_due"
    assert google.revokes() == []


async def test_a_reconnect_leaves_a_revoke_being_sent_and_is_a_409(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    """Review L2: a revoke an exporter holds a live lease on may be at Google now, so a
    reconnect neither supersedes it nor keeps anything of the new grant: a 409 (connect again
    shortly). Once the lease has run out the reconnect supersedes it as before."""
    tenant, google = new_tenant(), RevokingGoogle()
    await _disconnect(tenant, google, admin_sql)
    [(revoke_id,)] = admin_sql.execute(
        "SELECT id FROM sheets_revokes WHERE tenant_id = %s", (tenant,)
    ).fetchall()
    assert len(await _claim(sessions_for, tenant, revoke_id)) == 1
    async with _api(tenant, google, ON) as client:
        refused = await _connect(client, google)
    assert refused.status_code == 409
    assert "revoke of the earlier grant is in progress" in refused.text
    assert _revokes(admin_sql, tenant) == [("pending", REFRESH, 0, None, False)]
    assert _count(admin_sql, "sheets_targets", tenant) == 0
    assert _count(admin_sql, "sheets_tokens", tenant) == 0
    _due_now(admin_sql, tenant)  # the lease ran out (the exporter died mid-revoke)
    async with _api(tenant, google, ON) as client:
        assert (await _connect(client, google)).status_code == 200
    assert _revokes(admin_sql, tenant) == [("superseded", None, 0, None, True)]


async def test_the_revoke_definers_refuse_a_missing_tenant_and_public_samples(
    sessions_for: SessionsFor,
) -> None:
    """Review L3, L11 (negative): with no tenant set, the queue, supersede and shared-grant
    functions raise instead of answering for no one (a silent "no Drive connection" would send
    the revoke); the API's two refuse the public-samples tenant too."""
    for role, call in (
        ("api", "SELECT * FROM intake_sheets_queue_revoke()"),
        ("api", "SELECT * FROM intake_sheets_supersede_revokes()"),
        ("deliver", "SELECT intake_drive_shares_grant()"),
    ):
        async with sessions_for(role)() as session:
            with pytest.raises(DBAPIError, match="no tenant for this"):
                await session.execute(text(call))
    for call in (
        "SELECT * FROM intake_sheets_queue_revoke()",
        "SELECT * FROM intake_sheets_supersede_revokes()",
    ):
        async with tenant_session(sessions_for("api"), PUBLIC_SAMPLES_TENANT_ID) as session:
            with pytest.raises(DBAPIError, match="no tenant for this"):
                await session.execute(text(call))


async def test_the_exporter_loop_runs_the_revoke_pass_after_the_exports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review L11: `intake-worker sheets` (`run_exporter`) runs `revoke_due` on every tick,
    after `run_due`, whatever the setting (revokes queued while it was on are still sent), then
    the Drive output, which writes with the same grant (6.6, ADR 0026)."""
    calls: list[str] = []

    class Recording:
        sessions = http = None

        async def run_due(self) -> list[Any]:
            calls.append("run_due")
            return []

        async def revoke_due(self) -> list[Any]:
            calls.append("revoke_due")
            return []

    class Outputs:
        def __init__(self, *_: Any) -> None: ...

        async def run_due(self) -> list[Any]:
            calls.append("drive_outputs")
            return []

    @asynccontextmanager
    async def exporter(*_: Any) -> AsyncIterator[Recording]:
        yield Recording()

    monkeypatch.setattr(
        "intake_api.settings.load_settings", lambda service: SimpleNamespace(log_format="text")
    )
    monkeypatch.setattr(sheets.logs, "configure", lambda *a, **k: None)
    monkeypatch.setattr(sheets.observability, "init", lambda *a, **k: None)
    monkeypatch.setattr(sheets, "load_oauth_client", lambda *a: object())
    monkeypatch.setattr(sheets, "_exporter", exporter)
    monkeypatch.setattr("intake_api.drive_output.OutputExporter", Outputs)
    for flag in ("true", "false"):
        monkeypatch.setenv("INTAKE_SHEETS_REVOKE_ON_DISCONNECT", flag)
        calls.clear()
        assert await sheets.run_exporter(once=True) == 0
        assert calls == ["run_due", "revoke_due", "drive_outputs"], flag


@pytest.mark.parametrize("broken", ["run_due", "revoke_due", "drive_outputs"])
async def test_a_database_error_in_one_pass_leaves_the_others_running(
    broken: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Before 2026-12-31 a database error in an earlier pass skipped the later ones, the Drive
    output last, on every tick it happened."""
    ran: list[str] = []

    def named(name: str) -> Callable[[], Awaitable[None]]:
        async def run() -> None:
            ran.append(name)
            if name == broken:
                raise OperationalError("SELECT synthetic", {}, ConnectionError("synthetic"))

        return run

    passes = {name: named(name) for name in ("run_due", "revoke_due", "drive_outputs")}
    with caplog.at_level(logging.WARNING, logger="intake_api.sheets"):
        await sheets.run_passes(passes)
    assert ran == list(passes)
    [record] = caplog.records
    message = record.getMessage()
    assert broken in message and "ConnectionError" in message
    assert "SELECT" not in message


async def test_an_error_that_is_not_the_databases_still_ends_the_exporter() -> None:
    """Negative: a bug is not swallowed tick after tick."""

    async def bug() -> None:
        raise ValueError("synthetic")

    with pytest.raises(ValueError, match="synthetic"):
        await sheets.run_passes({"bug": bug})


async def _due(sessions_for: SessionsFor, google: FakeGoogle) -> list[tuple[UUID, UUID]]:
    async with _exporter(sessions_for, google) as exporter:
        return await exporter.revokes_due()
