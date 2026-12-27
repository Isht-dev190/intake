"""Picking the watched Drive folder by name (decision A3 of 2026-12-27; ADR 0024 amendment):
`GET /integrations/google-drive/folders` lists the account's top-level folders, `PUT .../folder`
takes the picked one with its name, and a browser's callback goes back to the web screen.
Google is the scripted transport of `test_drive`; every name, ID and token is synthetic."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx
import psycopg
import pytest
from pydantic import ValidationError

import intake_api.drive as drive_module
from intake_api.drive import (
    BINDING_COOKIE,
    FOLDER_NAME_MAX,
    FOLDER_PAGES,
    DriveSettings,
    folder_display_name,
)
from tests.test_drive import ACCESS, REFRESH, FakeGoogle, _api, _connect, _start

pytestmark = pytest.mark.anyio

FOLDERS_URL = "/integrations/google-drive/folders"
FOLDER_QUERY = (
    "'root' in parents and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
)
ROTATED = "1//synthetic-rotated-refresh-token"


@dataclass
class FolderGoogle(FakeGoogle):
    """FakeGoogle that also answers the folder picker's listing (and may rotate the token)."""

    folders: list[dict[str, Any]] = field(default_factory=list)
    folder_status: int = 200
    rotate: bool = False

    def folder_lists(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.params.get("q") == FOLDER_QUERY]

    def _list(self, request: httpx.Request) -> httpx.Response:
        if request.url.params.get("q") != FOLDER_QUERY:
            return super()._list(request)
        if self.folder_status != 200:
            return httpx.Response(self.folder_status, json={"error": {"code": self.folder_status}})
        assert request.url.params["fields"] == "nextPageToken,files(id,name)"
        assert request.url.params["orderBy"] == "name"
        start = int(request.url.params.get("pageToken", "0"))
        size = self.page_size or len(self.folders) or 1
        body: dict[str, Any] = {"files": self.folders[start : start + size]}
        if start + size < len(self.folders):
            body["nextPageToken"] = str(start + size)
        return httpx.Response(200, json=body)

    def _token(self, form: dict[str, str]) -> httpx.Response:
        if form.get("grant_type") == "refresh_token" and self.rotate:
            if form.get("refresh_token") != REFRESH:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": ACCESS, "refresh_token": ROTATED})
        return super()._token(form)


async def test_the_folders_are_listed_by_name_cleaned_and_without_bad_ids(
    new_tenant: Callable[[], UUID],
) -> None:
    google = FolderGoogle(
        folders=[
            {"id": "folderB_2", "name": "receipts 2026"},
            {"id": "folderA_1", "name": "Archive"},
            # Untrusted names: a bidi override and a newline are dropped, not shown.
            {"id": "folderC_3", "name": "\u202eevil\nname"},
            {"id": "bad id'", "name": "would alter a query"},  # not a Drive ID: left out
            {"id": "folderD_4", "name": "\u200b"},  # nothing left to show: left out
        ]
    )
    async with _api(new_tenant(), google) as client:
        await _connect(client, google)
        response = await client.get(FOLDERS_URL)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "folders": [
            {"id": "folderA_1", "name": "Archive"},
            {"id": "folderC_3", "name": "evilname"},
            {"id": "folderB_2", "name": "receipts 2026"},
        ],
        "truncated": False,
        "can_create_folder": False,  # drive.readonly can't create one
    }
    for secret in (REFRESH, ACCESS):
        assert secret not in response.text
    assert len(google.folder_lists()) == 1


async def test_a_long_folder_list_is_cut_after_its_pages_and_says_so(
    new_tenant: Callable[[], UUID],
) -> None:
    google = FolderGoogle(
        folders=[{"id": f"folder_{n}", "name": f"folder {n}"} for n in range(5)], page_size=2
    )
    async with _api(new_tenant(), google, settings=DriveSettings(page_size=2)) as client:
        await _connect(client, google)
        body = (await client.get(FOLDERS_URL)).json()
    assert len(body["folders"]) == 2 * FOLDER_PAGES
    assert body["truncated"] is True
    assert len(google.folder_lists()) == FOLDER_PAGES


async def test_the_picked_folder_keeps_its_cleaned_name_for_the_status(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    google = FolderGoogle()
    async with _api(new_tenant(), google) as client:
        connection_id = await _connect(client, google)
        picked = await client.put(
            "/integrations/google-drive/folder",
            json={"folder_id": "folderA_1", "folder_name": " Receipts\u202e " + "x" * 300},
        )
        assert picked.status_code == 200, picked.text
        status = (await client.get("/integrations/google-drive")).json()
        # By ID only, as before: the name is cleared, never kept from another folder.
        by_id = await client.put(
            "/integrations/google-drive/folder", json={"folder_id": "folderB_2"}
        )
    name = status["connection"]["folder_name"]
    assert name.startswith("Receipts") and "\u202e" not in name
    assert len(name) == FOLDER_NAME_MAX
    assert status["connection"]["folder_id"] == "folderA_1"
    assert by_id.json()["connection"]["folder_name"] is None
    stored = admin_sql.execute(
        "SELECT folder_id, folder_name FROM drive_connections WHERE id = %s", (connection_id,)
    ).fetchone()
    assert stored == ("folderB_2", None)


async def test_a_token_google_rotates_while_listing_is_kept(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    google = FolderGoogle(folders=[{"id": "folderA_1", "name": "A"}], rotate=True)
    async with _api(new_tenant(), google) as client:
        connection_id = await _connect(client, google)
        assert (await client.get(FOLDERS_URL)).status_code == 200
    stored = admin_sql.execute(
        "SELECT refresh_token FROM drive_tokens WHERE connection_id = %s", (connection_id,)
    ).fetchone()
    assert stored == (ROTATED,)


async def test_without_a_connection_or_a_client_file_nothing_is_asked_of_google(
    new_tenant: Callable[[], UUID],
) -> None:
    """Negative: no connection is a 404, no client file a 503, and tenant B's request never
    lists tenant A's account."""
    tenant_a, tenant_b = new_tenant(), new_tenant()
    google = FolderGoogle(folders=[{"id": "folderA_1", "name": "A's folder"}])
    async with _api(tenant_a, google) as client:
        await _connect(client, google)
    async with _api(tenant_b, google) as client:
        response = await client.get(FOLDERS_URL)
    assert response.status_code == 404
    assert "A's folder" not in response.text
    async with _api(tenant_b, google, configured=False) as client:
        assert (await client.get(FOLDERS_URL)).status_code == 503
    assert google.folder_lists() == []


async def test_a_refused_grant_is_a_409_and_a_drive_failure_is_a_5xx(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    google = FolderGoogle()
    async with _api(new_tenant(), google) as client:
        connection_id = await _connect(client, google)
        google.folder_status = 500
        unavailable = await client.get(FOLDERS_URL)
        google.folder_status = 400
        refused = await client.get(FOLDERS_URL)
        google.refresh_error = "invalid_grant"
        revoked = await client.get(FOLDERS_URL)
        lists = len(google.folder_lists())
        admin_sql.execute(
            "UPDATE drive_connections SET status = 'reconnect_needed' WHERE id = %s",
            (connection_id,),
        )
        reconnect = await client.get(FOLDERS_URL)
    assert unavailable.status_code == 503
    assert refused.status_code == 502
    assert revoked.status_code == 409
    assert reconnect.status_code == 409
    assert len(google.folder_lists()) == lists  # no call once a reconnect is needed
    for response in (unavailable, refused, revoked, reconnect):
        assert REFRESH not in response.text and ACCESS not in response.text


async def test_a_browser_returns_to_the_web_screen_after_connecting(
    new_tenant: Callable[[], UUID],
) -> None:
    google = FolderGoogle()
    async with _api(new_tenant(), google) as client:
        query = await _start(client, google)
        response = await client.get(
            "/integrations/google-drive/callback",
            params={"state": query["state"], "code": "synthetic-code"},
            headers={"accept": "text/html,application/xhtml+xml"},
        )
    assert response.status_code == 303
    assert response.headers["location"] == (
        "http://127.0.0.1:3000/integrations/drive?drive=connected"
    )
    assert f'{BINDING_COOKIE}=""; ' in response.headers.get("set-cookie", "")  # deleted
    assert query["state"] not in response.headers["location"]


@pytest.mark.parametrize(
    ("params", "outcome"),
    [
        ({"error": "access_denied"}, "denied"),
        ({"code": "wrong-code"}, "refused"),
        ({}, "refused"),
    ],
)
async def test_a_failed_callback_sends_a_browser_back_with_a_code_only(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    params: dict[str, str],
    outcome: str,
) -> None:
    """Negative (follow-up 162): a refusal goes back to the screen with a fixed word, never the
    state, the code or Google's text, and nothing is connected; an API client still gets the
    error itself."""
    tenant, google = new_tenant(), FolderGoogle()
    async with _api(tenant, google) as client:
        query = await _start(client, google)
        sent = {"state": query["state"], **params}
        response = await client.get(
            "/integrations/google-drive/callback", params=sent, headers={"accept": "text/html"}
        )
        query = await _start(client, google)
        as_api = await client.get(
            "/integrations/google-drive/callback", params={"state": query["state"], **params}
        )
    assert response.status_code == 303
    assert response.headers["location"] == (
        f"http://127.0.0.1:3000/integrations/drive?drive={outcome}"
    )
    assert as_api.status_code == 400
    connections = admin_sql.execute(
        "SELECT count(*) FROM drive_connections WHERE tenant_id = %s", (tenant,)
    ).fetchone()
    assert connections == (0,)


async def test_a_return_url_off_the_allowed_origins_is_not_followed(
    new_tenant: Callable[[], UUID],
) -> None:
    google = FolderGoogle()
    elsewhere = DriveSettings(return_url="https://elsewhere.example/integrations/drive")
    async with _api(new_tenant(), google, settings=elsewhere) as client:
        query = await _start(client, google)
        response = await client.get(
            "/integrations/google-drive/callback",
            params={"state": query["state"], "code": "synthetic-code"},
            headers={"accept": "text/html"},
        )
    assert response.status_code == 200
    assert response.json()["connection"]["status"] == "active"


async def test_without_a_return_url_a_browser_gets_the_json_status(
    new_tenant: Callable[[], UUID],
) -> None:
    google = FolderGoogle()
    async with _api(new_tenant(), google, settings=DriveSettings(return_url="")) as client:
        query = await _start(client, google)
        response = await client.get(
            "/integrations/google-drive/callback",
            params={"state": query["state"], "code": "synthetic-code"},
            headers={"accept": "text/html"},
        )
    assert response.status_code == 200
    assert response.json()["connection"]["status"] == "active"


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "/integrations/drive",
        "https://user:pass@web.example/integrations/drive",
        "https://web.example/integrations/drive?next=https://elsewhere.example",
        "https://web.example/integrations/drive#x",
    ],
)
def test_the_return_url_is_an_absolute_http_url_without_extras(url: str) -> None:
    with pytest.raises(ValidationError):
        DriveSettings(return_url=url)


def test_a_folder_name_is_a_plain_bounded_display_string() -> None:
    assert folder_display_name("  Re\u0301ceipts\r\n ") == "Réceipts"  # NFC, no controls
    assert folder_display_name("\u202a\u202c\t") is None
    assert folder_display_name("x" * 500) == "x" * FOLDER_NAME_MAX


@dataclass
class RacingGoogle(FolderGoogle):
    """Rotates the token, and while doing so the poller (here: the admin connection) stores the
    token its own concurrent refresh got."""

    on_refresh: Callable[[], None] | None = None

    def _token(self, form: dict[str, str]) -> httpx.Response:
        if form.get("grant_type") == "refresh_token" and self.on_refresh is not None:
            self.on_refresh()
        return super()._token(form)


async def test_a_token_stored_by_a_concurrent_refresh_is_not_overwritten(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Review of wave 11, negative: the poller stored its rotated token while the folder list
    was refreshing with the old one; the list's own rotated token is not written over it."""
    google = RacingGoogle(folders=[{"id": "folderA_1", "name": "A"}], rotate=True)
    async with _api(new_tenant(), google) as client:
        connection_id = await _connect(client, google)

        def poller_stores() -> None:
            admin_sql.execute(
                "UPDATE drive_tokens SET refresh_token = %s WHERE connection_id = %s",
                ("1//synthetic-poller-token", connection_id),
            )

        google.on_refresh = poller_stores
        assert (await client.get(FOLDERS_URL)).status_code == 200
    stored = admin_sql.execute(
        "SELECT refresh_token FROM drive_tokens WHERE connection_id = %s", (connection_id,)
    ).fetchone()
    assert stored == ("1//synthetic-poller-token",)


@dataclass
class SlowGoogle(FolderGoogle):
    """Answers the folder list only after `delay_s`."""

    delay_s: float = 0.0

    async def handler(self, request: httpx.Request) -> httpx.Response:  # type: ignore[override]
        if request.url.params.get("q") == FOLDER_QUERY:
            await asyncio.sleep(self.delay_s)
        return super().handler(request)


async def test_the_folder_list_has_one_deadline_below_the_web_apps_wait(
    new_tenant: Callable[[], UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of wave 11: the Google calls of one list share one deadline (each call's own
    timeout applies per call), so the API answers 503 before the web app gives up."""
    assert drive_module.FOLDER_LIST_DEADLINE_S < 30  # drive-api.ts LIST_TIMEOUT_MS
    monkeypatch.setattr(drive_module, "FOLDER_LIST_DEADLINE_S", 0.2)
    google = SlowGoogle(folders=[{"id": "folderA_1", "name": "A"}], delay_s=5)
    async with _api(new_tenant(), google) as client:
        await _connect(client, google)
        started = asyncio.get_running_loop().time()
        response = await client.get(FOLDERS_URL)
        elapsed = asyncio.get_running_loop().time() - started
    assert response.status_code == 503
    assert "in time" in response.json()["detail"]
    assert elapsed < 2


async def test_tenant_b_cannot_rename_or_pick_tenant_a_folders(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Review of wave 11, negative: PUT .../folder acts on the caller's connection only.
    Tenant B with no connection gets a 404; with its own, it changes its own row only."""
    tenant_a, tenant_b = new_tenant(), new_tenant()
    google = FolderGoogle()
    async with _api(tenant_a, google) as client:
        a_connection = await _connect(client, google)
        picked = await client.put(
            "/integrations/google-drive/folder",
            json={"folder_id": "folderA_1", "folder_name": "A's receipts"},
        )
        assert picked.status_code == 200, picked.text
    async with _api(tenant_b, google) as client:
        none = await client.put(
            "/integrations/google-drive/folder",
            json={"folder_id": "folderB_2", "folder_name": "B's receipts"},
        )
        assert none.status_code == 404
        b_connection = await _connect(client, google)
        own = await client.put(
            "/integrations/google-drive/folder",
            json={"folder_id": "folderB_2", "folder_name": "B's receipts"},
        )
        assert own.status_code == 200, own.text
        assert "A's receipts" not in own.text
    rows = dict(
        admin_sql.execute(
            "SELECT id, folder_name FROM drive_connections WHERE id IN (%s, %s)",
            (a_connection, b_connection),
        ).fetchall()
    )
    assert rows == {a_connection: "A's receipts", b_connection: "B's receipts"}
