"""Follow-ups 317 and 318 for Google Drive: a refresh Google refuses because another refresh
rotated the token and stored the new one meanwhile is made once more with the stored token,
instead of marking the connection `reconnect_needed`; a refusal with the stored token unchanged
still does; and the folder list's one deadline stays below the web app's wait.

Google is the scripted transport of `test_drive`; every token and ID is synthetic."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import httpx
import psycopg
import pytest

import intake_api.drive as drive_module
from intake_api.blobstore import S3BlobStore
from tests.conftest import SessionsFor
from tests.test_drive import (
    ACCESS,
    REFRESH,
    FakeGoogle,
    _api,
    _connect,
    _connected_with_folder,
    _connection,
    _poller,
)
from tests.test_drive_folders import FolderGoogle

pytestmark = pytest.mark.anyio

FOLDERS_URL = "/integrations/google-drive/folders"
ROTATED = "1//synthetic-token-another-refresh-stored"
WEB_DRIVE_API = Path(__file__).parents[2] / "web" / "src" / "app" / "integrations" / "drive"


@dataclass
class SupersedingGoogle(FolderGoogle):
    """Refuses `REFRESH` as `invalid_grant` and, as it does, another refresh's rotated token is
    stored (`on_refused`, here the admin connection); answers a refresh with `accepted`."""

    accepted: str = ROTATED
    on_refused: Callable[[], None] | None = None

    def _token(self, form: dict[str, str]) -> httpx.Response:
        if form.get("grant_type") != "refresh_token":
            return super()._token(form)
        if form.get("refresh_token") == self.accepted:
            return httpx.Response(200, json={"access_token": ACCESS, "expires_in": 3599})
        if self.on_refused is not None:
            self.on_refused()
        return httpx.Response(400, json={"error": "invalid_grant"})


def _store(admin: psycopg.Connection, connection_id: UUID, token: str) -> Callable[[], None]:
    def store() -> None:
        admin.execute(
            "UPDATE drive_tokens SET refresh_token = %s WHERE connection_id = %s",
            (token, connection_id),
        )

    return store


def _stored(admin: psycopg.Connection, connection_id: UUID) -> str:
    row = admin.execute(
        "SELECT refresh_token FROM drive_tokens WHERE connection_id = %s", (connection_id,)
    ).fetchone()
    assert row is not None
    return str(row[0])


def _refreshed_with(google: FakeGoogle) -> list[str]:
    return [c["refresh_token"] for c in google.token_calls() if c["grant_type"] == "refresh_token"]


async def test_the_folder_list_retries_once_with_a_token_stored_meanwhile(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    google = SupersedingGoogle()
    async with _api(new_tenant(), google) as client:
        connection_id = await _connect(client, google)
        google.on_refused = _store(admin_sql, connection_id, ROTATED)
        response = await client.get(FOLDERS_URL)
    assert response.status_code == 200, response.text
    assert _refreshed_with(google) == [REFRESH, ROTATED]
    assert _stored(admin_sql, connection_id) == ROTATED
    state = _connection(admin_sql, connection_id)
    assert state["status"] == "active"


async def test_the_folder_list_refused_with_the_stored_token_unchanged_is_a_409(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Negative: nothing stored a new token, so the refusal is about the grant: no retry."""
    google = SupersedingGoogle()
    async with _api(new_tenant(), google) as client:
        connection_id = await _connect(client, google)
        response = await client.get(FOLDERS_URL)
    assert response.status_code == 409
    assert _refreshed_with(google) == [REFRESH]
    assert _stored(admin_sql, connection_id) == REFRESH


async def test_a_poll_whose_token_was_superseded_retries_instead_of_asking_to_reconnect(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    tenant, google = new_tenant(), SupersedingGoogle()
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
    google.on_refused = _store(admin_sql, connection_id, ROTATED)
    async with _poller(sessions_for, store_for("api"), google) as poller:
        report = await poller.poll(tenant, connection_id)
    assert report.outcome == "ok", report
    assert _refreshed_with(google) == [REFRESH, ROTATED]
    state = _connection(admin_sql, connection_id)
    assert state["status"] == "active" and state["last_error_class"] is None


async def test_a_poll_refused_twice_still_asks_to_reconnect_and_retries_only_once(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    """Negative: the stored token changed but Google refuses it too (the grant is gone): the
    connection is `reconnect_needed` after one retry, not a loop."""
    tenant, google = new_tenant(), SupersedingGoogle(accepted="1//synthetic-never-sent")
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
    google.on_refused = _store(admin_sql, connection_id, ROTATED)
    async with _poller(sessions_for, store_for("api"), google) as poller:
        report = await poller.poll(tenant, connection_id)
    assert report.outcome == "reconnect_needed"
    assert _refreshed_with(google) == [REFRESH, ROTATED]
    assert _connection(admin_sql, connection_id)["status"] == "reconnect_needed"


def test_the_folder_list_deadline_stays_below_the_web_apps_wait() -> None:
    """Follow-up 318: the API's one folder-list deadline against the web app's own value, read
    from its source, so changing either past the other fails here."""
    source = (WEB_DRIVE_API / "drive-api.ts").read_text(encoding="utf-8")
    found = re.findall(r"^const LIST_TIMEOUT_MS = (\d+);$", source, flags=re.MULTILINE)
    assert len(found) == 1, "drive-api.ts no longer declares LIST_TIMEOUT_MS as a number"
    web_wait_s = int(found[0]) / 1000
    assert web_wait_s > drive_module.FOLDER_LIST_DEADLINE_S
    # Each Google call's own timeout fits inside the deadline at its default.
    assert drive_module.DriveSettings().timeout_s < drive_module.FOLDER_LIST_DEADLINE_S
