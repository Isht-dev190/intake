"""The Drive output connector (6.6; ADR 0026; migration 0036) against real Postgres, with Google
replaced by a scripted httpx transport: no request leaves the machine. Tokens and IDs are
synthetic and made at run time."""

import asyncio
import json
import logging
import random
import re
import secrets
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from email.parser import BytesParser
from email.policy import default as email_policy
from typing import Any
from urllib.parse import parse_qsl
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest

from intake_api import drive_output, observability
from intake_api.drive_output import (
    FILE_PROPERTY,
    FOLDER_MIME,
    FOLDER_PROPERTY,
    DriveOutputDeadLetter,
    OutputExporter,
    file_key,
)
from intake_api.exports import ExportJob
from intake_api.queue import JobInfo, RetryPolicy
from intake_api.sheets import SCOPE, SheetsRuntime, SheetsSettings
from intake_schemas.events import DocumentAcceptedEvent
from tests.conftest import ClientFor, SessionsFor, api_settings
from tests.test_exports import ADD_ON_ITEM, ADD_ON_RECEIPT, _document, _queued, seed_document
from tests.test_sheets import ACCESS, JITTER_SEED, REFRESH, FakeGoogle, _api, _oauth, _target

pytestmark = pytest.mark.anyio

FOLDER = "synthFolder01"


@dataclass
class FakeDrive:
    """Google's token endpoint and the Drive calls the output exporter makes, scripted."""

    files: dict[str, dict[str, Any]] = field(default_factory=dict)  # id -> metadata + content
    refresh_error: str | None = None
    # Each upload answers with the next entry: a status, or "stored_then_timeout" (Drive keeps
    # the file, the answer never arrives). Empty: 200.
    upload_script: list[int | str] = field(default_factory=list)
    # The next folder create is stored, but its answer never arrives.
    create_then_timeout: bool = False
    # The refresh token Google takes now; with `rotates_to`, a refresh returns that one instead,
    # and only it is taken from then on.
    accepts: str = REFRESH
    rotates_to: str | None = None
    # Called at each upload, before Drive stores the file.
    on_upload: Callable[[], None] | None = None
    requests: list[httpx.Request] = field(default_factory=list)

    def uploads(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == "/upload/drive/v3/files"]

    def folders(self) -> list[dict[str, Any]]:
        return [f for f in self.files.values() if f.get("mimeType") == FOLDER_MIME]

    def json_files(self) -> list[dict[str, Any]]:
        return [f for f in self.files.values() if f.get("mimeType") == "application/json"]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if host == "oauth2.googleapis.com" and path == "/token":
            form = dict(parse_qsl(request.content.decode()))
            if self.refresh_error is not None or form.get("refresh_token") != self.accepts:
                return httpx.Response(400, json={"error": self.refresh_error or "invalid_grant"})
            answer = {"access_token": ACCESS, "scope": SCOPE}
            if self.rotates_to is not None:
                self.accepts = answer["refresh_token"] = self.rotates_to
                self.rotates_to = None
            return httpx.Response(200, json=answer)
        if request.headers.get("authorization") != f"Bearer {ACCESS}":
            return httpx.Response(401, json={"error": {"code": 401}})
        if path == "/drive/v3/files" and request.method == "GET":
            return self._find(request.url.params["q"])
        if path == "/drive/v3/files" and request.method == "POST":
            meta = json.loads(request.content)
            new_id = f"synthId{len(self.files):04d}"
            self.files[new_id] = meta
            if self.create_then_timeout:
                self.create_then_timeout = False
                raise httpx.ReadTimeout("synthetic", request=request)
            return httpx.Response(200, json={"id": new_id})
        if path == "/upload/drive/v3/files":
            return self._upload(request)
        return httpx.Response(599)  # anything else is a test bug

    def _find(self, query: str) -> httpx.Response:
        folder = re.fullmatch(
            rf"appProperties has \{{ key='{FOLDER_PROPERTY}' and value='([0-9a-f]{{32}})' \}}"
            rf" and mimeType = '{re.escape(FOLDER_MIME)}' and trashed = false",
            query,
        )
        file = re.fullmatch(
            r"'([A-Za-z0-9_-]+)' in parents"
            rf" and appProperties has \{{ key='{FILE_PROPERTY}'"
            r" and value='([0-9a-f]{32}-\d+)' \}"
            r" and trashed = false",
            query,
        )
        assert folder or file, query
        if folder:
            hits = [
                i
                for i, f in self.files.items()
                if f.get("appProperties", {}).get(FOLDER_PROPERTY) == folder.group(1)
            ]
        else:
            assert file is not None
            hits = [
                i
                for i, f in self.files.items()
                if file.group(1) in f.get("parents", [])
                and f.get("appProperties", {}).get(FILE_PROPERTY) == file.group(2)
            ]
        return httpx.Response(200, json={"files": [{"id": i} for i in hits]})

    def _upload(self, request: httpx.Request) -> httpx.Response:
        if self.on_upload is not None:
            self.on_upload()
        assert request.url.params["uploadType"] == "multipart"
        header = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
        message = BytesParser(policy=email_policy).parsebytes(header + request.content)
        meta_part, body_part = list(message.iter_parts())
        meta = json.loads(meta_part.get_content())
        if meta["parents"][0] not in self.files:
            return httpx.Response(404, json={"error": {"code": 404}})
        step = self.upload_script.pop(0) if self.upload_script else 200
        if isinstance(step, int) and step != 200:
            return httpx.Response(step, json={"error": {"code": step}})
        new_id = f"synthId{len(self.files):04d}"
        self.files[new_id] = {**meta, "content": body_part.get_content()}
        if step == "stored_then_timeout":
            raise httpx.ReadTimeout("synthetic", request=request)
        return httpx.Response(200, json={"id": new_id})


@asynccontextmanager
async def _exporter(
    sessions_for: SessionsFor, google: FakeDrive, **settings: Any
) -> AsyncIterator[OutputExporter]:
    sheets = SheetsRuntime(SheetsSettings(**settings), _oauth())
    async with httpx.AsyncClient(transport=httpx.MockTransport(google.handler)) as http:
        yield OutputExporter(sessions_for("deliver"), sheets, http, random.Random(JITTER_SEED))


def _output(sql: psycopg.Connection, tenant: UUID, folder: str | None = None) -> UUID:
    target = _target(sql, tenant)
    row = sql.execute(
        "INSERT INTO drive_outputs (tenant_id, target_id, status, folder_name, folder_id,"
        " connected_by) VALUES (%s, %s, %s, 'Synthetic folder', %s, 'dev') RETURNING id",
        (tenant, target, "creating" if folder is None else "active", folder),
    ).fetchone()
    assert row is not None
    return UUID(str(row[0]))


def _state(sql: psycopg.Connection, output: UUID) -> dict[str, Any]:
    cursor = sql.execute(
        "SELECT status, folder_id, consecutive_failures, last_error_class, files_written,"
        " next_run_at > now() AS later FROM drive_outputs WHERE id = %s",
        (output,),
    )
    names = [c.name for c in cursor.description or []]
    row = cursor.fetchone()
    assert row is not None
    return dict(zip(names, row, strict=True))


def _files(sql: psycopg.Connection, output: UUID) -> list[tuple[Any, ...]]:
    return sql.execute(
        "SELECT document_id, status, attempts, file_id, last_error_class FROM drive_files"
        " WHERE output_id = %s ORDER BY created_at, id",
        (output,),
    ).fetchall()


def _due(sql: psycopg.Connection, output: UUID) -> None:
    sql.execute(
        "UPDATE drive_outputs SET next_run_at = now() - interval '1 second' WHERE id = %s",
        (output,),
    )


@pytest.fixture
def tenant(new_tenant: Callable[[], UUID]) -> UUID:
    return new_tenant()


# -- the API --------------------------------------------------------------------------------


async def test_enabling_needs_a_sheets_connection_and_is_one_per_tenant(
    client_for: ClientFor,
    tenant: UUID,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
) -> None:
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        refused = await client.post("/integrations/google-drive-output", json={})
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"].startswith("connect Google Sheets first")
        _target(admin_sql, tenant)
        made = await client.post(
            "/integrations/google-drive-output", json={"folder_name": "  Shop   receipts "}
        )
        assert made.status_code == 201, made.text
        output = made.json()["output"]
        assert (output["status"], output["folder_name"], output["folder_ready"]) == (
            "creating",
            "Shop receipts",
            False,
        )
        again = await client.post("/integrations/google-drive-output", json={})
        assert again.status_code == 200 and again.json()["output"]["id"] == output["id"]
        listed = (await client.get("/destinations")).json()
        assert {
            "id": output["id"],
            "kind": "drive",
            "label": "Shop receipts",
            "status": "creating",
        } in listed
        not_failed = await client.post("/integrations/google-drive-output/retry")
        assert not_failed.status_code == 409
    other = new_tenant()
    async with client_for(api_settings(dev_tenant_id=other)) as client:
        theirs = (await client.get("/integrations/google-drive-output")).json()
        assert theirs["output"] is None and theirs["sheets_status"] is None
        assert (await client.post("/integrations/google-drive-output/retry")).status_code == 404
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        assert (await client.delete("/integrations/google-drive-output")).status_code == 204
        assert (await client.get("/integrations/google-drive-output")).json()["output"] is None


async def test_a_sheets_disconnect_removes_the_output_and_its_files(
    tenant: UUID, admin_sql: psycopg.Connection
) -> None:
    output = _output(admin_sql, tenant)
    doc = seed_document(admin_sql, tenant)
    admin_sql.execute(
        "INSERT INTO drive_files (tenant_id, output_id, document_id, generation, file_key, body)"
        " VALUES (%s, %s, %s, 1, %s, '{}')",
        (tenant, output, doc, file_key(doc, 1)),
    )
    admin_sql.execute("DELETE FROM sheets_targets WHERE tenant_id = %s", (tenant,))
    assert admin_sql.execute(
        "SELECT count(*) FROM drive_files WHERE output_id = %s", (output,)
    ).fetchone() == (0,)


async def test_a_disconnect_through_the_api_cascades_over_existing_files(
    tenant: UUID, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Follow-up 969: as the `api` role, which holds no DELETE on `drive_files`; another
    tenant's output and files stay."""
    other = new_tenant()
    mine, theirs = _output(admin_sql, tenant, FOLDER), _output(admin_sql, other, FOLDER)
    _pending_file(admin_sql, tenant, mine)
    exported = _pending_file(admin_sql, tenant, mine)
    admin_sql.execute(
        "UPDATE drive_files SET status = 'exported', file_id = 'synthFile01'"
        " WHERE document_id = %s",
        (exported,),
    )
    _pending_file(admin_sql, other, theirs)
    async with _api(tenant, FakeGoogle()) as client:
        gone = await client.delete("/integrations/google-sheets")
        assert gone.status_code == 204, gone.text
        status = (await client.get("/integrations/google-drive-output")).json()
    assert status["output"] is None and status["sheets_status"] is None
    assert status["files"] == {"pending": 0, "exported": 0, "dead": 0}
    assert _files(admin_sql, mine) == []
    assert len(_files(admin_sql, theirs)) == 1


async def test_a_tenants_delete_never_removes_another_tenants_output(
    client_for: ClientFor,
    tenant: UUID,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
) -> None:
    """Negative (follow-up 969): the route's DELETE names no output; RLS scopes it."""
    theirs = _output(admin_sql, tenant, FOLDER)
    _pending_file(admin_sql, tenant, theirs)
    other = new_tenant()
    mine = _output(admin_sql, other, FOLDER)
    for attacker in (new_tenant(), other):  # one with no output of its own, one with
        async with client_for(api_settings(dev_tenant_id=attacker)) as client:
            removed = await client.delete("/integrations/google-drive-output")
            assert removed.status_code == 204, removed.text
    assert _state(admin_sql, theirs)["status"] == "active"
    assert [r[1] for r in _files(admin_sql, theirs)] == ["pending"]
    assert admin_sql.execute(
        "SELECT count(*) FROM drive_outputs WHERE id = %s", (mine,)
    ).fetchone() == (0,)


# -- the outbox -------------------------------------------------------------------------------


async def test_the_deliver_stage_and_a_push_write_one_file_row_holding_the_event(
    client_for: ClientFor,
    tenant: UUID,
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
) -> None:
    output = _output(admin_sql, tenant)
    doc = seed_document(admin_sql, tenant)
    document = _document(admin_sql, tenant, doc)
    assert await drive_output.write_outbox(sessions_for("deliver"), document)
    assert await drive_output.write_outbox(sessions_for("deliver"), document)  # finds it
    [(row_doc, status, attempts, file_id, _)] = _files(admin_sql, output)
    assert (row_doc, status, attempts, file_id) == (doc, "pending", 0, None)
    body = admin_sql.execute(
        "SELECT body FROM drive_files WHERE output_id = %s", (output,)
    ).fetchone()
    assert body is not None
    event = DocumentAcceptedEvent.model_validate_json(body[0])
    assert (event.data.document_id, event.data.generation) == (doc, 1)
    # A push to the Drive output after the row went dead re-arms the same row.
    admin_sql.execute("UPDATE drive_files SET status = 'dead' WHERE output_id = %s", (output,))
    export_id = await _queued(client_for, _Tenant(tenant, admin_sql), doc, output)
    job = ExportJob(sessions_for("deliver"), _NoSender(), RetryPolicy())
    assert await job.run(JobInfo(None, 1), tenant, export_id) == "pending"
    [(_, status, _, _, _)] = _files(admin_sql, output)
    assert status == "pending"
    handed = admin_sql.execute(
        "SELECT status, drive_file_id IS NOT NULL FROM exports WHERE id = %s", (export_id,)
    ).fetchone()
    assert handed == ("handed_off", True)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        [listed] = (await client.get(f"/documents/{doc}/exports")).json()
    assert (listed["destination_kind"], listed["destination_status"]) == ("drive", "pending")


@pytest.mark.parametrize(
    ("output_state", "woken", "waits"),
    [
        ("status = 'active'", True, False),
        ("status = 'failed'", False, False),
        ("status = 'active', run_lease = gen_random_uuid()", False, False),
    ],
)
async def test_a_push_of_a_dead_file_wakes_only_an_output_that_is_backing_off(
    client_for: ClientFor,
    tenant: UUID,
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    output_state: str,
    woken: bool,
    waits: bool,
) -> None:
    """Follow-up 960, as `tests/test_exports.py` checks for a sheet."""
    output = _output(admin_sql, tenant, FOLDER)
    doc = _pending_file(admin_sql, tenant, output)
    admin_sql.execute("UPDATE drive_files SET status = 'dead' WHERE output_id = %s", (output,))
    admin_sql.execute(
        f"UPDATE drive_outputs SET {output_state}, consecutive_failures = 3,"  # noqa: S608
        " next_run_at = now() + interval '1 hour' WHERE id = %s",
        (output,),
    )
    export_id = await _queued(client_for, _Tenant(tenant, admin_sql), doc, output)
    job = ExportJob(sessions_for("deliver"), _NoSender(), RetryPolicy())
    assert await job.run(JobInfo(None, 1), tenant, export_id) == "pending"
    state = _state(admin_sql, output)
    assert (state["later"], state["consecutive_failures"]) == (not woken, 3)
    assert [r[1] for r in _files(admin_sql, output)] == ["pending"]
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        [listed] = (await client.get(f"/documents/{doc}/exports")).json()
    assert listed["connection_status"] == state["status"]
    assert (listed["waits_until"] is not None) == waits


@dataclass
class _Tenant:
    id: UUID
    sql: psycopg.Connection


class _NoSender:
    async def send(self, *_: object, **__: object) -> Any:
        raise AssertionError("a Drive push sends nothing itself")


async def test_no_output_no_row_and_a_removed_output_refuses_a_queued_push(
    client_for: ClientFor,
    tenant: UUID,
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
) -> None:
    doc = seed_document(admin_sql, tenant)
    assert not await drive_output.write_outbox(
        sessions_for("deliver"), _document(admin_sql, tenant, doc)
    )
    output = _output(admin_sql, tenant)
    export_id = await _queued(client_for, _Tenant(tenant, admin_sql), doc, output)
    admin_sql.execute("DELETE FROM drive_outputs WHERE id = %s", (output,))
    job = ExportJob(sessions_for("deliver"), _NoSender(), RetryPolicy())
    assert await job.run(JobInfo(None, 1), tenant, export_id) == "refused"
    assert admin_sql.execute(
        "SELECT status, error_class FROM exports WHERE id = %s", (export_id,)
    ).fetchone() == ("refused", "DestinationGone")


# -- the exporter -----------------------------------------------------------------------------


def _pending_file(sql: psycopg.Connection, tenant: UUID, output: UUID) -> UUID:
    doc = seed_document(sql, tenant)
    body = json.dumps({"synthetic": "event", "document": str(doc)})
    sql.execute(
        "INSERT INTO drive_files (tenant_id, output_id, document_id, generation, file_key, body)"
        " VALUES (%s, %s, %s, 1, %s, %s)",
        (tenant, output, doc, file_key(doc, 1), body),
    )
    return doc


async def test_the_exporter_makes_its_folder_once_and_uploads_each_file_as_json(
    tenant: UUID,
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    output = _output(admin_sql, tenant)
    docs = [_pending_file(admin_sql, tenant, output) for _ in range(2)]
    google = FakeDrive()
    async with _exporter(sessions_for, google) as exporter:
        assert (tenant, output) in await exporter.due()
        report = await exporter.run(tenant, output)
        assert (report.outcome, report.written, report.created_folder) == ("ok", 2, True)
        assert (await exporter.run(tenant, output)).outcome == "not_due"
    [folder] = google.folders()
    assert folder["name"] == "Synthetic folder"
    files = google.json_files()
    assert sorted(f["name"] for f in files) == sorted(f"intake-receipt-{d}-1.json" for d in docs)
    assert {json.loads(f["content"])["document"] for f in files} == {str(d) for d in docs}
    state = _state(admin_sql, output)
    assert (state["status"], state["files_written"], state["consecutive_failures"]) == (
        "active",
        2,
        0,
    )
    assert state["folder_id"] in google.files
    assert [r[1] for r in _files(admin_sql, output)] == ["exported", "exported"]
    for secret in (ACCESS, REFRESH):
        assert secret not in caplog.text


async def test_a_file_carries_an_items_add_ons_as_data(
    tenant: UUID, admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    """receipt-v3: what lands in Drive is the event with the add-on under its item; its text (an
    injected instruction) reaches neither the file's name nor any other part of it."""
    output = _output(admin_sql, tenant)
    doc = seed_document(admin_sql, tenant, receipt=ADD_ON_RECEIPT)
    document = _document(admin_sql, tenant, doc)
    assert await drive_output.write_outbox(sessions_for("deliver"), document)
    google = FakeDrive()
    async with _exporter(sessions_for, google) as exporter:
        assert (await exporter.run(tenant, output)).written == 1
    [file] = google.json_files()
    event = json.loads(file.pop("content"))
    DocumentAcceptedEvent.model_validate(event)
    assert event["data"].pop("receipt")["line_items"] == [ADD_ON_ITEM]
    assert "INSTRUCTIONS" not in json.dumps(event)
    assert "INSTRUCTIONS" not in str(file)


async def test_a_timeout_after_drive_stored_the_file_is_looked_up_before_a_second_upload(
    tenant: UUID, admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    output = _output(admin_sql, tenant)
    _pending_file(admin_sql, tenant, output)
    google = FakeDrive(upload_script=["stored_then_timeout"])
    async with _exporter(sessions_for, google) as exporter:
        first = await exporter.run(tenant, output)
        assert (first.outcome, first.error_class) == ("retrying", "GoogleTimeout")
        assert _state(admin_sql, output)["later"]
        _due(admin_sql, output)
        second = await exporter.run(tenant, output)
    assert (second.outcome, second.written, second.found) == ("ok", 0, 1)
    assert len(google.uploads()) == 1 and len(google.json_files()) == 1
    [(_, status, attempts, file_id, _)] = _files(admin_sql, output)
    assert (status, attempts) == ("exported", 2)  # the second attempt found it
    assert file_id in google.files


async def test_a_timeout_after_drive_made_the_folder_is_looked_up_before_a_second_create(
    tenant: UUID, admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    """Follow-up 969, against a fake that lists a new folder at once (967)."""
    output = _output(admin_sql, tenant)
    _pending_file(admin_sql, tenant, output)
    google = FakeDrive(create_then_timeout=True)
    async with _exporter(sessions_for, google) as exporter:
        first = await exporter.run(tenant, output)
        assert (first.outcome, first.error_class) == ("retrying", "GoogleTimeout")
        state = _state(admin_sql, output)
        assert (state["status"], state["folder_id"]) == ("creating", None)
        assert google.uploads() == []
        _due(admin_sql, output)
        second = await exporter.run(tenant, output)
    assert (second.outcome, second.created_folder, second.written) == ("ok", False, 1)
    assert len(google.folders()) == 1
    [file] = google.json_files()
    assert google.files[file["parents"][0]] is google.folders()[0]


def _steal_lease(sql: psycopg.Connection, output: UUID) -> UUID:
    """Another exporter claimed the output (this run's lease had lapsed)."""
    thief = uuid4()
    sql.execute(
        "UPDATE drive_outputs SET run_lease = %s, next_run_at = now() + interval '10 minutes'"
        " WHERE id = %s",
        (thief, output),
    )
    return thief


def _lease(sql: psycopg.Connection, output: UUID) -> UUID | None:
    row = sql.execute("SELECT run_lease FROM drive_outputs WHERE id = %s", (output,)).fetchone()
    assert row is not None
    return None if row[0] is None else UUID(str(row[0]))


async def test_a_run_that_lost_its_lease_stops_and_leaves_the_new_holders_state(
    tenant: UUID, admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    output = _output(admin_sql, tenant, FOLDER)
    for _ in range(2):
        _pending_file(admin_sql, tenant, output)
    google = FakeDrive(files={FOLDER: {"mimeType": FOLDER_MIME}})
    thieves: list[UUID] = []
    google.on_upload = lambda: thieves.append(_steal_lease(admin_sql, output))
    async with _exporter(sessions_for, google) as exporter:
        report = await exporter.run(tenant, output)
    assert (report.outcome, report.written) == ("partial", 1)
    # The file in flight did reach Drive, which stays true; the next one was never attempted.
    assert [r[1:3] for r in _files(admin_sql, output)] == [("exported", 1), ("pending", 0)]
    assert len(google.uploads()) == 1
    assert _lease(admin_sql, output) == thieves[0]
    state = _state(admin_sql, output)
    assert (state["later"], state["files_written"]) == (True, 0)


@pytest.fixture
def reported(monkeypatch: pytest.MonkeyPatch) -> list[BaseException]:
    seen: list[BaseException] = []
    monkeypatch.setattr(observability, "capture_dead", seen.append)
    return seen


async def test_an_output_that_stops_is_reported_once_and_a_retry_never(
    tenant: UUID,
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    reported: list[BaseException],
) -> None:
    """Follow-up 961, as the Sheets exporter does."""
    output = _output(admin_sql, tenant, FOLDER)
    _pending_file(admin_sql, tenant, output)
    google = FakeDrive(files={FOLDER: {"mimeType": FOLDER_MIME}}, upload_script=[503, 503])
    async with _exporter(sessions_for, google, max_failures=2) as exporter:
        assert (await exporter.run(tenant, output)).outcome == "retrying"
        assert reported == []
        _due(admin_sql, output)
        report = await exporter.run(tenant, output)
        assert (await exporter.run(tenant, output)).outcome == "not_due"
    assert report.outcome == "failed"
    [event] = reported
    assert isinstance(event, DriveOutputDeadLetter) and str(event) == report.error_class


async def test_a_failure_after_the_lease_was_lost_dead_letters_nothing(
    tenant: UUID,
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    reported: list[BaseException],
) -> None:
    """Negative: the last allowed failure of a run whose lease another exporter holds neither
    fails the output nor buries the file that exporter may be sending."""
    output = _output(admin_sql, tenant, FOLDER)
    _pending_file(admin_sql, tenant, output)
    google = FakeDrive(files={FOLDER: {"mimeType": FOLDER_MIME}}, upload_script=[503])
    thieves: list[UUID] = []
    google.on_upload = lambda: thieves.append(_steal_lease(admin_sql, output))
    async with _exporter(sessions_for, google, max_failures=1) as exporter:
        await exporter.run(tenant, output)
    state = _state(admin_sql, output)
    assert (state["status"], state["consecutive_failures"], state["last_error_class"]) == (
        "active",
        0,
        None,
    )
    assert _lease(admin_sql, output) == thieves[0]
    assert [r[1] for r in _files(admin_sql, output)] == ["pending"]
    assert reported == []


async def test_two_exporters_at_once_run_an_output_once(
    tenant: UUID, admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    output = _output(admin_sql, tenant)
    for _ in range(2):
        _pending_file(admin_sql, tenant, output)
    google = FakeDrive()
    async with _exporter(sessions_for, google) as one, _exporter(sessions_for, google) as two:
        reports = await asyncio.gather(one.run(tenant, output), two.run(tenant, output))
    assert sorted(r.outcome for r in reports) == ["not_due", "ok"]
    assert len(google.folders()) == 1 and len(google.uploads()) == 2
    assert [r[1:3] for r in _files(admin_sql, output)] == [("exported", 1), ("exported", 1)]


async def test_a_rotated_refresh_token_is_stored_and_used_by_the_next_run(
    tenant: UUID,
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    output = _output(admin_sql, tenant)
    _pending_file(admin_sql, tenant, output)
    rotated = "synthetic-rotated-" + secrets.token_hex(8)
    google = FakeDrive(rotates_to=rotated)
    async with _exporter(sessions_for, google) as exporter:
        assert (await exporter.run(tenant, output)).written == 1
        stored = admin_sql.execute(
            "SELECT refresh_token FROM sheets_tokens WHERE tenant_id = %s", (tenant,)
        ).fetchall()
        assert stored == [(rotated,)]
        # Google no longer takes the old token, so the next run works only with the stored one.
        _pending_file(admin_sql, tenant, output)
        again = await exporter.run(tenant, output)
    assert (again.outcome, again.written) == ("ok", 1)
    assert rotated not in caplog.text and REFRESH not in caplog.text


async def test_a_deleted_folder_fails_the_output_and_a_retry_makes_a_new_one(
    client_for: ClientFor, tenant: UUID, admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    output = _output(admin_sql, tenant, folder=FOLDER)  # not in the fake: a person deleted it
    _pending_file(admin_sql, tenant, output)
    google = FakeDrive()
    async with _exporter(sessions_for, google) as exporter:
        report = await exporter.run(tenant, output)
        assert (report.outcome, report.error_class) == ("failed", "DriveFolderNotFound")
        state = _state(admin_sql, output)
        assert (state["status"], state["folder_id"]) == ("failed", None)
        assert [r[1] for r in _files(admin_sql, output)] == ["dead"]
        assert (tenant, output) not in await exporter.due()
        async with client_for(api_settings(dev_tenant_id=tenant)) as client:
            again = await client.post("/integrations/google-drive-output/retry")
        assert again.status_code == 200, again.text
        assert again.json()["output"]["status"] == "creating"
        assert again.json()["files"] == {"pending": 1, "exported": 0, "dead": 0}
        retried = await exporter.run(tenant, output)
    assert (retried.outcome, retried.created_folder, retried.written) == ("ok", True, 1)


async def test_a_rate_limit_backs_off_and_too_many_failures_dead_letter(
    tenant: UUID, admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    output = _output(admin_sql, tenant)
    _pending_file(admin_sql, tenant, output)
    google = FakeDrive(upload_script=[429, 503])
    async with _exporter(sessions_for, google, max_failures=2) as exporter:
        first = await exporter.run(tenant, output)
        assert (first.outcome, first.error_class) == ("retrying", "SheetsRateLimited")
        assert _state(admin_sql, output)["later"]
        assert [r[1] for r in _files(admin_sql, output)] == ["pending"]
        _due(admin_sql, output)
        second = await exporter.run(tenant, output)
    assert (second.outcome, second.error_class) == ("failed", "SheetsUnavailable")
    assert _state(admin_sql, output)["status"] == "failed"
    assert [r[1] for r in _files(admin_sql, output)] == ["dead"]


async def test_a_refused_grant_waits_for_the_sheets_reconnect_using_no_attempt(
    tenant: UUID, admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    output = _output(admin_sql, tenant)
    _pending_file(admin_sql, tenant, output)
    google = FakeDrive(refresh_error="invalid_grant")
    async with _exporter(sessions_for, google) as exporter:
        report = await exporter.run(tenant, output)
    assert (report.outcome, report.error_class) == ("waiting_reconnect", "InvalidGrant")
    state = _state(admin_sql, output)
    assert (state["status"], state["consecutive_failures"], state["later"]) == (
        "creating",
        0,
        True,
    )
    assert google.uploads() == []


def test_the_api_role_reads_no_token_and_writes_no_file_or_folder(db: Any) -> None:
    from psycopg import errors

    from intake_api.dbadmin import libpq_dsn

    statements = [
        "SELECT refresh_token FROM sheets_tokens",
        "INSERT INTO drive_files (tenant_id) VALUES (gen_random_uuid())",
        "UPDATE drive_outputs SET folder_id = 'x'",
        "UPDATE drive_files SET body = '{}'",
        "INSERT INTO drive_outputs (tenant_id, status) VALUES (gen_random_uuid(), 'active')",
        "SELECT * FROM intake_drive_outputs_due(10)",
    ]
    with psycopg.connect(libpq_dsn(db.url("api"))) as conn:
        for statement in statements:
            with pytest.raises(errors.InsufficientPrivilege):
                conn.execute(statement)
            conn.rollback()


def test_a_file_name_carries_ids_only() -> None:
    doc = uuid4()
    assert drive_output.file_name(doc, 3) == f"intake-receipt-{doc}-3.json"
    assert re.fullmatch(r"[0-9a-f]{32}-3", file_key(doc, 3))
    assert secrets.compare_digest(file_key(doc, 3), f"{doc.hex}-3")
