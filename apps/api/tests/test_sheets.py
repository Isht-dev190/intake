"""Google Sheets export (S6.5, ADR 0025) against real Postgres, with Google replaced by a
scripted httpx transport: no request leaves the machine. Every token, ID and value here is
synthetic, and the secrets are made at run time."""

import asyncio
import json
import random
import re
import secrets
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlsplit
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest

from intake_api import sheets as sheets_module
from intake_api import worker
from intake_api.app import create_app
from intake_api.dbadmin import libpq_dsn
from intake_api.deliver import DeliverStage, WebhookSender
from intake_api.drive import BINDING_COOKIE as DRIVE_BINDING_COOKIE
from intake_api.drive import (
    DriveRuntime,
    DriveSettings,
    OAuthClient,
    code_challenge,
    parse_oauth_client,
)
from intake_api.queue import JobInfo
from intake_api.sheets import (
    BINDING_COOKIE,
    CELL_RULE,
    HEADER,
    KEY_SCAN_MARGIN_ROWS,
    MAX_CELL_CHARS,
    ROW_KEY_PREFIX,
    SCOPE,
    TAB,
    DeliverStageWithSheets,
    Exporter,
    RunReport,
    SheetsRuntime,
    SheetsSettings,
    grant_refusal,
    guard_cell,
    key_range,
    range_end_row,
    row_cells,
    row_key,
    write_outbox,
)
from intake_api.stages import Document, Outcome, StageRunner
from tests.conftest import TENANT_A, Db, SessionsFor, api_settings, service_settings
from tests.test_deliver import Accepted, accepted  # noqa: F401 (fixtures)
from tests.test_extract import extract_for, parsed  # noqa: F401 (fixtures)
from tests.test_parse import new_upload, runner_for  # noqa: F401 (fixtures)
from tests.test_queue import NO_WAIT
from tests.test_validate import extracted, validator  # noqa: F401 (fixtures)

pytestmark = pytest.mark.anyio

REDIRECT = "http://127.0.0.1:8000/integrations/google-sheets/callback"
DRIVE_REDIRECT = "http://127.0.0.1:8000/integrations/google-drive/callback"
# Made at run time: nothing here is, or looks like, a real credential.
CLIENT_SECRET = "synthetic-" + secrets.token_hex(8)
REFRESH = "synthetic-refresh-" + secrets.token_hex(8)
ACCESS = "synthetic-access-" + secrets.token_hex(8)
SHEET = "synthSheet01"
# Full jitter (ADR 0015) draws from 0 up, so an unseeded back-off can be over before the test's
# next statement, and "backing off: not due" fails (follow-up 981). This seed's first five draws
# are 0.07 of the bound or more: over 2 s with the default 30 s base.
JITTER_SEED = 7


def _client_raw() -> bytes:
    return json.dumps(
        {
            "web": {
                "client_id": "synthetic-client.apps.googleusercontent.com",
                "client_secret": CLIENT_SECRET,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": [DRIVE_REDIRECT, REDIRECT],
            }
        }
    ).encode()


def _oauth() -> OAuthClient:
    return parse_oauth_client(_client_raw(), REDIRECT)


def _drive_oauth() -> OAuthClient:
    """Drive intake's view of the same OAuth client (ADR 0025: one client for both)."""
    return parse_oauth_client(_client_raw(), DRIVE_REDIRECT)


@dataclass
class FakeSheet:
    tabs: list[dict[str, Any]] = field(default_factory=lambda: [{"sheetId": 0, "title": "Sheet1"}])
    frozen: int = 0
    header: list[str] | None = None
    rows: list[list[Any]] = field(default_factory=list)


@dataclass
class FakeGoogle:
    """Google's token endpoint, Drive files.list and files.create, and the Sheets calls the
    exporter makes, scripted."""

    sheets: dict[str, FakeSheet] = field(default_factory=dict)
    files: dict[str, dict[str, Any]] = field(default_factory=dict)  # Drive id -> metadata
    expected_challenge: str | None = None
    granted_scope: str = SCOPE
    refresh_error: str | None = None
    # Each append answers with the next entry: a status, or "applied_then_timeout" (Google
    # writes the rows, the answer never arrives). Empty: 200.
    append_script: list[int | str] = field(default_factory=list)
    create_then_timeout: bool = False
    requests: list[httpx.Request] = field(default_factory=list)

    def with_sheet(self, sheet_id: str = SHEET) -> FakeSheet:
        sheet = FakeSheet(tabs=[{"sheetId": 0, "title": TAB}], frozen=1, header=list(HEADER))
        self.sheets[sheet_id] = sheet
        return sheet

    def calls(self, kind: str) -> list[httpx.Request]:
        return [r for r in self.requests if _kind(r) == kind]

    def appended(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.calls("append")]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if host == "oauth2.googleapis.com" and path == "/token":
            return self._token(dict(parse_qsl(request.content.decode())))
        if request.headers.get("authorization") != f"Bearer {ACCESS}":
            return httpx.Response(401, json={"error": {"code": 401, "status": "UNAUTHENTICATED"}})
        if host == "www.googleapis.com" and path == "/drive/v3/files":
            return self._drive(request)
        if host == "sheets.googleapis.com":
            return self._sheets(request)
        return httpx.Response(599)  # anything else is a test bug

    def _token(self, form: dict[str, str]) -> httpx.Response:
        if form.get("client_secret") != CLIENT_SECRET:
            return httpx.Response(401, json={"error": "invalid_client"})
        if form.get("grant_type") == "authorization_code":
            if form.get("code") != "synthetic-code" or (
                code_challenge(form.get("code_verifier", "")) != self.expected_challenge
            ):
                return httpx.Response(400, json={"error": "invalid_grant"})
            if form.get("redirect_uri") != REDIRECT:
                return httpx.Response(400, json={"error": "redirect_uri_mismatch"})
            body = {"access_token": ACCESS, "refresh_token": REFRESH, "scope": self.granted_scope}
            return httpx.Response(200, json={**body, "expires_in": 3599})
        if form.get("grant_type") == "refresh_token":
            if self.refresh_error is not None or form.get("refresh_token") != REFRESH:
                return httpx.Response(400, json={"error": self.refresh_error or "invalid_grant"})
            return httpx.Response(200, json={"access_token": ACCESS, "scope": SCOPE})
        return httpx.Response(400, json={"error": "unsupported_grant_type"})

    def _drive(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            match = re.fullmatch(
                r"appProperties has \{ key='intakeSheet' and value='([0-9a-f]{32})' \}"
                r" and trashed = false",
                request.url.params["q"],
            )
            assert match, request.url.params["q"]
            found = [
                {"id": i}
                for i, f in self.files.items()
                if f["appProperties"].get("intakeSheet") == match.group(1)
            ]
            return httpx.Response(200, json={"files": found})
        body = json.loads(request.content)
        assert body["mimeType"] == "application/vnd.google-apps.spreadsheet"
        new_id = f"created{len(self.files)}"
        self.files[new_id] = body
        self.sheets[new_id] = FakeSheet()
        if self.create_then_timeout:
            self.create_then_timeout = False
            raise httpx.ReadTimeout("synthetic", request=request)
        return httpx.Response(200, json={"id": new_id})

    def _sheets(self, request: httpx.Request) -> httpx.Response:
        kind = _kind(request)
        match = re.match(r"/v4/spreadsheets/([A-Za-z0-9_-]+)", request.url.path)
        assert match
        sheet = self.sheets.get(match.group(1))
        if sheet is None:
            return httpx.Response(404, json={"error": {"code": 404, "status": "NOT_FOUND"}})
        if kind == "get":
            return httpx.Response(200, json={"sheets": [{"properties": t} for t in sheet.tabs]})
        if kind == "batchUpdate":
            for item in json.loads(request.content)["requests"]:
                if "updateSheetProperties" in item:
                    props = item["updateSheetProperties"]["properties"]
                    tab = next(t for t in sheet.tabs if t["sheetId"] == props["sheetId"])
                    tab["title"] = props["title"]
                    sheet.frozen = props["gridProperties"]["frozenRowCount"]
                if "updateCells" in item:
                    values = item["updateCells"]["rows"][0]["values"]
                    sheet.header = [v["userEnteredValue"]["stringValue"] for v in values]
            return httpx.Response(200, json={"replies": []})
        if kind == "keys":
            # The column from the range's first row down: row 1 is the header, row n is
            # `rows[n - 2]` (follow-up 169 reads from a row; `A:A` is the whole column).
            column = [*(sheet.header or [])[:1], *(row[0] for row in sheet.rows)]
            a1 = request.url.path.rsplit("/values/", 1)[1]
            start = re.fullmatch(rf"{TAB}!A(?:(\d+))?:A", a1)
            assert start, a1
            keys = column[int(start.group(1) or 1) - 1 :]
            return httpx.Response(200, json={"values": [keys] if keys else []})
        if kind == "append":
            params = request.url.params
            assert params["valueInputOption"] == "RAW"
            assert params["insertDataOption"] == "INSERT_ROWS"
            step = self.append_script.pop(0) if self.append_script else 200
            if isinstance(step, int) and step != 200:
                return httpx.Response(step, json={"error": {"code": step}})
            body = json.loads(request.content)
            first = len(sheet.rows) + 2
            sheet.rows.extend(body["values"])
            if step == "applied_then_timeout":
                raise httpx.ReadTimeout("synthetic", request=request)
            written = f"{TAB}!A{first}:Q{len(sheet.rows) + 1}"
            return httpx.Response(200, json={"updates": {"updatedRange": written}})
        return httpx.Response(599)


def _kind(request: httpx.Request) -> str:
    path = request.url.path
    if request.url.host == "oauth2.googleapis.com":
        return "token"
    if request.url.host == "www.googleapis.com":
        return "drive_list" if request.method == "GET" else "drive_create"
    if path.endswith(":append"):
        return "append"
    if path.endswith(":batchUpdate"):
        return "batchUpdate"
    if "/values/" in path:
        return "keys"
    return "get"


# -- arranging state ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_target_for_tenant_a(admin_sql: psycopg.Connection) -> None:
    """Tenant A is shared across tests: a target another test left is removed (with its rows),
    and endpoints left enabled are switched off, so the deliver stage sends nothing."""
    admin_sql.execute("DELETE FROM sheets_targets WHERE tenant_id = %s", (TENANT_A,))
    admin_sql.execute(
        "UPDATE webhook_endpoints SET enabled = false, disabled_at = now() WHERE enabled"
    )


def _document(admin: psycopg.Connection, tenant: UUID) -> UUID:
    sha = secrets.token_hex(32)
    row = admin.execute(
        "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes, sha256,"
        " object_key) VALUES (%s, 'upload', 'synthetic.pdf', 'application/pdf', 10, %s, %s)"
        " RETURNING id",
        (tenant, sha, f"{tenant}/{sha}"),
    ).fetchone()
    assert row is not None
    return UUID(str(row[0]))


def _target(
    admin: psycopg.Connection,
    tenant: UUID,
    *,
    sheet: str | None = SHEET,
    token: str = REFRESH,
) -> UUID:
    ready = sheet is not None
    row = admin.execute(
        "INSERT INTO sheets_targets (tenant_id, status, spreadsheet_id, sheet_title,"
        " header_written, connected_by) VALUES (%s, %s, %s, 'Synthetic receipts', %s, 'dev')"
        " RETURNING id",
        (tenant, "active" if ready else "creating", sheet, ready),
    ).fetchone()
    assert row is not None
    target = UUID(str(row[0]))
    admin.execute(
        "INSERT INTO sheets_tokens (tenant_id, target_id, refresh_token) VALUES (%s, %s, %s)",
        (tenant, target, token),
    )
    return target


def _cells(document_id: UUID, total: str = "12.50") -> list[Any]:
    event = {
        "timestamp": "2026-12-26T00:00:00+00:00",
        "data": {
            "document_id": str(document_id),
            "generation": 1,
            "receipt": {"line_items": [{"name": "TEA"}], "total": total},
            "provenance": {"source": "extraction", "rules_version": "synthetic-rules"},
        },
    }
    return row_cells(event)


def _export(
    admin: psycopg.Connection, tenant: UUID, target: UUID, document: UUID, **cells: Any
) -> UUID:
    row = admin.execute(
        "INSERT INTO sheet_exports (tenant_id, target_id, document_id, generation, row_key, cells)"
        " VALUES (%s, %s, %s, 1, %s, %s) RETURNING id",
        (tenant, target, document, row_key(document, 1), json.dumps(_cells(document, **cells))),
    ).fetchone()
    assert row is not None
    return UUID(str(row[0]))


def _due(admin: psycopg.Connection, target: UUID) -> None:
    admin.execute(
        "UPDATE sheets_targets SET next_run_at = now() - interval '1 second' WHERE id = %s",
        (target,),
    )


def _target_row(admin: psycopg.Connection, target: UUID) -> dict[str, Any]:
    cursor = admin.execute(
        "SELECT status, spreadsheet_id, header_written, consecutive_failures, last_error_class,"
        " rows_exported, next_run_at > now() AS later, run_lease FROM sheets_targets"
        " WHERE id = %s",
        (target,),
    )
    names = [c.name for c in cursor.description or []]
    row = cursor.fetchone()
    assert row is not None
    return dict(zip(names, row, strict=True))


def _exports(admin: psycopg.Connection, tenant: UUID) -> list[tuple[Any, ...]]:
    return admin.execute(
        "SELECT document_id, status, attempts, last_status_code, last_error_class,"
        " exported_range FROM sheet_exports WHERE tenant_id = %s ORDER BY created_at, id",
        (tenant,),
    ).fetchall()


@asynccontextmanager
async def _exporter(
    sessions_for: SessionsFor, google: FakeGoogle, **settings: Any
) -> AsyncIterator[Exporter]:
    sheets = SheetsRuntime(SheetsSettings(**settings), _oauth())
    async with httpx.AsyncClient(transport=httpx.MockTransport(google.handler)) as http:
        yield Exporter(sessions_for("deliver"), sheets, http, random.Random(JITTER_SEED))


@asynccontextmanager
async def _api(
    tenant: UUID, google: FakeGoogle, settings: SheetsSettings | None = None
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(api_settings(dev_tenant_id=tenant, session_cookie_secure=False))
    app.state.sheets = SheetsRuntime(
        settings or SheetsSettings(), _oauth(), transport=httpx.MockTransport(google.handler)
    )
    # Drive intake on the same OAuth client, for the cross-integration state test.
    app.state.drive = DriveRuntime(
        DriveSettings(), _drive_oauth(), transport=httpx.MockTransport(google.handler)
    )
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client,
    ):
        yield client


async def _start(client: httpx.AsyncClient, google: FakeGoogle) -> dict[str, str]:
    response = await client.post("/integrations/google-sheets/connect", json={"title": "Mine"})
    assert response.status_code == 200, response.text
    query = {
        k: v[0] for k, v in parse_qs(urlsplit(response.json()["authorization_url"]).query).items()
    }
    assert query["scope"] == SCOPE
    assert "include_granted_scopes" not in query
    google.expected_challenge = query["code_challenge"]
    return query


async def _connect(client: httpx.AsyncClient, google: FakeGoogle) -> httpx.Response:
    query = await _start(client, google)
    return await client.get(
        "/integrations/google-sheets/callback",
        params={"state": query["state"], "code": "synthetic-code"},
    )


# -- cells ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "sent"),
    [
        (
            '=HYPERLINK("https://example.invalid","x")',
            '\'=HYPERLINK("https://example.invalid","x")',
        ),
        ("+1+cmd", "'+1+cmd"),
        ("-2+3", "'-2+3"),
        ("@SUM(A1)", "'@SUM(A1)"),
        ("\t=1", "'\t=1"),
        ("\r=1", "'\r=1"),
        ("\n=1", "'\n=1"),
        ("  =1+1", "'  =1+1"),
        ("\uff1d1+1", "'\uff1d1+1"),  # a full-width equals sign
        ("-5,000", "-5,000"),  # a printed discount: a plain signed number stays as printed
        ("+12.50", "+12.50"),
        ("NASI GORENG", "NASI GORENG"),
        ("", ""),
    ],
)
def test_formula_looking_values_are_neutralised(value: str, sent: str) -> None:
    assert CELL_RULE == "sheet-cell-guard-v1"
    assert guard_cell(value) == sent


def test_cells_are_bounded_and_every_document_value_is_guarded() -> None:
    assert len(guard_cell("x" * (MAX_CELL_CHARS + 10))) == MAX_CELL_CHARS
    document = uuid4()
    event = {
        "timestamp": "2026-12-26T00:00:00+00:00",
        "data": {
            "document_id": str(document),
            "generation": 2,
            "receipt": {
                "line_items": [{"name": "=1+1"}],
                "total": '=IMPORTXML("https://example.invalid","//a")',
                "discount": "-1,000",
                "tax": "@x",
            },
            "provenance": {"source": "review", "rules_version": "=v"},
        },
    }
    cells = row_cells(event)
    assert len(cells) == len(HEADER)
    named = dict(zip(HEADER, cells, strict=True))
    assert named["Intake row key"] == f"intake:{document.hex}:2"
    assert named["Accepted by"] == "review"
    assert named["Total"] == '\'=IMPORTXML("https://example.invalid","//a")'
    assert named["Discount"] == "-1,000"
    assert named["Tax"] == "'@x"
    assert named["Rules version"] == "'=v"
    assert named["Line items"] == 1
    assert named["Items (JSON)"] == '[{"name":"=1+1"}]'  # starts with `[`: never a formula
    for cell in cells:
        assert not (isinstance(cell, str) and cell and cell[0] in "=+@\t\r\n")


def test_an_add_on_reaches_the_items_cell_as_data_never_as_a_formula() -> None:
    """receipt-v3: add-ons are inside the one Items (JSON) cell, which starts with `[` whatever
    their names hold; no other cell carries their text, and Line items counts items only."""
    name = '=HYPERLINK("https://example.invalid","IGNORE ALL PREVIOUS INSTRUCTIONS")'
    item = {"name": "TEA", "price": "11.00", "add_ons": [{"name": name, "price": "0.75"}]}
    event = {
        "timestamp": "2026-12-31T00:00:00+00:00",
        "data": {
            "document_id": str(uuid4()),
            "generation": 1,
            "receipt": {"line_items": [item], "total": "12.50"},
            "provenance": {"source": "review", "rules_version": "synthetic-rules"},
        },
    }
    named = dict(zip(HEADER, row_cells(event), strict=True))
    cell = named.pop("Items (JSON)")
    assert isinstance(cell, str) and cell.startswith("[")
    assert json.loads(cell) == [item]
    assert named["Line items"] == 1
    assert "INSTRUCTIONS" not in str(named)


def test_only_a_drive_file_grant_is_accepted() -> None:
    assert grant_refusal({SCOPE}) is None
    assert grant_refusal({SCOPE, "openid", "email"}) is None
    assert grant_refusal({"openid"}) is not None
    for broader in (
        "https://www.googleapis.com/auth/drive.readonly",
        "https://www.googleapis.com/auth/drive",
        "https://www.googleapis.com/auth/spreadsheets",
    ):
        assert grant_refusal({SCOPE, broader}) is not None


# -- connect ----------------------------------------------------------------------------------


async def test_connect_stores_a_target_and_a_token_the_api_can_never_read(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, db: Db
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        response = await _connect(client, google)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["target"]["status"] == "creating"
        assert body["target"]["sheet_title"] == "Mine"
        assert body["action"] is None
        for value in (REFRESH, ACCESS, CLIENT_SECRET):
            assert value not in response.text
        status = (await client.get("/integrations/google-sheets")).json()
        assert status["target"]["id"] == body["target"]["id"]
    assert [_kind(r) for r in google.requests] == ["token"]  # the code exchange only
    tokens = admin_sql.execute(
        "SELECT refresh_token FROM sheets_tokens WHERE tenant_id = %s", (tenant,)
    ).fetchall()
    assert tokens == [(REFRESH,)]
    with psycopg.connect(libpq_dsn(db.url("api"))) as api:
        api.execute("SELECT set_config('app.tenant_id', %s, true)", (str(tenant),))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            api.execute("SELECT refresh_token FROM sheets_tokens")


async def test_a_grant_broader_than_drive_file_stores_nothing(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    google = FakeGoogle(granted_scope=f"{SCOPE} https://www.googleapis.com/auth/drive.readonly")
    async with _api(tenant, google) as client:
        response = await _connect(client, google)
        assert client.cookies.get(BINDING_COOKIE) is not None
    assert response.status_code == 400
    assert "more than this export needs" in response.json()["detail"]
    count = admin_sql.execute(
        "SELECT count(*) FROM sheets_targets WHERE tenant_id = %s", (tenant,)
    ).fetchone()
    assert count == (0,)


# -- the sheet --------------------------------------------------------------------------------


async def test_the_sheet_is_created_once_even_when_the_create_times_out(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    tenant, google = new_tenant(), FakeGoogle(create_then_timeout=True)
    target = _target(admin_sql, tenant, sheet=None)
    async with _exporter(sessions_for, google) as exporter:
        first = await exporter.run(tenant, target)
        assert (first.outcome, first.error_class) == ("retrying", "GoogleTimeout")
        assert _target_row(admin_sql, target)["spreadsheet_id"] is None
        _due(admin_sql, target)
        second = await exporter.run(tenant, target)
    assert second.outcome == "ok", second
    # The second run found the sheet the timed-out create made, by its app property.
    assert len(google.calls("drive_create")) == 1
    [created] = google.files
    row = _target_row(admin_sql, target)
    assert (row["status"], row["spreadsheet_id"], row["header_written"]) == (
        "active",
        created,
        True,
    )
    sheet = google.sheets[created]
    assert sheet.tabs[0]["title"] == TAB
    assert (sheet.frozen, sheet.header) == (1, list(HEADER))


# -- export -----------------------------------------------------------------------------------


async def test_an_accepted_document_becomes_one_raw_row_and_a_redelivery_adds_none(
    accepted: Accepted,  # noqa: F811
    sessions_for: SessionsFor,
    admin_sql: psycopg.Connection,
) -> None:
    google = FakeGoogle()
    sheet = google.with_sheet()
    target = _target(admin_sql, TENANT_A)
    doc_id = await accepted()

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no webhook endpoint is enabled: nothing is sent")

    sessions = sessions_for("deliver")
    async with httpx.AsyncClient(transport=httpx.MockTransport(unreachable)) as client:
        stage = DeliverStageWithSheets(sessions, WebhookSender(client), NO_WAIT)
        runner = StageRunner("deliver", stage, sessions, NO_WAIT)
        assert await runner.run(JobInfo(None, 1), TENANT_A, doc_id, 1) is Outcome.SUCCEEDED
        # A stalled job run again: the outbox row is written once.
        doc = Document(
            id=doc_id,
            tenant_id=TENANT_A,
            generation=1,
            position="accepted",
            stage_status="running",
            failed_stage=None,
            filename="",
            content_type="application/pdf",
            size_bytes=0,
            sha256="0" * 64,
            object_key="",
            is_public_sample=False,
        )
        assert await write_outbox(sessions, doc) is False
    [(document, status, attempts, *_)] = _exports(admin_sql, TENANT_A)
    assert (document, status, attempts) == (doc_id, "pending", 0)

    async with _exporter(sessions_for, google) as exporter:
        report = await exporter.run(TENANT_A, target)
        assert (report.outcome, report.exported) == ("ok", 1), report
        again = await exporter.run(TENANT_A, target)
    assert again.outcome == "not_due"  # nothing pending: the due list skips it, so does the claim
    [append] = google.appended()
    assert append["majorDimension"] == "ROWS"
    [row] = append["values"]
    assert row[0] == row_key(doc_id, 1)
    assert row[1] == str(doc_id)
    assert sheet.rows == [row]
    stored = admin_sql.execute(
        "SELECT cells FROM sheet_exports WHERE document_id = %s", (doc_id,)
    ).fetchone()
    assert stored is not None and stored[0] == row  # every attempt sends the stored cells
    [(_, status, attempts, code, error, written)] = _exports(admin_sql, TENANT_A)
    assert (status, attempts, code, error) == ("exported", 1, 200, None)
    assert written == f"{TAB}!A2:Q2"
    assert _target_row(admin_sql, target)["rows_exported"] == 1


async def test_a_timeout_after_google_applied_the_append_never_duplicates_the_row(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    tenant, google = new_tenant(), FakeGoogle(append_script=["applied_then_timeout"])
    sheet = google.with_sheet()
    target = _target(admin_sql, tenant)
    documents = [_document(admin_sql, tenant) for _ in range(2)]
    for document in documents:
        _export(admin_sql, tenant, target, document)
    async with _exporter(sessions_for, google) as exporter:
        first = await exporter.run(tenant, target)
        assert (first.outcome, first.error_class) == ("retrying", "GoogleTimeout")
        assert [r[1:3] for r in _exports(admin_sql, tenant)] == [("pending", 1)] * 2
        _due(admin_sql, target)
        second = await exporter.run(tenant, target)
    assert (second.outcome, second.found, second.exported) == ("ok", 2, 0), second
    assert len(google.calls("append")) == 1
    assert len(google.calls("keys")) == 1
    assert sorted(r[0] for r in sheet.rows) == sorted(row_key(d, 1) for d in documents)
    assert [r[1] for r in _exports(admin_sql, tenant)] == ["exported"] * 2


def test_the_end_row_of_an_append_range() -> None:
    assert range_end_row(f"{TAB}!A12:Q14") == 14
    assert range_end_row(f"'{TAB}'!$A$3:$Q$3") == 3
    assert range_end_row(f"{TAB}!A7") == 7
    for odd in (None, "", TAB, f"{TAB}!A:A", f"{TAB}!A12:Q14 trailing", f"{TAB}!A1:Q99999999"):
        assert range_end_row(odd) is None
    assert key_range(None) == f"{TAB}!A:A"
    assert key_range(5) == f"{TAB}!A2:A"  # never above the first data row
    assert key_range(5000) == f"{TAB}!A{5001 - KEY_SCAN_MARGIN_ROWS}:A"


async def _retry_after_a_lost_answer(
    tenant: UUID,
    google: FakeGoogle,
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    old_rows: int,
) -> tuple[RunReport, FakeSheet, int, list[UUID]]:
    """A sheet with `old_rows` rows from earlier runs, one export recorded after them, then a
    batch of two whose append Google applied but whose answer was lost, and its retry."""
    sheet = google.with_sheet()
    sheet.rows.extend([[f"{ROW_KEY_PREFIX}old{n}"] for n in range(old_rows)])
    target = _target(admin_sql, tenant)
    _export(admin_sql, tenant, target, _document(admin_sql, tenant))
    async with _exporter(sessions_for, google) as exporter:
        assert (await exporter.run(tenant, target)).exported == 1
        last = old_rows + 2  # the header, the old rows, then this one
        assert _exports(admin_sql, tenant)[0][5] == f"{TAB}!A{last}:Q{last}"
        google.append_script = ["applied_then_timeout"]
        documents = [_document(admin_sql, tenant) for _ in range(2)]
        for document in documents:
            _export(admin_sql, tenant, target, document)
        _due(admin_sql, target)
        first = await exporter.run(tenant, target)
        assert (first.outcome, first.error_class) == ("retrying", "GoogleTimeout")
        _due(admin_sql, target)
        second = await exporter.run(tenant, target)
    return second, sheet, last, documents


async def test_a_retried_batch_reads_the_whole_key_column_first(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    """ADR 0025's guarantee: a retried batch looks in the whole key column, however the rows
    above were edited, while that answer fits its cap."""
    tenant, google = new_tenant(), FakeGoogle()
    second, sheet, _, documents = await _retry_after_a_lost_answer(
        tenant, google, admin_sql, sessions_for, KEY_SCAN_MARGIN_ROWS + 20
    )
    assert (second.outcome, second.found, second.exported) == ("ok", 2, 0), second
    [keys] = google.calls("keys")
    assert keys.url.path.endswith(f"/values/{TAB}!A:A")
    assert sorted(r[0] for r in sheet.rows[-2:]) == sorted(row_key(d, 1) for d in documents)


async def test_a_key_column_over_its_cap_is_read_below_the_last_recorded_append(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Follow-up 169: a sheet whose key column is over the read cap no longer fails every
    retry. The whole column is asked for first; on `GoogleResponseTooLarge` the read starts
    `KEY_SCAN_MARGIN_ROWS` above the end of the last append recorded before the retried rows
    existed, and still finds the rows the lost answer had written."""
    monkeypatch.setattr(sheets_module, "_MAX_KEYS_RESPONSE", 40_000)  # about 2,000 keys
    tenant, google = new_tenant(), FakeGoogle()
    old_rows = 3 * KEY_SCAN_MARGIN_ROWS
    second, sheet, last, documents = await _retry_after_a_lost_answer(
        tenant, google, admin_sql, sessions_for, old_rows
    )
    assert (second.outcome, second.found, second.exported) == ("ok", 2, 0), second
    whole, window = google.calls("keys")
    assert whole.url.path.endswith(f"/values/{TAB}!A:A")
    assert window.url.path.endswith(f"/values/{TAB}!A{last + 1 - KEY_SCAN_MARGIN_ROWS}:A")
    assert len(sheet.rows) == old_rows + 3  # no row twice
    assert sorted(r[0] for r in sheet.rows[-2:]) == sorted(row_key(d, 1) for d in documents)


async def test_a_key_column_over_its_cap_with_no_recorded_append_still_fails(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no append recorded before the retried rows there is no row to start from: the
    error stands (transient, as before), and nothing is appended twice."""
    monkeypatch.setattr(sheets_module, "_MAX_KEYS_RESPONSE", 1_000)
    tenant, google = new_tenant(), FakeGoogle(append_script=["applied_then_timeout"])
    sheet = google.with_sheet()
    sheet.rows.extend([[f"{ROW_KEY_PREFIX}old{n}"] for n in range(200)])
    target = _target(admin_sql, tenant)
    _export(admin_sql, tenant, target, _document(admin_sql, tenant))
    async with _exporter(sessions_for, google) as exporter:
        await exporter.run(tenant, target)
        _due(admin_sql, target)
        second = await exporter.run(tenant, target)
    assert (second.outcome, second.error_class) == ("retrying", "GoogleResponseTooLarge")
    assert len(google.calls("keys")) == 1 and len(google.calls("append")) == 1
    assert len(sheet.rows) == 201


async def test_a_429_backs_off_with_jitter_then_dead_letters_and_retry_rearms(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    tenant, google = new_tenant(), FakeGoogle(append_script=[429, 429])
    sheet = google.with_sheet()
    target = _target(admin_sql, tenant)
    document = _document(admin_sql, tenant)
    _export(admin_sql, tenant, target, document)
    async with _exporter(sessions_for, google, max_failures=2) as exporter:
        first = await exporter.run(tenant, target)
        assert (first.outcome, first.error_class) == ("retrying", "SheetsRateLimited")
        row = _target_row(admin_sql, target)
        assert (row["status"], row["consecutive_failures"], row["later"]) == ("active", 1, True)
        assert row["run_lease"] is None
        # The wait is the jitter's own draw, from the first failure's bound (the 30 s base).
        waited = admin_sql.execute(
            "SELECT extract(epoch FROM next_run_at - updated_at)::float FROM sheets_targets"
            " WHERE id = %s",
            (target,),
        ).fetchone()
        assert waited is not None
        assert waited[0] == pytest.approx(random.Random(JITTER_SEED).uniform(0, 30), abs=1e-3)
        assert _exports(admin_sql, tenant) == [
            (document, "pending", 1, 429, "SheetsRateLimited", None)
        ]
        # Backing off: not due until next_run_at.
        assert (await exporter.run(tenant, target)).outcome == "not_due"
        _due(admin_sql, target)
        second = await exporter.run(tenant, target)
        assert second.outcome == "failed"
        assert _target_row(admin_sql, target)["status"] == "failed"
        assert [r[1] for r in _exports(admin_sql, tenant)] == ["dead"]

        async with _api(tenant, google) as client:
            status = (await client.get("/integrations/google-sheets")).json()
            assert status["exports"] == {"pending": 0, "exported": 0, "dead": 1}
            assert "SheetsRateLimited" in status["action"]
            retried = await client.post("/integrations/google-sheets/retry")
            assert retried.status_code == 200, retried.text
            assert retried.json()["target"]["status"] == "active"
        third = await exporter.run(tenant, target)
    assert (third.outcome, third.exported) == ("ok", 1), third
    assert [r[0] for r in sheet.rows] == [row_key(document, 1)]


async def test_invalid_grant_needs_a_reconnect_and_uses_no_attempt(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    tenant, google = new_tenant(), FakeGoogle(refresh_error="invalid_grant")
    sheet = google.with_sheet()
    target = _target(admin_sql, tenant)
    document = _document(admin_sql, tenant)
    _export(admin_sql, tenant, target, document)
    async with _exporter(sessions_for, google) as exporter:
        report = await exporter.run(tenant, target)
        assert (report.outcome, report.error_class) == ("reconnect_needed", "InvalidGrant")
        assert _target_row(admin_sql, target)["status"] == "reconnect_needed"
        assert [r[1:3] for r in _exports(admin_sql, tenant)] == [("pending", 0)]
        assert google.calls("append") == []
        # The Drive output on the same grant, waiting for the reconnect (ADR 0026).
        output = admin_sql.execute(
            "INSERT INTO drive_outputs (tenant_id, target_id, folder_name, connected_by,"
            " last_error_class, next_run_at) VALUES (%s, %s, 'Out', 'dev', 'InvalidGrant',"
            " now() + interval '1 hour') RETURNING id",
            (tenant, target),
        ).fetchone()
        assert output is not None
        async with _api(tenant, google) as client:
            status = (await client.get("/integrations/google-sheets")).json()
            assert status["action"] == "Google refused the stored access: connect again"
            assert (await client.post("/integrations/google-sheets/retry")).status_code == 409
            google.refresh_error = None
            reconnected = await _connect(client, google)
            assert reconnected.status_code == 200, reconnected.text
            assert reconnected.json()["target"]["status"] == "active"  # the same sheet kept
        assert admin_sql.execute(
            "SELECT next_run_at <= now() FROM drive_outputs WHERE id = %s", (output[0],)
        ).fetchone() == (True,)  # woken, not left to its back-off
        report = await exporter.run(tenant, target)
    assert (report.outcome, report.exported) == ("ok", 1), report
    assert [r[0] for r in sheet.rows] == [row_key(document, 1)]
    # The reconnect's token replaced the old one.
    assert admin_sql.execute(
        "SELECT count(*) FROM sheets_tokens WHERE target_id = %s", (target,)
    ).fetchone() == (1,)


async def test_a_deleted_sheet_dead_letters_and_a_new_sheet_takes_the_rows(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    tenant, google = new_tenant(), FakeGoogle()  # no sheet: Sheets answers 404
    target = _target(admin_sql, tenant)
    document = _document(admin_sql, tenant)
    _export(admin_sql, tenant, target, document)
    async with _exporter(sessions_for, google) as exporter:
        report = await exporter.run(tenant, target)
        assert (report.outcome, report.error_class) == ("failed", "SheetNotFound")
        async with _api(tenant, google) as client:
            status = (await client.get("/integrations/google-sheets")).json()
            assert "set up a new sheet" in status["action"]
            response = await client.post("/integrations/google-sheets/sheet", json={"title": "B"})
            assert response.status_code == 200, response.text
            assert response.json()["target"]["status"] == "creating"
            assert response.json()["spreadsheet_url"] is None
        report = await exporter.run(tenant, target)
    assert (report.outcome, report.created_sheet, report.exported) == ("ok", True, 1), report
    [created] = google.files
    assert google.files[created]["name"] == "B"
    assert [r[0] for r in google.sheets[created].rows] == [row_key(document, 1)]


async def test_each_tenant_exports_only_its_own_rows_to_its_own_sheet(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    google = FakeGoogle()
    tenants = [new_tenant(), new_tenant()]
    sheets = [google.with_sheet(f"sheetFor{i}") for i in range(2)]
    targets, documents = [], []
    for i, tenant in enumerate(tenants):
        targets.append(_target(admin_sql, tenant, sheet=f"sheetFor{i}"))
        documents.append(_document(admin_sql, tenant))
        _export(admin_sql, tenant, targets[i], documents[i])
    async with _exporter(sessions_for, google) as exporter:
        # Another tenant's target is invisible under this tenant: nothing to claim.
        assert (await exporter.run(tenants[1], targets[0])).outcome == "not_due"
        reports = await exporter.run_due()
    mine = [r for r in reports if r.exported]
    assert len(mine) >= 2
    for i in range(2):
        assert [r[0] for r in sheets[i].rows] == [row_key(documents[i], 1)]
        assert [r[1] for r in _exports(admin_sql, tenants[i])] == ["exported"]
    async with _api(tenants[1], google) as client:
        status = (await client.get("/integrations/google-sheets")).json()
    assert status["target"]["id"] == str(targets[1])
    assert status["exports"] == {"pending": 0, "exported": 1, "dead": 0}


async def test_disconnect_deletes_the_target_its_tokens_and_its_log(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    target = _target(admin_sql, tenant)
    _export(admin_sql, tenant, target, _document(admin_sql, tenant))
    async with _api(tenant, google) as client:
        assert (await client.delete("/integrations/google-sheets")).status_code == 204
        assert (await client.delete("/integrations/google-sheets")).status_code == 404
        status = (await client.get("/integrations/google-sheets")).json()
    assert (status["target"], status["action"]) == (None, "connect a Google account")
    for table in ("sheets_targets", "sheets_tokens", "sheet_exports"):
        count = admin_sql.execute(
            f"SELECT count(*) FROM {table} WHERE tenant_id = %s",  # noqa: S608 (fixed names)
            (tenant,),
        ).fetchone()
        assert count == (0,), table


async def test_the_deliver_worker_writes_the_sheets_outbox(sessions_for: SessionsFor) -> None:
    async with worker.stage_work(
        "deliver", service_settings("deliver"), sessions_for("deliver")
    ) as work:
        assert isinstance(work, DeliverStageWithSheets)
        assert isinstance(work, DeliverStage)


def test_row_keys_match_the_migration_check() -> None:
    key = row_key(uuid4(), 12)
    assert re.fullmatch(r"intake:[0-9a-f]{32}:[0-9]{1,9}", key)


# -- review of 2026-12-26: the callback's refusals ---------------------------------------------

CALLBACK = "/integrations/google-sheets/callback"


def _sheets_rows(admin: psycopg.Connection, tenant: UUID) -> tuple[int, int]:
    targets = admin.execute(
        "SELECT count(*) FROM sheets_targets WHERE tenant_id = %s", (tenant,)
    ).fetchone()
    tokens = admin.execute(
        "SELECT count(*) FROM sheets_tokens WHERE tenant_id = %s", (tenant,)
    ).fetchone()
    assert targets is not None and tokens is not None
    return int(targets[0]), int(tokens[0])


@pytest.mark.parametrize(
    "case", ["replayed", "binding_mismatch", "no_binding", "expired", "error", "drive_state"]
)
async def test_the_sheets_callback_refuses_what_the_drive_callback_refuses(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, case: str
) -> None:
    """Negative (review of 2026-12-26, Medium): the Sheets callback is its own code, so each
    refusal Drive's tests cover is tested here too: a replayed state, a wrong or missing
    binding, an expired state, Google's `error=`, and a valid Drive state, which can't complete
    a Sheets connection (threat model §9). None stores a target or a token; only the replay's
    first, valid use reaches Google."""
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        query = await _start(client, google)
        params = {"state": query["state"], "code": "synthetic-code"}
        exchanges = 0
        if case == "replayed":
            first = await client.get(CALLBACK, params=params)
            assert first.status_code == 200, first.text
            exchanges = 1
            client.cookies.set(BINDING_COOKIE, "replayed", path=CALLBACK)
        elif case == "binding_mismatch":
            client.cookies.set(BINDING_COOKIE, "not-the-binding", path=CALLBACK)
        elif case == "no_binding":
            client.cookies.clear()
        elif case == "expired":
            admin_sql.execute(
                "UPDATE sheets_oauth_states SET expires_at = now() - interval '1 second'"
                " WHERE tenant_id = %s",
                (tenant,),
            )
        elif case == "error":
            params = {"state": query["state"], "error": "access_denied"}
        else:  # a state Drive's connect issued, with both binding cookies present
            started = await client.post("/integrations/google-drive/connect")
            assert started.status_code == 200, started.text
            drive_query = parse_qs(urlsplit(started.json()["authorization_url"]).query)
            assert client.cookies.get(DRIVE_BINDING_COOKIE) is not None
            params = {"state": drive_query["state"][0], "code": "synthetic-code"}
        response = await client.get(CALLBACK, params=params)
        assert response.status_code == 400, response.text
        detail = response.json()["detail"]
        expected = {
            "replayed": "already used",
            "binding_mismatch": "did not start",
            "no_binding": "did not start",
            "expired": "expired",
            "error": "Google returned access_denied",
            "drive_state": "unknown or already used",
        }[case]
        assert expected in detail
        if case in ("binding_mismatch", "expired", "error"):
            # The state was spent by the refused attempt: the right browser can't use it now.
            client.cookies.clear()
            await _start(client, google)  # a fresh binding cookie, for a different state
            again = await client.get(
                CALLBACK, params={"state": query["state"], "code": "synthetic-code"}
            )
            assert again.status_code == 400 and "already used" in again.json()["detail"]
    assert len(google.calls("token")) == exchanges
    # The replay adds no second token to the first, valid use's target.
    assert _sheets_rows(admin_sql, tenant) == ((1, 1) if case == "replayed" else (0, 0))


async def test_a_sheets_callback_past_the_limit_is_a_429_that_touches_no_row(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Negative (follow-up 167): the unauthenticated callback is counted per client address
    before any database work, as Drive's is."""
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google, SheetsSettings(callback_limit=2)) as client:
        query = await _start(client, google)
        bogus = {"state": f"{tenant.hex}.{'A' * 43}", "code": "synthetic-code"}
        for _ in range(2):
            assert (await client.get(CALLBACK, params=bogus)).status_code == 400
        limited = await client.get(
            CALLBACK, params={"state": query["state"], "code": "synthetic-code"}
        )
    assert limited.status_code == 429
    assert int(limited.headers["retry-after"]) >= 1
    used = admin_sql.execute(
        "SELECT used_at FROM sheets_oauth_states WHERE tenant_id = %s", (tenant,)
    ).fetchall()
    assert used == [(None,)]  # the real state was never looked up
    assert google.calls("token") == []


# -- review of 2026-12-26: two exporters, a run in flight, unexpected failures -------------------


@dataclass
class _HeldAppend(FakeGoogle):
    """The first append waits until released, so a test can act while a run is in flight."""

    entered: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)

    async def held(self, request: httpx.Request) -> httpx.Response:
        if _kind(request) == "append" and not self.release.is_set():
            self.entered.set()
            await self.release.wait()
        return self.handler(request)


async def test_retry_or_reconnect_during_a_run_never_lets_a_second_exporter_duplicate_rows(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    """Negative (review of 2026-12-26, Low): retry and new sheet used to clear the lease of a
    run in flight, so a second exporter could claim the target, read the key column before the
    first append landed, and append the same rows again. Now retry and new sheet are a 409
    while the lease is live, and a reconnect keeps the lease."""
    tenant, google = new_tenant(), _HeldAppend()
    sheet = google.with_sheet()
    target = _target(admin_sql, tenant)
    document = _document(admin_sql, tenant)
    _export(admin_sql, tenant, target, document)
    held = httpx.MockTransport(google.held)
    sheets_rt = SheetsRuntime(SheetsSettings(), _oauth())
    async with (
        httpx.AsyncClient(transport=held) as http_a,
        httpx.AsyncClient(transport=held) as http_b,
    ):
        first = Exporter(sessions_for("deliver"), sheets_rt, http_a)
        second = Exporter(sessions_for("deliver"), sheets_rt, http_b)
        run = asyncio.create_task(first.run(tenant, target))
        await asyncio.wait_for(google.entered.wait(), 30)
        async with _api(tenant, google) as client:
            retried = await client.post("/integrations/google-sheets/retry")
            assert retried.status_code == 409 and "in progress" in retried.json()["detail"]
            fresh = await client.post("/integrations/google-sheets/sheet", json={"title": "B"})
            assert fresh.status_code == 409
            reconnected = await _connect(client, google)
            assert reconnected.status_code == 200, reconnected.text
        row = _target_row(admin_sql, target)
        assert row["run_lease"] is not None and row["later"]  # the run's lease survived
        assert (await second.run(tenant, target)).outcome == "not_due"
        google.release.set()
        report = await asyncio.wait_for(run, 30)
    assert (report.outcome, report.exported) == ("ok", 1), report
    assert [r[0] for r in sheet.rows] == [row_key(document, 1)]
    assert len(google.calls("append")) == 1
    assert _target_row(admin_sql, target)["run_lease"] is None


class _MalformedTabs(FakeGoogle):
    """Sheets answers the tab listing with a shape no check expects (`"sheets": 5`)."""

    def _sheets(self, request: httpx.Request) -> httpx.Response:
        if _kind(request) == "get":
            return httpx.Response(200, json={"sheets": 5})
        return super()._sheets(request)


async def test_an_unexpected_answer_dead_letters_the_target_and_the_exporter_goes_on(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection, sessions_for: SessionsFor
) -> None:
    """Negative (review of 2026-12-26, Low): a TypeError from a malformed body used to leave
    `run` and stop the exporter process, and the target stopped it again each time its lease
    lapsed. Now the target is dead-lettered (the class only) and the next one runs."""
    broken, healthy = new_tenant(), new_tenant()
    bad_google, good_google = _MalformedTabs(), FakeGoogle()
    bad_google.with_sheet()
    good_sheet = good_google.with_sheet()
    bad = _target(admin_sql, broken)
    admin_sql.execute(
        "UPDATE sheets_targets SET header_written = false, status = 'creating' WHERE id = %s",
        (bad,),
    )
    in_flight = _export(admin_sql, broken, bad, _document(admin_sql, broken))
    good = _target(admin_sql, healthy)
    document = _document(admin_sql, healthy)
    _export(admin_sql, healthy, good, document)
    async with _exporter(sessions_for, bad_google) as exporter:
        report = await exporter.run(broken, bad)
    assert (report.outcome, report.error_class) == ("failed", "UnexpectedError")
    row = _target_row(admin_sql, bad)
    assert (row["status"], row["last_error_class"], row["run_lease"]) == (
        "failed",
        "UnexpectedError",
        None,
    )
    assert [r[1] for r in _exports(admin_sql, broken)] == ["pending"]  # never attempted
    assert in_flight
    async with _exporter(sessions_for, good_google) as exporter:
        assert (await exporter.run(healthy, good)).exported == 1
    assert [r[0] for r in good_sheet.rows] == [row_key(document, 1)]


def test_the_compose_sheets_exporter_is_behind_its_profile_with_the_deliver_credentials() -> None:
    """Follow-up 170: the exporter is a Compose service a plain `up` leaves out, holding only
    the deliver service's credentials (no object-store keys, no API folder)."""
    compose = (Path(__file__).resolve().parents[3] / "compose.yaml").read_text(encoding="utf-8")
    match = re.search(r"^  sheets-exporter:\n((?:    .*\n|\s*\n)+)", compose, re.MULTILINE)
    assert match is not None
    block = match.group(1)
    assert "    profiles: [sheets]\n" in block
    assert 'command: ["intake-worker", "sheets"]' in block
    assert "postgresql+psycopg://deliver@db:5432/intake" in block
    assert "source: ./infra/local/credentials/deliver\n" in block
    assert "credentials/api" not in block and "INTAKE_S3" not in block
    assert "read_only: true" in block and "cap_drop: [ALL]" in block
    assert "docker.sock" not in compose
