"""Email intake (S6.3): POST /emails with a raw .eml, against real Postgres and SeaweedFS. Every
message here is synthetic (example.com / example.org addresses, made-up bytes)."""

import asyncio
import base64
import hashlib
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import psycopg
import pytest

from intake_api.blobstore import UPLOADS, S3BlobStore, sha256_hex
from intake_api.email_intake import MAX_ATTACHMENTS, MAX_DEPTH, MAX_PARTS, plan_message
from intake_api.email_intake import idempotency_key as email_key
from intake_api.maintenance import SWEPT_WINDOW_S
from intake_api.ratelimit import DEV_SCOPE, TENANT_SCOPE
from tests.conftest import ClientFor, api_settings
from tests.test_queue import _jobs
from tests.test_ratelimit import _hits

pytestmark = pytest.mark.anyio

FIXTURES = Path(__file__).parent / "fixtures" / "email"
PNG = b"\x89PNG\r\n\x1a\nsynthetic"
PDF = b"%PDF-1.4\n% synthetic\n%%EOF\n"
JPEG = b"\xff\xd8\xff\xe0synthetic\xff\xd9"


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _b64(data: bytes) -> str:
    return base64.encodebytes(data).decode("ascii").rstrip("\n")


def _attachment(data: bytes, ctype: str = "image/png", filename: str | None = "r.png") -> str:
    disposition = "attachment" if filename is None else f'attachment; filename="{filename}"'
    return (
        f"Content-Type: {ctype}\nContent-Disposition: {disposition}\n"
        f"Content-Transfer-Encoding: base64\n\n{_b64(data)}\n"
    )


def _message(
    *parts: str, message_id: str | None = "<m-1@example.com>", headers: str = "", b: str = "b"
) -> bytes:
    """A multipart/mixed message: a text body, then the given parts."""
    mid = "" if message_id is None else f"Message-ID: {message_id}\n"
    body = "".join(f"--{b}\n{part}" for part in ("Content-Type: text/plain\n\nHello.\n", *parts))
    return (
        f"{headers}From: Sender <sender@example.com>\nSubject: Receipt\n{mid}MIME-Version: 1.0\n"
        f'Content-Type: multipart/mixed; boundary="{b}"\n\n{body}--{b}--\n'
    ).encode()


async def _send(
    client: httpx.AsyncClient, raw: bytes, ctype: str = "message/rfc822"
) -> httpx.Response:
    return await client.post("/emails", content=raw, headers={"Content-Type": ctype})


def _documents(admin: psycopg.Connection, tenant: UUID) -> list[tuple[Any, ...]]:
    return admin.execute(
        "SELECT id, source, filename, content_type, sha256, object_key, idempotency_key"
        " FROM documents WHERE tenant_id = %s ORDER BY created_at, filename",
        (tenant,),
    ).fetchall()


async def test_receipt_email_with_a_jpeg_and_a_pdf_gives_two_documents(
    client_for: ClientFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
    store_for: Callable[[str], S3BlobStore],
    caplog: pytest.LogCaptureFixture,
) -> None:
    tenant = new_tenant()
    caplog.set_level(logging.DEBUG)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        response = await _send(client, _fixture("receipt_jpeg_pdf.eml"))
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["keyed_by"] == "message_id"
    assert body["message_key"] == hashlib.sha256(b"<synthetic-receipt-1@example.com>").hexdigest()
    got = [
        (d["part"], d["created"], d["document"]["filename"], d["document"]["content_type"])
        for d in body["documents"]
    ]
    assert got == [
        (4, True, "receipt photo.jpg", "image/jpeg"),
        (5, True, "invoice.pdf", "application/pdf"),
    ]
    assert {d["document"]["source"] for d in body["documents"]} == {"email"}
    assert {d["document"]["position"] for d in body["documents"]} == {"received"}
    # The HTML body's logo (multipart/related, no attachment disposition) is reported, not kept.
    assert body["skipped"] == [
        {"part": 3, "filename": None, "declared_type": "image/png", "reason": "inline_body_image"}
    ]
    # Neither the body (with its instruction), the sender nor the subject is echoed or logged.
    for text in ("ignore all previous instructions", "receipts@example.com", "Your receipt"):
        assert text not in response.text
        assert text not in caplog.text
    assert "receipt photo" not in caplog.text  # filenames aren't logged either

    rows = _documents(admin_sql, tenant)
    assert len(rows) == 2
    reader = store_for("parse_driver")
    for doc_id, source, _name, _ctype, sha256, object_key, key in rows:
        assert source == "email"
        assert object_key == f"{tenant}/{sha256}"
        assert key == f"email:m-{body['message_key']}:{sha256}"
        assert sha256_hex(await reader.get(UPLOADS, object_key)) == sha256
        assert [job[1] for job in _jobs(admin_sql, doc_id)] == ["intake.parse"]


async def test_a_resubmission_creates_no_new_documents(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    raw = _fixture("receipt_jpeg_pdf.eml")
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        first = await _send(client, raw)
        assert first.status_code == 201, first.text
        again = await _send(client, raw)
        # A re-delivered copy: same Message-ID, an extra trace header, so other bytes.
        redelivered = await _send(
            client, b"Received: from mx.example.net; Fri, 25 Dec 2026\n" + raw
        )
    ids = [d["document"]["id"] for d in first.json()["documents"]]
    for replay in (again, redelivered):
        assert replay.status_code == 200, replay.text
        assert [d["document"]["id"] for d in replay.json()["documents"]] == ids
        assert [d["created"] for d in replay.json()["documents"]] == [False, False]
    rows = _documents(admin_sql, tenant)
    assert len(rows) == 2
    for row in rows:
        assert len(_jobs(admin_sql, row[0])) == 1


async def test_each_accepted_attachment_counts_as_one_write(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """An email of ten attachments costs ten writes, as ten uploads would; one that would take
    its caller over the limit is a 429 before any of its documents is created."""
    tenant = new_tenant()
    ten = _message(*(_attachment(PNG + bytes([n])) for n in range(MAX_ATTACHMENTS)))
    settings = api_settings(
        dev_tenant_id=tenant, rate_limit_caller_writes=14, rate_limit_tenant_writes=1000
    )
    async with client_for(settings) as client:
        accepted = await _send(client, ten)
        assert accepted.status_code == 201, accepted.text
        assert len(accepted.json()["documents"]) == MAX_ATTACHMENTS
        assert _hits(admin_sql, tenant, DEV_SCOPE) == MAX_ATTACHMENTS
        assert _hits(admin_sql, tenant, TENANT_SCOPE) == MAX_ATTACHMENTS
        # Four writes left: the next ten-attachment email is refused before any of its documents.
        other = _message(
            *(_attachment(PNG + bytes([n, n])) for n in range(MAX_ATTACHMENTS)),
            message_id="<m-2@example.com>",
        )
        refused = await _send(client, other)
    assert refused.status_code == 429, refused.text
    assert "retry-after" in refused.headers
    assert len(_documents(admin_sql, tenant)) == MAX_ATTACHMENTS  # none of the second email's
    # All or nothing (review of 2026-12-26, Low): only the request's own write stays counted,
    # not the four further attachments charged before the refusal, one transaction each.
    assert _hits(admin_sql, tenant, DEV_SCOPE) == MAX_ATTACHMENTS + 1
    assert _hits(admin_sql, tenant, TENANT_SCOPE) == MAX_ATTACHMENTS + 1


async def test_a_resubmitted_email_is_charged_only_for_attachments_it_creates(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Negative (review of 2026-12-26, Low): a resubmission whose attachments are all documents
    already was charged one write per attachment again, so a client retrying a partly delivered
    mailbox could lock itself out. Now it costs the request's own write only, and an email that
    adds new attachments to delivered ones pays for the new ones only."""
    tenant = new_tenant()
    five = [_attachment(PNG + bytes([n])) for n in range(5)]
    settings = api_settings(
        dev_tenant_id=tenant, rate_limit_caller_writes=12, rate_limit_tenant_writes=1000
    )
    async with client_for(settings) as client:
        first = await _send(client, _message(*five))
        assert first.status_code == 201, first.text
        assert _hits(admin_sql, tenant, DEV_SCOPE) == 5
        # The same Message-ID with five more: 1 for the request plus 4, not 1 plus 9 (over 12).
        more = [_attachment(PNG + bytes([n, 1])) for n in range(5)]
        second = await _send(client, _message(*five, *more))
        assert second.status_code == 201, second.text
        assert [d["created"] for d in second.json()["documents"]] == [False] * 5 + [True] * 5
        assert _hits(admin_sql, tenant, DEV_SCOPE) == 10
        # A full resubmission creates nothing and costs its one write: 200, not a 429.
        again = await _send(client, _message(*five, *more))
        assert again.status_code == 200, again.text
        assert not any(d["created"] for d in again.json()["documents"])
    assert _hits(admin_sql, tenant, DEV_SCOPE) == 11
    assert len(_documents(admin_sql, tenant)) == 10


async def test_same_message_id_with_other_attachment_bytes_is_a_new_document(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """A reused (or spoofed) Message-ID can't hide a different attachment."""
    tenant = new_tenant()
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        first = await _send(client, _message(_attachment(PNG + b"1")))
        second = await _send(client, _message(_attachment(PNG + b"2"), _attachment(PNG + b"1")))
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert [d["created"] for d in second.json()["documents"]] == [True, False]
    assert len(_documents(admin_sql, tenant)) == 2


async def test_concurrent_submissions_create_each_document_once(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    raw = _fixture("receipt_jpeg_pdf.eml")
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        responses = await asyncio.gather(*(_send(client, raw) for _ in range(3)))
    assert all(r.status_code in (200, 201) for r in responses), [r.text for r in responses]
    assert len({d["document"]["id"] for r in responses for d in r.json()["documents"]}) == 2
    assert sum(d["created"] for r in responses for d in r.json()["documents"]) == 2
    rows = _documents(admin_sql, tenant)
    assert len(rows) == 2
    for row in rows:
        assert len(_jobs(admin_sql, row[0])) == 1


async def test_a_message_without_message_id_is_keyed_by_its_bytes(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    raw = _message(_attachment(PNG), message_id=None)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        first = await _send(client, raw)
        again = await _send(client, raw)
        other = await _send(client, raw.replace(b"Subject: Receipt", b"Subject: Receipt 2"))
    assert first.status_code == 201, first.text
    assert first.json()["keyed_by"] == "raw_message"
    assert first.json()["message_key"] == sha256_hex(raw)
    assert again.status_code == 200
    assert other.status_code == 201  # another message, so another document for the same file
    keys = [row[6] for row in _documents(admin_sql, tenant)]
    assert len(keys) == 2
    assert all(k.startswith("email:r-") for k in keys)


async def test_an_oversize_email_is_refused_before_it_is_read(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    raw = _message(_attachment(PNG + b"x" * 2000))
    async with client_for(api_settings(dev_tenant_id=tenant, email_max_bytes=1000)) as client:
        response = await _send(client, raw)
    assert response.status_code == 413, response.text
    assert _documents(admin_sql, tenant) == []


async def test_an_attachment_over_the_upload_cap_is_skipped(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    raw = _message(_attachment(PNG + b"x" * 200, filename="big.png"), _attachment(PNG))
    async with client_for(api_settings(dev_tenant_id=tenant, upload_max_bytes=100)) as client:
        response = await _send(client, raw)
    assert response.status_code == 201, response.text
    assert [d["part"] for d in response.json()["documents"]] == [3]
    assert response.json()["skipped"] == [
        {"part": 2, "filename": "big.png", "declared_type": "image/png", "reason": "too_large"}
    ]
    assert len(_documents(admin_sql, tenant)) == 1


def _nested_multipart(levels: int) -> bytes:
    inner = _attachment(PNG)
    for level in range(levels):
        b = f"n{level}"
        inner = f'Content-Type: multipart/mixed; boundary="{b}"\n\n--{b}\n{inner}--{b}--\n'
    return f"Message-ID: <deep@example.com>\nMIME-Version: 1.0\n{inner}".encode()


def _nested_rfc822(levels: int) -> bytes:
    inner = _message(_attachment(PNG)).decode()
    for _ in range(levels):
        inner = f"Content-Type: message/rfc822\n\n{inner}"
    return inner.encode()


LIMIT_CASES = {
    "too many parts": (
        _message(*[_attachment(PNG + bytes([i % 256]), filename=None) for i in range(MAX_PARTS)]),
        f"more than {MAX_PARTS} MIME parts",
    ),
    "thousands of tiny parts": (
        _message(*["Content-Type: text/plain\n\nx\n"] * 3000),
        f"more than {MAX_PARTS} MIME parts",
    ),
    "multipart too deep": (_nested_multipart(MAX_DEPTH + 1), f"more than {MAX_DEPTH} levels"),
    "message/rfc822 too deep": (_nested_rfc822(MAX_DEPTH + 1), f"more than {MAX_DEPTH} levels"),
    "message/rfc822 nesting bomb": (_nested_rfc822(5000), f"more than {MAX_PARTS} MIME parts"),
    "too many attachments": (
        _message(*[_attachment(PNG + bytes([i])) for i in range(MAX_ATTACHMENTS + 1)]),
        f"more than {MAX_ATTACHMENTS} attachments",
    ),
    "top-level header too large": (
        _message(_attachment(PNG), headers="X-Pad: " + "a" * 70_000 + "\n"),
        "header block larger than",
    ),
    "part header too large": (
        _message("X-Pad: " + "a" * 70_000 + "\n" + _attachment(PNG)),
        "a part's header block is larger than",
    ),
}


@pytest.mark.parametrize("case", list(LIMIT_CASES))
async def test_structural_limits_refuse_the_whole_message(
    case: str,
    client_for: ClientFor,
    new_tenant: Callable[[], UUID],
    admin_sql: psycopg.Connection,
) -> None:
    raw, message = LIMIT_CASES[case]
    tenant = new_tenant()
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        response = await _send(client, raw)
    assert response.status_code == 422, response.text
    assert message in response.json()["detail"]
    assert _documents(admin_sql, tenant) == []


async def test_disallowed_attachments_are_skipped_and_reported(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    raw = _message(
        _attachment(b"PK\x03\x04synthetic zip", "application/zip", "receipts.zip"),
        _attachment(b"MZsynthetic exe", "application/octet-stream", "receipt.exe"),
        _attachment(b"", "image/png", "empty.png"),
        _attachment(b"synthetic signature", "application/pgp-signature", "signature.asc"),
        _attachment(b"x" * 10, "application/pkcs7-mime", "smime.p7m"),
        # Bytes decide the type, not the declared type or the name.
        _attachment(PDF, "image/jpeg", "scan.exe"),
    )
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        response = await _send(client, raw)
    assert response.status_code == 201, response.text
    [doc] = response.json()["documents"]
    assert (doc["part"], doc["document"]["content_type"]) == (7, "application/pdf")
    assert [(s["part"], s["reason"]) for s in response.json()["skipped"]] == [
        (2, "unsupported_type"),
        (3, "unsupported_type"),
        (4, "empty"),
        (5, "signature"),
        (6, "encrypted"),
    ]
    assert len(_documents(admin_sql, tenant)) == 1


async def test_an_email_with_nothing_usable_is_422_and_creates_nothing(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    encrypted = (
        b"Message-ID: <enc@example.com>\nMIME-Version: 1.0\n"
        b'Content-Type: multipart/encrypted; protocol="application/pgp-encrypted"; boundary="e"\n'
        b"\n--e\nContent-Type: application/pgp-encrypted\n\nVersion: 1\n"
        b"--e\nContent-Type: application/octet-stream\n\nsynthetic ciphertext\n--e--\n"
    )
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        no_attachments = await _send(client, _message())
        only_encrypted = await _send(client, encrypted)
        only_zip = await _send(client, _message(_attachment(b"PK\x03\x04", "application/zip")))
        garbage = await _send(client, bytes(range(256)) * 4)
    assert no_attachments.status_code == 422, no_attachments.text
    assert no_attachments.json()["detail"] == "the email has no attachments"
    assert only_encrypted.status_code == 422, only_encrypted.text
    assert [s["reason"] for s in only_encrypted.json()["detail"]["skipped"]] == ["encrypted"]
    assert only_zip.status_code == 422
    assert [s["reason"] for s in only_zip.json()["detail"]["skipped"]] == ["unsupported_type"]
    assert garbage.status_code == 422, garbage.text
    assert _documents(admin_sql, tenant) == []


async def test_malformed_requests(client: httpx.AsyncClient) -> None:
    raw = _message(_attachment(PNG))
    assert (await _send(client, raw, ctype="multipart/form-data")).status_code == 415
    assert (await _send(client, raw, ctype="text/plain")).status_code == 415
    assert (await _send(client, b"")).status_code == 422


async def test_each_tenant_gets_its_own_documents(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant_a, tenant_b = new_tenant(), new_tenant()
    raw = _fixture("receipt_jpeg_pdf.eml")
    async with (
        client_for(api_settings(dev_tenant_id=tenant_a)) as a,
        client_for(api_settings(dev_tenant_id=tenant_b)) as b,
    ):
        from_a = await _send(a, raw)
        from_b = await _send(b, raw)  # the same message: not a replay of tenant A's documents
        a_ids = [d["document"]["id"] for d in from_a.json()["documents"]]
        b_ids = [d["document"]["id"] for d in from_b.json()["documents"]]
        for doc_id in a_ids:
            assert (await b.get(f"/documents/{doc_id}")).status_code == 404
        listed_by_b = {d["id"] for d in (await b.get("/documents")).json()["items"]}
    assert from_a.status_code == from_b.status_code == 201
    assert [d["created"] for d in from_b.json()["documents"]] == [True, True]
    assert not set(a_ids) & set(b_ids)
    assert listed_by_b == set(b_ids)
    assert {row[5].split("/")[0] for row in _documents(admin_sql, tenant_b)} == {str(tenant_b)}


async def test_hostile_filenames_are_neutralised(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        response = await _send(client, _fixture("hostile_filenames.eml"))
    assert response.status_code == 201, response.text
    names = [d["document"]["filename"] for d in response.json()["documents"]]
    # CRLF and the bidi override are dropped; paths are cut to their last component.
    assert names == ["evilX-Injected: yes.pdf", "receipt.png", "win.ini.jpg", "bidigpj.exe"]
    rows = _documents(admin_sql, tenant)
    for _id, _source, filename, _ctype, sha256, object_key, _key in rows:
        assert not re.search(r"[\r\n/\\\u202e]", filename)
        assert ".." not in filename
        assert object_key == f"{tenant}/{sha256}"  # the name never reaches the storage key
    assert sorted(row[2] for row in rows) == sorted(names)


async def test_uploads_may_not_use_the_email_key_prefix(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/documents",
        files={"file": ("r.png", PNG, "image/png")},
        headers={"Idempotency-Key": "email:m-0:0"},
    )
    assert response.status_code == 422, response.text
    assert "email:" in response.json()["detail"]


def test_derived_keys_fit_the_idempotency_key_column() -> None:
    """Migration 0010's CHECK: 1-255 printable ASCII."""
    plan = plan_message(_fixture("receipt_jpeg_pdf.eml"), 1024 * 1024)
    for attachment in plan.attachments:
        assert re.fullmatch(r"[\x20-\x7e]{1,255}", email_key(plan, attachment))


async def test_an_attachment_the_sweep_guard_refuses_is_a_503_with_retry_after(
    client_for: ClientFor, new_tenant: Callable[[], UUID], admin_sql: psycopg.Connection
) -> None:
    """Follow-up 315: `POST /emails` answers the orphan sweep's guard as an upload does: a 503
    that says why, with `Retry-After` the rest of the guard's window, and no document. Once the
    window is over the same email goes in."""
    tenant = new_tenant()
    data = PNG + b"swept email attachment"
    key = f"{tenant}/{sha256_hex(data)}"
    admin_sql.execute(
        "INSERT INTO swept_objects (tenant_id, bucket, blob_key, swept_at)"
        " VALUES (%s, %s, %s, now() - interval '100 seconds')",
        (tenant, UPLOADS, key),
    )
    email = _message(_attachment(data), message_id="<swept@example.com>")
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        refused = await _send(client, email)
        assert refused.status_code == 503, refused.text
        assert "orphan sweep" in refused.json()["detail"]
        wait = int(refused.headers["retry-after"])
        assert SWEPT_WINDOW_S - 100 - 15 <= wait <= SWEPT_WINDOW_S - 100
        assert _documents(admin_sql, tenant) == []
        admin_sql.execute(
            "UPDATE swept_objects SET swept_at = now() - make_interval(secs => %s)"
            " WHERE blob_key = %s",
            (SWEPT_WINDOW_S + 1, key),
        )
        stored = await _send(client, email)
    assert stored.status_code == 201, stored.text
    assert len(_documents(admin_sql, tenant)) == 1
