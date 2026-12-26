"""Follow-ups 116 and 100: the intake routes' log context (the new document's id, the request's
tenant, the sign-in hash pool) and `store_document`'s domain error, against real Postgres and
SeaweedFS."""

import base64
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from uuid import UUID, uuid4

import psycopg
import pytest

from intake_api import logs
from intake_api import sessions as web
from intake_api.blobstore import BlobStoreError, BlobUnavailableError, S3BlobStore
from intake_api.dbadmin import libpq_dsn
from intake_api.documents import IntakeError, store_document
from intake_api.sessions import create_user
from tests.conftest import ClientFor, Db, SessionsFor, api_settings

# Parametrized async tests need the marker in the module (follow-up 27).
pytestmark = pytest.mark.anyio

PNG = b"\x89PNG\r\n\x1a\n"
JPEG = b"\xff\xd8\xff\xe0log-context\xff\xd9"


class _Seen(logging.Handler):
    """Each record's message with the log context in force where it was logged."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.records: list[tuple[str, dict[str, str]]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append((record.getMessage(), logs.current()))

    def contexts(self, message: str) -> list[dict[str, str]]:
        return [context for got, context in self.records if got == message]


@contextmanager
def seen() -> Iterator[_Seen]:
    probe = _Seen()
    root = logging.getLogger()
    level = root.level
    root.addHandler(probe)
    root.setLevel(logging.INFO)
    try:
        yield probe
    finally:
        root.removeHandler(probe)
        root.setLevel(level)


def _png() -> bytes:
    return PNG + uuid4().bytes


async def test_an_upload_binds_its_new_document_and_tenant(
    client_for: ClientFor, new_tenant: Callable[[], UUID]
) -> None:
    tenant = new_tenant()
    data = _png()
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        with seen() as probe:
            created = await client.post(
                "/documents",
                files={"file": ("r.png", data, "image/png")},
                headers={"Idempotency-Key": f"k-{uuid4()}"},
            )
            assert created.status_code == 201, created.text
            replay = await client.post(
                "/documents",
                files={"file": ("r.png", data, "image/png")},
                headers={"Idempotency-Key": created.request.headers["Idempotency-Key"]},
            )
            assert replay.status_code == 200, replay.text
    doc_id = created.json()["id"]
    [received] = probe.contexts("document received")
    [replayed] = probe.contexts("document upload replayed")
    for context in (received, replayed):
        assert context["document_id"] == doc_id and context["tenant_id"] == str(tenant)
    # Negative: the binding ends with its request.
    assert logs.current() == {}


async def test_each_email_attachment_binds_its_own_document(
    client_for: ClientFor, new_tenant: Callable[[], UUID]
) -> None:
    tenant = new_tenant()
    parts = "".join(
        f'--b\nContent-Type: {ctype}\nContent-Disposition: attachment; filename="{name}"\n'
        f"Content-Transfer-Encoding: base64\n\n{base64.b64encode(data).decode()}\n"
        for ctype, name, data in (("image/png", "a.png", _png()), ("image/jpeg", "b.jpg", JPEG))
    )
    raw = (
        f"From: s@example.com\nMessage-ID: <log-{uuid4()}@example.com>\nMIME-Version: 1.0\n"
        f'Content-Type: multipart/mixed; boundary="b"\n\n{parts}--b--\n'
    ).encode()
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        with seen() as probe:
            response = await client.post(
                "/emails", content=raw, headers={"Content-Type": "message/rfc822"}
            )
    assert response.status_code == 201, response.text
    ids = [d["document"]["id"] for d in response.json()["documents"]]
    received = probe.contexts("document received")
    assert [c["document_id"] for c in received] == ids and len(set(ids)) == 2
    assert all(c["tenant_id"] == str(tenant) for c in received)
    # Negative: the email's own summary line names no single document.
    [summary] = [c for m, c in probe.records if m.startswith("email received")]
    assert "document_id" not in summary and summary["tenant_id"] == str(tenant)


async def test_the_sign_in_hash_runs_in_the_request_context(
    client_for: ClientFor,
    new_tenant: Callable[[], UUID],
    db: Db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = new_tenant()
    email, password = f"p-{uuid4().hex[:10]}@example.test", f"pw-{uuid4().hex}"
    create_user(libpq_dsn(db.url("migrator")), tenant, email, password)
    real_verify = web._verify
    pool_probe = logging.getLogger("tests.hash_pool")

    def verify(candidate: str, encoded: str | None) -> bool:
        pool_probe.info("hashing")  # on the pool's thread
        return real_verify(candidate, encoded)

    monkeypatch.setattr(web, "_verify", verify)
    body = {"workspace": str(tenant), "email": email, "password": password, "transport": "token"}
    async with client_for(api_settings(dev_tenant_id=None)) as client:
        with seen() as probe:
            signed_in = await client.post(
                "/auth/sessions", json=body, headers={"X-Request-ID": "sign-in-1"}
            )
            assert signed_in.status_code == 201, signed_in.text
            token = signed_in.json()["token"]
            current = await client.get(
                "/auth/session", headers={"authorization": f"Bearer {token}"}
            )
            assert current.status_code == 200
    [hashing] = probe.contexts("hashing")
    assert hashing["request_id"] == "sign-in-1"
    [signed] = [c for m, c in probe.records if m.startswith("signed in")]
    assert signed["tenant_id"] == str(tenant) and signed["request_id"] == "sign-in-1"
    # Negative: a failed sign-in binds no tenant.
    async with client_for(api_settings(dev_tenant_id=None)) as client:
        with seen() as probe:
            refused = await client.post("/auth/sessions", json={**body, "password": "wrong-pw"})
    assert refused.status_code == 401
    [refusal] = [c for m, c in probe.records if m.startswith("sign-in refused")]
    assert "tenant_id" not in refusal


class _FailingStore:
    def __init__(self, error: BlobStoreError) -> None:
        self.error = error

    async def put(self, bucket: str, key: str, data: bytes, content_type: str) -> None:
        raise self.error


@pytest.mark.parametrize(
    ("error", "transient"),
    [(BlobUnavailableError("down"), True), (BlobStoreError("access denied"), False)],
)
async def test_store_document_raises_a_domain_error_not_http(
    sessions_for: SessionsFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    error: BlobStoreError,
    transient: bool,
) -> None:
    tenant = new_tenant()
    with pytest.raises(IntakeError) as raised:
        await store_document(
            sessions_for("api"),
            _FailingStore(error),  # type: ignore[arg-type]
            tenant,
            _png(),
            "image/png",
            filename="r.png",
            source="upload",
            idempotency_key=None,
        )
    assert (raised.value.what, raised.value.transient) == ("object store", transient)
    row = admin_sql.execute("SELECT count(*) FROM documents WHERE tenant_id = %s", (tenant,))
    assert row.fetchone() == (0,)


async def test_a_refused_insert_is_a_non_transient_domain_error(
    sessions_for: SessionsFor, store_for: Callable[[str], S3BlobStore]
) -> None:
    with pytest.raises(IntakeError) as raised:  # a tenant with no row: the insert is refused
        await store_document(
            sessions_for("api"),
            store_for("api"),
            uuid4(),
            _png(),
            "image/png",
            filename="r.png",
            source="upload",
            idempotency_key=None,
        )
    assert (raised.value.what, raised.value.transient) == ("database", False)
