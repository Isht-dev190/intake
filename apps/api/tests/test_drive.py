"""Google Drive intake (S6.2, ADR 0024) against real Postgres and SeaweedFS, with Google replaced
by a scripted httpx transport: no request leaves the machine. Every token, ID and file here is
synthetic."""

import hashlib
import json
import random
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlsplit
from uuid import UUID

import httpx
import psycopg
import pytest
from sqlalchemy import text

from intake_api import observability
from intake_api.app import create_app
from intake_api.blobstore import UPLOADS, BlobAccessDeniedError, S3BlobStore, sha256_hex
from intake_api.drive import (
    BINDING_COOKIE,
    SCOPE_READONLY,
    CallbackLimiter,
    DriveConfigError,
    DriveRuntime,
    DriveSettings,
    OAuthClient,
    Poller,
    PollReport,
    code_challenge,
    file_key,
    parse_oauth_client,
)
from intake_api.maintenance import SWEPT_WINDOW_S
from tests.conftest import SessionsFor, api_settings
from tests.test_queue import _jobs

pytestmark = pytest.mark.anyio

REDIRECT = "http://127.0.0.1:8000/integrations/google-drive/callback"
CLIENT_SECRET = "test-client-secret-not-real"  # noqa: S105 (a synthetic test value)
REFRESH = "1//synthetic-refresh-token"
ACCESS = "ya29.synthetic-access-token"
FOLDER = "synthFolder_01"
PNG = b"\x89PNG\r\n\x1a\nsynthetic drive receipt"
PDF = b"%PDF-1.4\n% synthetic drive receipt\n%%EOF\n"


def _client_json(**web: Any) -> bytes:
    return json.dumps(
        {
            "web": {
                "client_id": "synthetic-client.apps.googleusercontent.com",
                "client_secret": CLIENT_SECRET,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": [REDIRECT],
                **web,
            }
        }
    ).encode()


def _oauth() -> OAuthClient:
    return parse_oauth_client(_client_json(), REDIRECT)


@dataclass
class FakeGoogle:
    """Google's token endpoint and Drive's files.list and files.get, scripted."""

    files: dict[str, tuple[dict[str, Any], bytes]] = field(default_factory=dict)
    expected_challenge: str | None = None
    refresh_error: str | None = None  # e.g. "invalid_grant"
    list_status: int = 200
    list_reasons: list[str] = field(default_factory=list)  # a 403's `error.errors[].reason`
    incomplete: bool = False  # answer listings with `incompleteSearch: true`
    # file id -> (status, reasons): files.get?alt=media answers this instead of the bytes.
    download_errors: dict[str, tuple[int, list[str]]] = field(default_factory=dict)
    served: dict[str, bytes] = field(default_factory=dict)  # bytes other than the listed ones
    granted_scope: str = SCOPE_READONLY
    page_size: int | None = None  # split listings into pages of this many files
    # The revoke endpoint's answers, in order (status, JSON body); 200 once they run out.
    revoke_answers: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)

    def add(self, file_id: str, data: bytes, mime: str, *, size: bool = True, **meta: Any) -> str:
        md5 = hashlib.md5(data, usedforsecurity=False).hexdigest()
        info: dict[str, Any] = {"id": file_id, "name": f"{file_id}.bin", "mimeType": mime}
        info |= {"md5Checksum": md5, **meta}
        if size:
            info["size"] = str(len(data))
        self.files[file_id] = (info, data)
        return file_key(file_id, md5)

    def downloads(self) -> list[str]:
        return [
            r.url.path.rsplit("/", 1)[1]
            for r in self.requests
            if r.url.path.startswith("/drive/v3/files/") and r.url.params.get("alt") == "media"
        ]

    def token_calls(self) -> list[dict[str, str]]:
        return [
            dict(parse_qsl(r.content.decode()))
            for r in self.requests
            if r.url.host == "oauth2.googleapis.com" and r.url.path == "/token"
        ]

    def revokes(self) -> list[httpx.Request]:
        return [
            r
            for r in self.requests
            if r.url.host == "oauth2.googleapis.com" and r.url.path == "/revoke"
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "oauth2.googleapis.com" and request.url.path == "/token":
            return self._token(dict(parse_qsl(request.content.decode())))
        if request.url.host == "oauth2.googleapis.com" and request.url.path == "/revoke":
            if dict(parse_qsl(request.content.decode())).get("token") != REFRESH:
                return httpx.Response(400, json={"error": "invalid_token"})
            status, body = self.revoke_answers.pop(0) if self.revoke_answers else (200, {})
            return httpx.Response(status, json=body)
        if request.url.host == "www.googleapis.com":
            if request.headers.get("authorization") != f"Bearer {ACCESS}":
                return httpx.Response(401, json={"error": {"code": 401}})
            if request.url.path == "/drive/v3/files":
                return self._list(request)
            if request.url.path.startswith("/drive/v3/files/"):
                file_id = request.url.path.rsplit("/", 1)[1]
                if file_id in self.download_errors:
                    return _drive_refusal(*self.download_errors[file_id])
                found = self.files.get(file_id)
                if found is None:
                    return httpx.Response(404, json={"error": {"code": 404}})
                return httpx.Response(200, content=self.served.get(file_id, found[1]))
        return httpx.Response(599)  # anything else is a test bug

    def _token(self, form: dict[str, str]) -> httpx.Response:
        if form.get("client_secret") != CLIENT_SECRET:
            return httpx.Response(401, json={"error": "invalid_client"})
        if form.get("grant_type") == "authorization_code":
            verifier = form.get("code_verifier", "")
            if form.get("code") != "synthetic-code" or (
                code_challenge(verifier) != self.expected_challenge
            ):
                return httpx.Response(400, json={"error": "invalid_grant"})
            if form.get("redirect_uri") != REDIRECT:
                return httpx.Response(400, json={"error": "redirect_uri_mismatch"})
            body = {"access_token": ACCESS, "refresh_token": REFRESH, "scope": self.granted_scope}
            return httpx.Response(200, json={**body, "expires_in": 3599, "token_type": "Bearer"})
        if form.get("grant_type") == "refresh_token":
            if self.refresh_error is not None or form.get("refresh_token") != REFRESH:
                return httpx.Response(400, json={"error": self.refresh_error or "invalid_grant"})
            return httpx.Response(200, json={"access_token": ACCESS, "expires_in": 3599})
        return httpx.Response(400, json={"error": "unsupported_grant_type"})

    def _list(self, request: httpx.Request) -> httpx.Response:
        if self.list_status != 200:
            return _drive_refusal(self.list_status, self.list_reasons)
        assert request.url.params["q"] == f"'{FOLDER}' in parents and trashed = false"
        listed = [info for info, _ in self.files.values()]
        start = int(request.url.params.get("pageToken", "0"))
        size = self.page_size or len(listed) or 1
        body: dict[str, Any] = {"files": listed[start : start + size]}
        if self.incomplete:
            body["incompleteSearch"] = True
        if start + size < len(listed):
            body["nextPageToken"] = str(start + size)
        return httpx.Response(200, json=body)


def _drive_refusal(status: int, reasons: list[str]) -> httpx.Response:
    """Drive's error body: `{"error": {"code", "errors": [{"reason"}]}}`."""
    errors = [{"domain": "global", "reason": r, "message": "synthetic"} for r in reasons]
    return httpx.Response(status, json={"error": {"code": status, "errors": errors}})


@asynccontextmanager
async def _api(
    tenant: UUID,
    google: FakeGoogle,
    *,
    oauth: OAuthClient | None = None,
    configured: bool = True,
    settings: DriveSettings | None = None,
    **app_settings: Any,
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(
        api_settings(dev_tenant_id=tenant, session_cookie_secure=False, **app_settings)
    )
    app.state.drive = DriveRuntime(
        settings or DriveSettings(),
        (oauth or _oauth()) if configured else None,
        transport=httpx.MockTransport(google.handler),
    )
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client,
    ):
        yield client


async def _start(client: httpx.AsyncClient, google: FakeGoogle) -> dict[str, str]:
    response = await client.post("/integrations/google-drive/connect")
    assert response.status_code == 200, response.text
    query = {
        k: v[0] for k, v in parse_qs(urlsplit(response.json()["authorization_url"]).query).items()
    }
    google.expected_challenge = query["code_challenge"]
    return query


async def _connect(client: httpx.AsyncClient, google: FakeGoogle) -> UUID:
    query = await _start(client, google)
    response = await client.get(
        "/integrations/google-drive/callback",
        params={"state": query["state"], "code": "synthetic-code"},
    )
    assert response.status_code == 200, response.text
    return UUID(response.json()["connection"]["id"])


async def _connected_with_folder(client: httpx.AsyncClient, google: FakeGoogle) -> UUID:
    connection_id = await _connect(client, google)
    response = await client.put("/integrations/google-drive/folder", json={"folder_id": FOLDER})
    assert response.status_code == 200, response.text
    return connection_id


@asynccontextmanager
async def _poller(
    sessions_for: SessionsFor,
    store: S3BlobStore,
    google: FakeGoogle,
    *,
    upload_max_bytes: int = 20 * 1024 * 1024,
    **settings: Any,
) -> AsyncIterator[Poller]:
    drive = DriveRuntime(DriveSettings(**settings), _oauth())
    # Seeded: full jitter draws from 0 up, so an unseeded back-off can be over before the test's
    # next statement (follow-up 981). The first five draws are 0.07 of the bound or more.
    rng = random.Random(7)
    async with httpx.AsyncClient(transport=httpx.MockTransport(google.handler)) as http:
        yield Poller(sessions_for("api"), store, drive, http, upload_max_bytes, rng)


def _connection(admin: psycopg.Connection, connection_id: UUID) -> dict[str, Any]:
    cursor = admin.execute(
        "SELECT status, folder_id, consecutive_failures, last_error_class, documents_created,"
        " next_poll_at > now() AS later, poll_lease FROM drive_connections WHERE id = %s",
        (connection_id,),
    )
    names = [c.name for c in cursor.description or []]
    row = cursor.fetchone()
    assert row is not None
    return dict(zip(names, row, strict=True))


def _due_now(admin: psycopg.Connection, connection_id: UUID) -> None:
    admin.execute(
        "UPDATE drive_connections SET next_poll_at = now() - interval '1 second' WHERE id = %s",
        (connection_id,),
    )


def _drive_documents(admin: psycopg.Connection, tenant: UUID) -> list[tuple[Any, ...]]:
    return admin.execute(
        "SELECT id, source, filename, content_type, sha256, idempotency_key FROM documents"
        " WHERE tenant_id = %s ORDER BY filename",
        (tenant,),
    ).fetchall()


# -- connect and callback -------------------------------------------------------------------


async def test_connect_and_callback_store_an_active_connection_and_its_refresh_token(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        query = await _start(client, google)
        assert query["code_challenge_method"] == "S256"
        assert query["scope"] == SCOPE_READONLY
        assert query["access_type"] == "offline"
        assert query["redirect_uri"] == REDIRECT
        assert query["state"].startswith(f"{tenant.hex}.")
        response = await client.get(
            "/integrations/google-drive/callback",
            params={"state": query["state"], "code": "synthetic-code"},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["connection"]["status"] == "active"
        assert body["action"] == "choose a folder"
        for secret in (REFRESH, ACCESS, CLIENT_SECRET, query["state"]):
            assert secret not in response.text
        status = (await client.get("/integrations/google-drive")).json()
        assert status["connection"]["id"] == body["connection"]["id"]
    [exchange] = google.token_calls()
    assert exchange["grant_type"] == "authorization_code"
    assert code_challenge(exchange["code_verifier"]) == query["code_challenge"]
    tokens = admin_sql.execute(
        "SELECT t.refresh_token, c.status, c.connected_by FROM drive_tokens t"
        " JOIN drive_connections c ON c.id = t.connection_id WHERE c.tenant_id = %s",
        (tenant,),
    ).fetchall()
    assert tokens == [(REFRESH, "active", "dev")]
    # Only hashes of the state and the binding are stored.
    stored = admin_sql.execute(
        "SELECT state_hash, used_at IS NOT NULL FROM drive_oauth_states WHERE tenant_id = %s",
        (tenant,),
    ).fetchall()
    assert stored == [(hashlib.sha256(query["state"].encode()).digest(), True)]


async def test_a_replayed_state_is_refused_and_google_is_called_once(
    new_tenant: Callable[[], UUID],
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        query = await _start(client, google)
        params = {"state": query["state"], "code": "synthetic-code"}
        first = await client.get("/integrations/google-drive/callback", params=params)
        assert first.status_code == 200, first.text
        client.cookies.set(BINDING_COOKIE, "x", path="/integrations/google-drive/callback")
        replay = await client.get("/integrations/google-drive/callback", params=params)
    assert replay.status_code == 400
    assert "already used" in replay.json()["detail"]
    assert len(google.token_calls()) == 1


async def test_a_state_from_another_browser_or_a_tampered_one_is_refused(
    new_tenant: Callable[[], UUID],
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        query = await _start(client, google)
        binding = client.cookies.get(BINDING_COOKIE)
        assert binding is not None
        params = {"state": query["state"], "code": "synthetic-code"}
        # A tampered state: refused before any lookup, the real one still usable.
        tampered = query["state"][:-1] + ("A" if query["state"][-1] != "A" else "B")
        bad = await client.get(
            "/integrations/google-drive/callback", params={**params, "state": tampered}
        )
        assert bad.status_code == 400
        # Another browser (no binding cookie) is refused.
        client.cookies.clear()
        no_cookie = await client.get("/integrations/google-drive/callback", params=params)
        assert no_cookie.status_code == 400
        # The wrong binding burns the state: the right one afterwards is refused too.
        client.cookies.set(BINDING_COOKIE, "wrong", path="/integrations/google-drive/callback")
        wrong = await client.get("/integrations/google-drive/callback", params=params)
        assert wrong.status_code == 400 and "did not start" in wrong.json()["detail"]
        client.cookies.set(BINDING_COOKIE, binding, path="/integrations/google-drive/callback")
        after = await client.get("/integrations/google-drive/callback", params=params)
        assert after.status_code == 400 and "already used" in after.json()["detail"]
        status = (await client.get("/integrations/google-drive")).json()
    assert status["connection"] is None
    assert google.token_calls() == []


async def test_an_expired_state_is_refused(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        query = await _start(client, google)
        admin_sql.execute(
            "UPDATE drive_oauth_states SET expires_at = now() - interval '1 second'"
            " WHERE tenant_id = %s",
            (tenant,),
        )
        response = await client.get(
            "/integrations/google-drive/callback",
            params={"state": query["state"], "code": "synthetic-code"},
        )
    assert response.status_code == 400 and "expired" in response.json()["detail"]
    assert google.token_calls() == []


async def test_a_consent_without_the_drive_scope_stores_nothing(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant, google = new_tenant(), FakeGoogle(granted_scope="openid")
    async with _api(tenant, google) as client:
        query = await _start(client, google)
        response = await client.get(
            "/integrations/google-drive/callback",
            params={"state": query["state"], "code": "synthetic-code"},
        )
    assert response.status_code == 400
    count = admin_sql.execute(
        "SELECT count(*) FROM drive_connections WHERE tenant_id = %s", (tenant,)
    ).fetchone()
    assert count == (0,)


async def test_the_browser_connect_redirects_to_google_and_sets_the_binding_cookie(
    new_tenant: Callable[[], UUID],
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        response = await client.get("/integrations/google-drive/connect")
    assert response.status_code == 303
    assert response.headers["location"].startswith("https://accounts.google.com/o/oauth2/auth?")
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{BINDING_COOKIE}=")
    for attribute in ("HttpOnly", "SameSite=lax", "Path=/integrations/google-drive/callback"):
        assert attribute.lower() in cookie.lower()


async def test_connect_without_a_client_file_is_a_503(new_tenant: Callable[[], UUID]) -> None:
    async with _api(new_tenant(), FakeGoogle(), configured=False) as client:
        response = await client.post("/integrations/google-drive/connect")
        status = (await client.get("/integrations/google-drive")).json()
    assert response.status_code == 503
    assert status["configured"] is False and "runbooks/google-drive" in status["action"]


def test_the_client_file_must_be_a_google_web_client_with_the_redirect_registered() -> None:
    assert _oauth().client_id == "synthetic-client.apps.googleusercontent.com"
    bad = [
        json.dumps({"installed": json.loads(_client_json())["web"]}).encode(),
        _client_json(token_uri="https://attacker.example/token"),  # noqa: S106 (a URL)
        _client_json(redirect_uris=["http://localhost:9999/cb"]),
        _client_json(client_secret=""),
        b"not json",
    ]
    for raw in bad:
        with pytest.raises(DriveConfigError) as caught:
            parse_oauth_client(raw, REDIRECT)
        assert CLIENT_SECRET not in str(caught.value)


# -- the poller -----------------------------------------------------------------------------


async def test_a_poll_imports_new_receipts_once_and_a_re_poll_imports_nothing(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    tenant, google = new_tenant(), FakeGoogle(page_size=2)
    png_key = google.add("filePng1", PNG, "image/png")
    pdf_key = google.add("filePdf1", PDF, "application/pdf")
    google.add("fileDoc1", b"", "application/vnd.google-apps.document", size=False)
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
    async with _poller(sessions_for, store_for("api"), google) as poller:
        assert (tenant, connection_id) in await poller.due()
        first = await poller.poll(tenant, connection_id)
        assert (first.outcome, first.created, first.replayed) == ("ok", 2, 0)
        assert first.skipped["google_native"] == 1
        assert sorted(google.downloads()) == ["filePdf1", "filePng1"]
        # Not due again until the interval passes.
        assert (await poller.poll(tenant, connection_id)).outcome == "not_due"
        _due_now(admin_sql, connection_id)
        second = await poller.poll(tenant, connection_id)
    assert (second.outcome, second.created, second.replayed) == ("ok", 0, 2)
    assert len(google.downloads()) == 2  # nothing downloaded again
    rows = _drive_documents(admin_sql, tenant)
    assert {(r[1], r[3], r[5]) for r in rows} == {
        ("drive", "image/png", png_key),
        ("drive", "application/pdf", pdf_key),
    }
    reader = store_for("parse_driver")
    for doc_id, _source, _name, _ctype, sha256, _key in rows:
        assert sha256_hex(await reader.get(UPLOADS, f"{tenant}/{sha256}")) == sha256
        assert [job[1] for job in _jobs(admin_sql, doc_id)] == ["intake.parse"]
    state = _connection(admin_sql, connection_id)
    assert state["status"] == "active" and state["documents_created"] == 2
    assert state["later"] and state["poll_lease"] is None


async def test_a_drive_key_does_not_expire_like_a_client_key(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    """Migration 0019: `intake_release_idempotency_key` leaves `drive:` keys, so a document
    older than the client-key TTL still holds its Drive file's key."""
    tenant, google = new_tenant(), FakeGoogle()
    key = google.add("fileOld1", PNG + b"old", "image/png")
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
    async with _poller(sessions_for, store_for("api"), google) as poller:
        assert (await poller.poll(tenant, connection_id)).created == 1
        admin_sql.execute(
            "UPDATE documents SET created_at = now() - interval '30 days' WHERE tenant_id = %s",
            (tenant,),
        )
        async with sessions_for("api")() as session:
            await session.execute(
                text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant)}
            )
            released = await session.execute(
                text("SELECT intake_release_idempotency_key(:k)"), {"k": key}
            )
            assert released.scalar_one() is False
    held = admin_sql.execute(
        "SELECT count(*) FROM documents WHERE tenant_id = %s AND idempotency_key = %s",
        (tenant, key),
    ).fetchone()
    assert held == (1,)


async def test_oversized_and_wrong_type_files_are_refused_and_not_downloaded_again(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    google.add("fileBig1", PNG + b"x" * 2000, "image/png")  # its metadata says too large
    hidden = google.add("fileBig2", PNG + b"y" * 2000, "image/png", size=False)  # only its bytes
    fake = google.add("fileFake", b"MZ not a png at all", "image/png")  # lies about its type
    google.add("fileExe1", b"MZ", "application/x-msdownload")
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
    async with _poller(sessions_for, store_for("api"), google, upload_max_bytes=1000) as poller:
        first = await poller.poll(tenant, connection_id)
        assert (first.outcome, first.created) == ("ok", 0)
        assert first.skipped == {"too_large": 2, "unsupported_type": 2}
        assert sorted(google.downloads()) == ["fileBig2", "fileFake"]
        _due_now(admin_sql, connection_id)
        second = await poller.poll(tenant, connection_id)
    assert second.skipped["refused_before"] == 2
    assert sorted(google.downloads()) == ["fileBig2", "fileFake"]  # not downloaded again
    assert _drive_documents(admin_sql, tenant) == []
    refused = admin_sql.execute(
        "SELECT file_key, reason FROM drive_skipped_files WHERE tenant_id = %s ORDER BY reason",
        (tenant,),
    ).fetchall()
    assert refused == [(hidden, "too_large"), (fake, "unsupported_type")]


async def test_invalid_grant_marks_the_connection_reconnect_needed_without_retries(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    google.add("filePng2", PNG + b"2", "image/png")
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
        google.refresh_error = "invalid_grant"  # revoked, or a Testing app's 7-day expiry
        async with _poller(sessions_for, store_for("api"), google) as poller:
            report = await poller.poll(tenant, connection_id)
            assert report.outcome == "reconnect_needed"
            assert (tenant, connection_id) not in await poller.due()
        state = _connection(admin_sql, connection_id)
        assert state["status"] == "reconnect_needed"
        assert state["last_error_class"] == "InvalidGrant"
        assert state["consecutive_failures"] == 0  # not counted as a retryable failure
        status = (await client.get("/integrations/google-drive")).json()
        assert "connect again" in status["action"]
        assert (await client.post("/integrations/google-drive/retry")).status_code == 409
        # Connecting again re-arms the same connection.
        google.refresh_error = None
        assert await _connect(client, google) == connection_id
    assert _connection(admin_sql, connection_id)["status"] == "active"
    assert google.downloads() == []


async def test_transient_failures_back_off_then_dead_letter_and_retry_re_arms(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    tenant, google = new_tenant(), FakeGoogle(list_status=503)
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
        async with _poller(
            sessions_for, store_for("api"), google, max_failures=2, backoff_base_s=60
        ) as poller:
            first = await poller.poll(tenant, connection_id)
            assert (first.outcome, first.error_class) == ("retrying", "DriveUnavailable")
            state = _connection(admin_sql, connection_id)
            assert state["status"] == "active" and state["consecutive_failures"] == 1
            _due_now(admin_sql, connection_id)
            second = await poller.poll(tenant, connection_id)
            assert second.outcome == "failed"
            assert _connection(admin_sql, connection_id)["status"] == "failed"
            assert (tenant, connection_id) not in await poller.due()
            status = (await client.get("/integrations/google-drive")).json()
            assert "polling stopped (DriveUnavailable)" in status["action"]
            retried = await client.post("/integrations/google-drive/retry")
            assert retried.status_code == 200, retried.text
            google.list_status = 200
            third = await poller.poll(tenant, connection_id)
    assert third.outcome == "ok"
    state = _connection(admin_sql, connection_id)
    assert state["status"] == "active" and state["consecutive_failures"] == 0


async def test_a_missing_folder_dead_letters_at_once(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    tenant, google = new_tenant(), FakeGoogle(list_status=404)
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
    async with _poller(sessions_for, store_for("api"), google) as poller:
        report = await poller.poll(tenant, connection_id)
    assert (report.outcome, report.error_class) == ("failed", "FolderNotFound")
    assert _connection(admin_sql, connection_id)["status"] == "failed"


async def test_the_call_budget_stops_a_scan_that_resumes_from_its_page(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    tenant, google = new_tenant(), FakeGoogle(page_size=2)
    for n in range(4):
        google.add(f"fileMany{n}", PNG + bytes([n]), "image/png")
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
    # 3 calls: a token refresh, one list, one download.
    async with _poller(sessions_for, store_for("api"), google, max_calls_per_poll=3) as poller:
        first = await poller.poll(tenant, connection_id)
        assert (first.outcome, first.created, first.calls) == ("partial", 1, 3)
        created = [first.created]
        for _ in range(6):
            _due_now(admin_sql, connection_id)
            created.append((await poller.poll(tenant, connection_id)).created)
    assert sum(created) == 4
    assert len(_drive_documents(admin_sql, tenant)) == 4
    assert len(google.downloads()) == 4  # each file downloaded once


# -- tenancy and disconnect -----------------------------------------------------------------


async def test_connections_are_isolated_between_tenants(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    a, b, google = new_tenant(), new_tenant(), FakeGoogle()
    google.add("filePngA", PNG + b"a", "image/png")
    async with _api(a, google) as client:
        connection_id = await _connected_with_folder(client, google)
    async with _api(b, google) as other:
        status = (await other.get("/integrations/google-drive")).json()
        assert status["connection"] is None
        put = await other.put("/integrations/google-drive/folder", json={"folder_id": "x"})
        assert put.status_code == 404
        assert (await other.delete("/integrations/google-drive")).status_code == 404
        assert (await other.post("/integrations/google-drive/retry")).status_code == 404
    async with _poller(sessions_for, store_for("api"), google) as poller:
        # Under B's tenant the connection is not there to claim.
        assert (await poller.poll(b, connection_id)).outcome == "not_due"
        assert (await poller.poll(a, connection_id)).created == 1
    async with sessions_for("api")() as session:
        await session.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(b)})
        seen = await session.execute(
            text(
                "SELECT (SELECT count(*) FROM drive_tokens),"
                " (SELECT count(*) FROM drive_connections)"
            )
        )
        assert seen.one() == (0, 0)
    assert len(_drive_documents(admin_sql, a)) == 1
    assert _drive_documents(admin_sql, b) == []


async def test_a_folder_id_that_could_alter_the_drive_query_is_refused(
    new_tenant: Callable[[], UUID],
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        await _connect(client, google)
        response = await client.put(
            "/integrations/google-drive/folder", json={"folder_id": "x' or trashed = true or '"}
        )
    assert response.status_code == 422


# -- one bad file, and Drive's other answers (review of 2026-12-26) -------------------------


def _refused_files(admin: psycopg.Connection, tenant: UUID) -> list[tuple[Any, ...]]:
    return admin.execute(
        "SELECT file_key, reason FROM drive_skipped_files WHERE tenant_id = %s ORDER BY reason",
        (tenant,),
    ).fetchall()


async def test_a_file_drive_will_not_serve_is_recorded_and_the_scan_goes_on(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    """A 403 on one download that isn't a rate limit (an abuse flag, blocked downloads) skips
    that file only: the others are imported, the connection stays active, the status says so,
    and retry forgets the record so the next poll tries the file again."""
    tenant, google = new_tenant(), FakeGoogle()
    bad = google.add("fileAbuse", PNG + b"flagged", "image/png")
    google.add("fileGood1", PNG + b"good", "image/png")
    google.download_errors["fileAbuse"] = (403, ["cannotDownloadAbusiveFile"])
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
        async with _poller(sessions_for, store_for("api"), google) as poller:
            first = await poller.poll(tenant, connection_id)
            assert (first.outcome, first.created) == ("ok", 1)
            assert first.skipped["download_refused"] == 1
            assert _connection(admin_sql, connection_id)["status"] == "active"
            assert _refused_files(admin_sql, tenant) == [(bad, "download_refused")]
            status = (await client.get("/integrations/google-drive")).json()
            assert status["files_refused"] == 1 and "1 file(s)" in status["action"]
            _due_now(admin_sql, connection_id)
            second = await poller.poll(tenant, connection_id)
            assert second.skipped["refused_before"] == 1
            assert google.downloads().count("fileAbuse") == 1  # not fetched again
            # The person fixes the file in Drive, then retries: the record is forgotten.
            del google.download_errors["fileAbuse"]
            retried = (await client.post("/integrations/google-drive/retry")).json()
            assert retried["files_refused"] == 0 and retried["action"] is None
            third = await poller.poll(tenant, connection_id)
    assert (third.outcome, third.created) == ("ok", 1)
    assert _refused_files(admin_sql, tenant) == []
    assert len(_drive_documents(admin_sql, tenant)) == 2


async def test_a_rate_limited_download_backs_the_poll_off_and_records_nothing(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    google.add("fileBusy1", PNG + b"busy", "image/png")
    google.download_errors["fileBusy1"] = (403, ["userRateLimitExceeded"])
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
    async with _poller(sessions_for, store_for("api"), google) as poller:
        report = await poller.poll(tenant, connection_id)
    assert (report.outcome, report.error_class) == ("retrying", "DriveRateLimited")
    state = _connection(admin_sql, connection_id)
    assert state["status"] == "active" and state["consecutive_failures"] == 1
    assert _refused_files(admin_sql, tenant) == []


@pytest.mark.parametrize(
    ("reasons", "outcome", "error_class"),
    [
        (["insufficientFilePermissions"], "failed", "DriveForbidden"),
        (["rateLimitExceeded"], "retrying", "DriveRateLimited"),
    ],
)
async def test_a_403_on_the_folder_listing_is_about_the_connection(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
    reasons: list[str],
    outcome: str,
    error_class: str,
) -> None:
    tenant, google = new_tenant(), FakeGoogle(list_status=403, list_reasons=reasons)
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
    async with _poller(sessions_for, store_for("api"), google) as poller:
        report = await poller.poll(tenant, connection_id)
    assert (report.outcome, report.error_class) == (outcome, error_class)
    expected = "failed" if outcome == "failed" else "active"
    assert _connection(admin_sql, connection_id)["status"] == expected


@dataclass
class _RefusingStore:
    """The real store, except that it refuses one file's bytes as a misconfigured bucket
    would (BlobAccessDeniedError, which store_document turns into a non-transient error)."""

    inner: S3BlobStore
    refused: bytes

    async def put(self, bucket: str, key: str, data: bytes, content_type: str) -> None:
        if data == self.refused:
            raise BlobAccessDeniedError("synthetic refusal")
        await self.inner.put(bucket, key, data, content_type)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


async def test_a_file_the_store_refuses_is_recorded_and_the_scan_goes_on(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    poison = PNG + b"refused by the store"
    key = google.add("fileStore", poison, "image/png")
    google.add("fileGood2", PNG + b"stored", "image/png")
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
    store = _RefusingStore(store_for("api"), poison)
    drive = DriveRuntime(DriveSettings(), _oauth())
    async with httpx.AsyncClient(transport=httpx.MockTransport(google.handler)) as http:
        poller = Poller(sessions_for("api"), store, drive, http, 20 * 1024 * 1024)
        report = await poller.poll(tenant, connection_id)
    assert (report.outcome, report.created) == ("ok", 1)
    assert report.skipped["store_refused"] == 1
    assert _connection(admin_sql, connection_id)["status"] == "active"
    assert _refused_files(admin_sql, tenant) == [(key, "store_refused")]


@dataclass
class _RefusingSome:
    """The real store, except that it refuses every file whose bytes are in `refused`."""

    inner: S3BlobStore
    refused: frozenset[bytes]

    async def put(self, bucket: str, key: str, data: bytes, content_type: str) -> None:
        if data in self.refused:
            raise BlobAccessDeniedError("synthetic refusal")
        await self.inner.put(bucket, key, data, content_type)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


async def _poll_with_refusals(
    tenant: UUID,
    google: FakeGoogle,
    sessions_for: SessionsFor,
    store: S3BlobStore,
    refused: list[bytes],
    streak: int = 3,
) -> tuple[UUID, PollReport]:
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
    drive = DriveRuntime(DriveSettings(max_store_refusals_in_a_row=streak), _oauth())
    refusing = _RefusingSome(store, frozenset(refused))
    async with httpx.AsyncClient(transport=httpx.MockTransport(google.handler)) as http:
        poller = Poller(sessions_for("api"), refusing, drive, http, 20 * 1024 * 1024)
        return connection_id, await poller.poll(tenant, connection_id)


async def test_store_refusals_in_a_row_fail_the_connection(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    """Follow-up 159 (opt-in, the ADR 0024 proposal of 2026-12-30): with a streak of 3 set, a
    store that refuses file after file is taken for a misconfigured store, not bad files: the
    third refusal in a row fails the connection as `StoreRefused`, the file that tipped it is
    not recorded, and the scan stops before the next file."""
    tenant, google = new_tenant(), FakeGoogle()
    bad = [PNG + f"refused {n}".encode() for n in range(3)]
    keys = [google.add(f"fileBad{n:02d}", data, "image/png") for n, data in enumerate(bad)]
    google.add("fileLater1", PNG + b"never reached", "image/png")
    connection_id, report = await _poll_with_refusals(
        tenant, google, sessions_for, store_for("api"), bad
    )
    assert (report.outcome, report.error_class) == ("failed", "StoreRefused")
    assert report.skipped["store_refused"] == 2
    row = _connection(admin_sql, connection_id)
    assert (row["status"], row["last_error_class"]) == ("failed", "StoreRefused")
    assert sorted(k for k, _ in _refused_files(admin_sql, tenant)) == sorted(keys[:2])
    assert _drive_documents(admin_sql, tenant) == []
    assert "fileLater1" not in google.downloads()


async def test_by_default_store_refusals_in_a_row_skip_each_file(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    """The default, 0, is ADR 0024 as accepted: however many refusals in a row, each file is
    recorded and skipped and the connection stays active."""
    assert DriveSettings().max_store_refusals_in_a_row == 0
    tenant, google = new_tenant(), FakeGoogle()
    bad = [PNG + f"default {n}".encode() for n in range(4)]
    for n, data in enumerate(bad):
        google.add(f"fileDef{n:02d}", data, "image/png")
    connection_id, report = await _poll_with_refusals(
        tenant, google, sessions_for, store_for("api"), bad, streak=0
    )
    assert (report.outcome, report.skipped["store_refused"]) == ("ok", 4)
    assert _connection(admin_sql, connection_id)["status"] == "active"
    assert len(_refused_files(admin_sql, tenant)) == 4


async def test_store_refusals_with_a_stored_file_between_them_skip_each(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    """The streak counts refusals one after another only: a stored file ends it, so three
    refusals spread out skip each file and the connection stays active."""
    tenant, google = new_tenant(), FakeGoogle()
    bad = [PNG + f"spread {n}".encode() for n in range(3)]
    google.add("fileSpr00", bad[0], "image/png")
    google.add("fileSpr01", bad[1], "image/png")
    google.add("fileGoodA", PNG + b"stored between", "image/png")
    google.add("fileSpr02", bad[2], "image/png")
    connection_id, report = await _poll_with_refusals(
        tenant, google, sessions_for, store_for("api"), bad
    )
    assert (report.outcome, report.created) == ("ok", 1)
    assert report.skipped["store_refused"] == 3
    assert _connection(admin_sql, connection_id)["status"] == "active"
    assert len(_refused_files(admin_sql, tenant)) == 3


async def test_bytes_that_never_match_their_checksum_are_downloaded_once(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    key = google.add("fileOdd01", PNG + b"listed", "image/png")
    google.served["fileOdd01"] = PNG + b"served"  # never the listed version
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
    async with _poller(sessions_for, store_for("api"), google) as poller:
        first = await poller.poll(tenant, connection_id)
        _due_now(admin_sql, connection_id)
        second = await poller.poll(tenant, connection_id)
    assert first.skipped["checksum_mismatch"] == 1
    assert second.skipped["refused_before"] == 1
    assert google.downloads() == ["fileOdd01"]
    assert _refused_files(admin_sql, tenant) == [(key, "checksum_mismatch")]
    assert _drive_documents(admin_sql, tenant) == []


async def test_an_incomplete_listing_makes_the_scan_partial(
    new_tenant: Callable[[], UUID],
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    tenant, google = new_tenant(), FakeGoogle(incomplete=True)
    google.add("filePart1", PNG + b"part", "image/png")
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
    async with _poller(sessions_for, store_for("api"), google) as poller:
        report = await poller.poll(tenant, connection_id)
    assert (report.outcome, report.created, report.incomplete) == ("partial", 1, True)


async def test_a_dead_lettered_connection_is_reported_once(
    new_tenant: Callable[[], UUID],
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reported: list[BaseException] = []
    monkeypatch.setattr(observability, "capture_dead", reported.append)
    tenant, google = new_tenant(), FakeGoogle(list_status=503)
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
    async with _poller(sessions_for, store_for("api"), google, max_failures=1) as poller:
        assert (await poller.poll(tenant, connection_id)).outcome == "failed"
        assert (await poller.poll(tenant, connection_id)).outcome == "not_due"
    assert [type(e).__name__ for e in reported] == ["DriveDeadLetter"]
    assert str(reported[0]) == "DriveUnavailable"


async def test_uploads_may_not_use_the_drive_key_prefix(new_tenant: Callable[[], UUID]) -> None:
    """Follow-up 145: a client key can't take a Drive file version's slot."""
    async with _api(new_tenant(), FakeGoogle()) as client:
        response = await client.post(
            "/documents",
            files={"file": ("r.png", PNG, "image/png")},
            headers={"Idempotency-Key": file_key("fileId01", "0" * 32)},
        )
    assert response.status_code == 422, response.text
    assert "drive:" in response.json()["detail"]


# -- disconnect and the queued revoke (follow-up 148) ----------------------------------------


def _tokens(admin: psycopg.Connection, connection_id: UUID) -> int:
    row = admin.execute(
        "SELECT count(*) FROM drive_tokens WHERE connection_id = %s", (connection_id,)
    ).fetchone()
    assert row is not None
    return int(row[0])


def _revoke_status(admin: psycopg.Connection, connection_id: UUID) -> str | None:
    row = admin.execute(
        "SELECT revoke_status FROM drive_connections WHERE id = %s", (connection_id,)
    ).fetchone()
    assert row is not None
    return row[0]


async def test_disconnect_stops_polling_and_queues_a_revoke_the_poller_sends_then_deletes_the_token(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    google.add("filePngD", PNG + b"d", "image/png")
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
        assert (await client.delete("/integrations/google-drive")).status_code == 204
        assert not google.revokes()  # no Google call inside the request
        status = (await client.get("/integrations/google-drive")).json()
        assert status["connection"]["status"] == "disconnected"
        assert status["connection"]["revoke_status"] == "pending"
        assert status["action"] == "connect a Google account"
        assert _tokens(admin_sql, connection_id) == 1  # kept until the revoke ends
        async with _poller(sessions_for, store_for("api"), google) as poller:
            assert (tenant, connection_id) in await poller.due()
            report = await poller.poll(tenant, connection_id)
            assert (report.outcome, report.calls, report.created) == ("revoked", 1, 0)
            assert (tenant, connection_id) not in await poller.due()
            assert (await poller.poll(tenant, connection_id)).outcome == "not_due"
        status = (await client.get("/integrations/google-drive")).json()
    assert status["connection"]["revoke_status"] == "revoked"
    assert status["action"] == "connect a Google account"
    [revoke] = google.revokes()
    assert revoke.method == "POST"
    assert REFRESH not in str(revoke.url)  # in the form body, never the URL
    assert dict(parse_qsl(revoke.content.decode())) == {"token": REFRESH}
    assert _tokens(admin_sql, connection_id) == 0
    assert _revoke_status(admin_sql, connection_id) == "revoked"
    assert google.downloads() == []  # a disconnected folder is never listed or read again
    assert _drive_documents(admin_sql, tenant) == []


async def test_a_revoke_that_fails_transiently_backs_off_and_is_retried(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    google.revoke_answers = [(503, {"error": "backend_error"}), (429, {})]
    async with _api(tenant, google) as client:
        connection_id = await _connect(client, google)
        assert (await client.delete("/integrations/google-drive")).status_code == 204
    async with _poller(sessions_for, store_for("api"), google, backoff_base_s=60) as poller:
        first = await poller.poll(tenant, connection_id)
        assert (first.outcome, first.error_class) == ("revoke_retrying", "GoogleUnavailable")
        state = _connection(admin_sql, connection_id)
        assert state["consecutive_failures"] == 1 and state["later"]
        assert state["poll_lease"] is None
        assert _tokens(admin_sql, connection_id) == 1
        assert (await poller.poll(tenant, connection_id)).outcome == "not_due"  # backing off
        _due_now(admin_sql, connection_id)
        assert (await poller.poll(tenant, connection_id)).outcome == "revoke_retrying"
        _due_now(admin_sql, connection_id)
        assert (await poller.poll(tenant, connection_id)).outcome == "revoked"
    assert len(google.revokes()) == 3
    assert _tokens(admin_sql, connection_id) == 0
    assert _revoke_status(admin_sql, connection_id) == "revoked"


async def test_a_revoke_timeout_is_transient(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        connection_id = await _connect(client, google)
        assert (await client.delete("/integrations/google-drive")).status_code == 204

    def timing_out(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("synthetic", request=request)

    drive = DriveRuntime(DriveSettings(), _oauth())
    async with httpx.AsyncClient(transport=httpx.MockTransport(timing_out)) as http:
        poller = Poller(sessions_for("api"), store_for("api"), drive, http, 1024)
        report = await poller.poll(tenant, connection_id)
    assert (report.outcome, report.error_class) == ("revoke_retrying", "GoogleTimeout")
    assert _tokens(admin_sql, connection_id) == 1
    assert _revoke_status(admin_sql, connection_id) == "pending"


@pytest.mark.parametrize(
    ("answers", "max_failures", "error_class"),
    [
        ([(400, {"error": "invalid_request"})], 8, "RevokeRefused"),  # permanent: at once
        ([(503, {}), (503, {})], 2, "GoogleUnavailable"),  # transient until max_failures
    ],
)
async def test_a_revoke_that_cannot_succeed_deletes_the_token_and_asks_for_removal_by_hand(
    answers: list[tuple[int, dict[str, Any]]],
    max_failures: int,
    error_class: str,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reported: list[BaseException] = []
    monkeypatch.setattr(observability, "capture_dead", reported.append)
    tenant, google = new_tenant(), FakeGoogle(revoke_answers=list(answers))
    async with _api(tenant, google) as client:
        connection_id = await _connect(client, google)
        assert (await client.delete("/integrations/google-drive")).status_code == 204
        async with _poller(
            sessions_for, store_for("api"), google, max_failures=max_failures
        ) as poller:
            outcomes = []
            for _ in answers:
                _due_now(admin_sql, connection_id)
                outcomes.append((await poller.poll(tenant, connection_id)).outcome)
            assert outcomes[-1] == "revoke_failed"
            _due_now(admin_sql, connection_id)
            assert (await poller.poll(tenant, connection_id)).outcome == "not_due"
        status = (await client.get("/integrations/google-drive")).json()
    assert _tokens(admin_sql, connection_id) == 0
    assert _revoke_status(admin_sql, connection_id) == "failed"
    assert status["connection"]["last_error_class"] == error_class
    assert "myaccount.google.com/connections" in status["action"]
    assert [str(e) for e in reported] == [error_class]  # once, at the transition


async def test_a_token_google_already_considers_invalid_counts_as_revoked(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    """The person removed the access in their Google account first, or the 7-day Testing expiry
    passed: Google answers `invalid_token`, and there is nothing left to revoke."""
    tenant = new_tenant()
    google = FakeGoogle(revoke_answers=[(400, {"error": "invalid_token"})])
    async with _api(tenant, google) as client:
        connection_id = await _connect(client, google)
        assert (await client.delete("/integrations/google-drive")).status_code == 204
    async with _poller(sessions_for, store_for("api"), google) as poller:
        assert (await poller.poll(tenant, connection_id)).outcome == "revoked"
    assert _tokens(admin_sql, connection_id) == 0
    assert _revoke_status(admin_sql, connection_id) == "revoked"


async def test_connecting_again_supersedes_a_queued_revoke(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    """A revoke of the old token could end the new grant too (same Google account): a
    reconnect drops the queued revoke and deletes the old token unrevoked."""
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        old = await _connect(client, google)
        assert (await client.delete("/integrations/google-drive")).status_code == 204
        new = await _connect(client, google)
        status = (await client.get("/integrations/google-drive")).json()
    assert new != old
    assert status["connection"]["id"] == str(new)
    assert status["connection"]["revoke_status"] is None
    assert _revoke_status(admin_sql, old) == "superseded"
    assert (_tokens(admin_sql, old), _tokens(admin_sql, new)) == (0, 1)
    async with _poller(sessions_for, store_for("api"), google) as poller:
        assert (tenant, old) not in await poller.due()
        assert (await poller.poll(tenant, old)).outcome == "not_due"
    assert google.revokes() == []


async def test_a_poll_in_flight_when_the_connection_is_disconnected_writes_nothing_more(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    """Disconnect clears the poll's lease: the poll's closing write is fenced out, so it can't
    put the connection back on the poll schedule or touch the queued revoke."""
    tenant, google = new_tenant(), FakeGoogle()
    google.add("filePngF", PNG + b"f", "image/png")
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
        original = google.handler

        def disconnect_mid_poll(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/drive/v3/files":
                admin_sql.execute(
                    "UPDATE drive_connections SET status = 'disconnected',"
                    " disconnected_at = now(), revoke_status = 'pending', poll_lease = NULL,"
                    " revoke_deadline_at = now() + interval '1 day',"
                    " next_poll_at = now() WHERE id = %s",
                    (connection_id,),
                )
            return original(request)

        drive = DriveRuntime(DriveSettings(), _oauth())
        async with httpx.AsyncClient(transport=httpx.MockTransport(disconnect_mid_poll)) as http:
            poller = Poller(sessions_for("api"), store_for("api"), drive, http, 20 * 1024 * 1024)
            await poller.poll(tenant, connection_id)
            state = _connection(admin_sql, connection_id)
            assert state["status"] == "disconnected"
            assert state["later"] is False  # still due: for the revoke, not a poll
            assert _revoke_status(admin_sql, connection_id) == "pending"
            assert (await poller.poll(tenant, connection_id)).outcome == "revoked"
    assert _tokens(admin_sql, connection_id) == 0


# -- the callback's rate limit (follow-up 154) ----------------------------------------------


def test_the_callback_limiter_counts_per_client_and_window_and_bounds_its_memory() -> None:
    now = [100.0]
    limiter = CallbackLimiter(limit=2, window_s=60, max_clients=2, clock=lambda: now[0])
    assert limiter.check("a") is None
    assert limiter.check("a") is None
    assert limiter.check("a") == 60  # the third in the window
    assert limiter.check("b") is None  # another client has its own count
    assert limiter.check("c") == 60  # two live clients tracked already: a new one waits
    now[0] += 60
    assert limiter.check("a") is None  # a new window
    assert limiter.check("c") is None  # "b"'s window ended, so it was dropped for "c"
    assert CallbackLimiter(limit=0, window_s=60).check("a") is None  # 0 is off


async def test_a_callback_past_the_limit_is_a_429_that_touches_no_row(
    new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google, settings=DriveSettings(callback_limit=2)) as client:
        query = await _start(client, google)
        for _ in range(2):
            bogus = await client.get(
                "/integrations/google-drive/callback", params={"state": "x", "code": "c"}
            )
            assert bogus.status_code == 400
        response = await client.get(
            "/integrations/google-drive/callback",
            params={"state": query["state"], "code": "synthetic-code"},
        )
        assert response.status_code == 429, response.text
        assert 1 <= int(response.headers["retry-after"]) <= 60
    used = admin_sql.execute(
        "SELECT used_at FROM drive_oauth_states WHERE tenant_id = %s", (tenant,)
    ).fetchall()
    assert used == [(None,)]  # the state is still unused: the request never reached it
    assert google.token_calls() == []


async def test_the_status_names_the_connect_url_on_the_callback_origin(
    new_tenant: Callable[[], UUID],
) -> None:
    async with _api(new_tenant(), FakeGoogle()) as client:
        status = (await client.get("/integrations/google-drive")).json()
    assert status["connect_url"] == "http://127.0.0.1:8000/integrations/google-drive/connect"
    async with _api(new_tenant(), FakeGoogle(), configured=False) as client:
        status = (await client.get("/integrations/google-drive")).json()
    assert status["connect_url"] is None


# -- the poller process (follow-up 146) -----------------------------------------------------


def test_intake_worker_drive_runs_the_drive_poller(monkeypatch: pytest.MonkeyPatch) -> None:
    from intake_api import drive, worker

    calls: list[bool] = []

    async def fake_poller(*, once: bool = False) -> int:
        calls.append(once)
        return 0

    monkeypatch.setattr(drive, "run_poller", fake_poller)
    monkeypatch.setattr("sys.argv", ["intake-worker", "drive", "--once"])
    with pytest.raises(SystemExit) as exit_:
        worker.main()
    assert exit_.value.code == 0
    assert calls == [True]


def test_the_compose_drive_poller_is_behind_its_profile_with_the_api_credentials() -> None:
    compose = (Path(__file__).resolve().parents[3] / "compose.yaml").read_text(encoding="utf-8")
    match = re.search(r"^  drive-poller:\n((?:    .*\n|\s*\n)+)", compose, re.MULTILINE)
    assert match is not None
    block = match.group(1)
    assert "    profiles: [drive]\n" in block  # a plain `docker compose up` leaves it out
    assert 'command: ["intake-worker", "drive"]' in block
    assert "postgresql+psycopg://api@db:5432/intake" in block
    # The API folder file by file, not whole (follow-up 210; test_poller_mounts.py).
    assert "source: ./infra/local/credentials/api/google_oauth_client.json\n" in block
    assert "source: ./infra/local/credentials/api\n" not in block
    assert "read_only: true" in block and "cap_drop: [ALL]" in block
    assert "docker.sock" not in compose


# -- review of 2026-12-26: Sheets shares the OAuth client; unexpected failures ---------------


def _sheets_target(admin: psycopg.Connection, tenant: UUID) -> None:
    """A Google Sheets target for the tenant (ADR 0025): the same OAuth client as Drive."""
    admin.execute(
        "INSERT INTO sheets_targets (tenant_id, status, sheet_title, connected_by)"
        " VALUES (%s, 'creating', 'Synthetic receipts', 'dev')",
        (tenant,),
    )


async def test_a_disconnect_while_a_sheets_target_lives_deletes_the_token_without_a_revoke(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    """Negative (review of 2026-12-26, Medium): Google's revoke may end the whole grant of the
    OAuth client for the account, Sheets' included, so with a live Sheets target the poller
    deletes the Drive token unrevoked and the status says why."""
    tenant, google = new_tenant(), FakeGoogle()
    async with _api(tenant, google) as client:
        connection_id = await _connect(client, google)
        _sheets_target(admin_sql, tenant)
        assert (await client.delete("/integrations/google-drive")).status_code == 204
        async with _poller(sessions_for, store_for("api"), google) as poller:
            report = await poller.poll(tenant, connection_id)
            assert (report.outcome, report.calls) == ("revoke_skipped", 0)
            assert (tenant, connection_id) not in await poller.due()
        status = (await client.get("/integrations/google-drive")).json()
    assert google.revokes() == []
    assert _tokens(admin_sql, connection_id) == 0
    assert _revoke_status(admin_sql, connection_id) == "skipped_shared"
    assert status["connection"]["revoke_status"] == "skipped_shared"
    assert "Google Sheets" in status["action"]


async def test_without_a_sheets_target_the_revoke_is_sent(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    """The skip is the tenant's own: another tenant's Sheets target doesn't stop this revoke."""
    tenant, other, google = new_tenant(), new_tenant(), FakeGoogle()
    _sheets_target(admin_sql, other)
    async with _api(tenant, google) as client:
        connection_id = await _connect(client, google)
        assert (await client.delete("/integrations/google-drive")).status_code == 204
    async with _poller(sessions_for, store_for("api"), google) as poller:
        assert (await poller.poll(tenant, connection_id)).outcome == "revoked"
    assert len(google.revokes()) == 1
    assert _revoke_status(admin_sql, connection_id) == "revoked"


class _BrokenGoogle(FakeGoogle):
    """A transport that fails in a way no check expects (a bug, or an answer of an unknown
    shape): the folder listing raises a plain exception."""

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.googleapis.com" and request.url.path == "/drive/v3/files":
            raise KeyError("synthetic")
        return super().handler(request)


async def test_an_unexpected_error_dead_letters_the_connection_and_the_poller_goes_on(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    """Negative (review of 2026-12-26, Low): an exception outside the expected classes used to
    leave `poll` and stop the poller process; the connection is now dead-lettered (the class
    only is recorded) and the next connection is polled as usual."""
    broken, healthy = new_tenant(), new_tenant()
    bad_google, good_google = _BrokenGoogle(), FakeGoogle()
    good_google.add("filePngU", PNG + b"u", "image/png")
    async with _api(broken, bad_google) as client:
        bad = await _connected_with_folder(client, bad_google)
    async with _api(healthy, good_google) as client:
        good = await _connected_with_folder(client, good_google)
    async with _poller(sessions_for, store_for("api"), bad_google) as poller:
        report = await poller.poll(broken, bad)
    assert (report.outcome, report.error_class) == ("failed", "UnexpectedError")
    state = _connection(admin_sql, bad)
    assert (state["status"], state["last_error_class"], state["poll_lease"]) == (
        "failed",
        "UnexpectedError",
        None,
    )
    async with _poller(sessions_for, store_for("api"), good_google) as poller:
        assert (await poller.poll(healthy, good)).created == 1


async def test_a_file_the_sweep_guard_refuses_waits_out_the_window_without_a_failure(
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    sessions_for: SessionsFor,
    store_for: Callable[[str], S3BlobStore],
) -> None:
    """Follow-up 315: the orphan sweep removed this file's stored copy 100 s ago, so migration
    0026's guard refuses its row (`documents.SweptObjectError`). The poll is no failure: the
    connection stays active with no failure counted and no error class, the file is not
    recorded as refused, and the next poll is due when the guard's window ends. Once it has,
    the file goes in. Negative: a store that refuses a file still records it as refused
    (`test_a_file_the_store_refuses_is_recorded_and_the_scan_goes_on`)."""
    tenant, google = new_tenant(), FakeGoogle()
    data = PNG + b"swept drive file"
    google.add("fileSwept", data, "image/png")
    key = f"{tenant}/{sha256_hex(data)}"
    admin_sql.execute(
        "INSERT INTO swept_objects (tenant_id, bucket, blob_key, swept_at)"
        " VALUES (%s, %s, %s, now() - interval '100 seconds')",
        (tenant, UPLOADS, key),
    )
    async with _api(tenant, google) as client:
        connection_id = await _connected_with_folder(client, google)
    async with _poller(sessions_for, store_for("api"), google) as poller:
        report = await poller.poll(tenant, connection_id)
        assert (report.outcome, report.created, report.error_class) == ("swept_wait", 0, None)
        state = _connection(admin_sql, connection_id)
        assert (state["status"], state["consecutive_failures"], state["last_error_class"]) == (
            "active",
            0,
            None,
        )
        assert state["later"] and state["poll_lease"] is None
        waits = admin_sql.execute(
            "SELECT extract(epoch FROM next_poll_at - now()) FROM drive_connections WHERE id = %s",
            (connection_id,),
        ).fetchone()
        assert waits is not None
        assert SWEPT_WINDOW_S - 100 - 15 <= float(waits[0]) <= SWEPT_WINDOW_S - 100
        assert _refused_files(admin_sql, tenant) == []
        assert _drive_documents(admin_sql, tenant) == []

        admin_sql.execute(
            "UPDATE swept_objects SET swept_at = now() - make_interval(secs => %s)"
            " WHERE blob_key = %s",
            (SWEPT_WINDOW_S + 1, key),
        )
        _due_now(admin_sql, connection_id)
        again = await poller.poll(tenant, connection_id)
    assert (again.outcome, again.created) == ("ok", 1)
