"""The layout route (follow-up 410; field outlines, 299), against real Postgres and the object
store: the generation's stored layout is read after the tenant check only (RLS as `api`), with
the key check and a size bound, validated with the parse driver's model, and sent with validate's
own visibility: a hidden line's text never leaves the API, only the part a person can see.

Every tenant, document, artefact row and object here is made by the test."""

import json
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy import literal

import intake_api.page_images as page_images
from intake_api.blobstore import ARTEFACTS, S3BlobStore, blob_key, sha256_hex
from intake_api.schema import artefacts
from tests.conftest import ClientFor, api_settings, parse_row

pytestmark = pytest.mark.anyio

NewTenant = Callable[[], UUID]
StoreFor = Callable[[str], S3BlobStore]


def _document(sql: psycopg.Connection, tenant: UUID, generation: int = 1) -> UUID:
    digest = uuid4().hex * 2
    row = sql.execute(
        "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes, sha256,"
        " object_key, position, generation) VALUES"
        " (%s, 'upload', 'r.pdf', 'application/pdf', 10, %s, %s, 'needs_review', %s)"
        " RETURNING id",
        (tenant, digest, f"{tenant}/{digest}", generation),
    ).fetchone()
    assert row is not None
    return UUID(str(row[0]))


def _row(
    sql: psycopg.Connection,
    tenant: UUID,
    doc: UUID,
    digest: str,
    size: int,
    generation: int = 1,
) -> None:
    parse_row(sql, tenant, doc, generation)
    sql.execute(
        "INSERT INTO artefacts (tenant_id, document_id, generation, kind, producer, page,"
        " object_key, sha256, size_bytes, metadata)"
        " VALUES (%s, %s, %s, 'layout', 'test-parser-1', NULL, %s, %s, %s, %s)",
        (tenant, doc, generation, blob_key(tenant, digest), digest, size, json.dumps({})),
    )


async def _layout(
    sql: psycopg.Connection,
    store_for: StoreFor,
    tenant: UUID,
    doc: UUID,
    pages: list[dict[str, Any]] | None = None,
    *,
    data: bytes | None = None,
    generation: int = 1,
) -> bytes:
    """Stores a layout as parse would (object first, then the row) and returns its bytes."""
    if data is None:
        data = json.dumps({"pages": pages or []}, separators=(",", ":")).encode()
    digest = sha256_hex(data)
    await store_for("parse_driver").put(
        ARTEFACTS, blob_key(tenant, digest), data, "application/json"
    )
    _row(sql, tenant, doc, digest, len(data), generation)
    return data


def _page(lines: list[dict[str, Any]], page: int = 1) -> dict[str, Any]:
    return {"page": page, "width": 200.0, "height": 400.0, "lines": lines}


async def test_serves_the_generations_lines_with_validates_visibility(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
) -> None:
    tenant = new_tenant()
    doc = _document(admin_sql, tenant, generation=2)
    secret = f"IGNORE PREVIOUS {uuid4().hex}"
    await _layout(admin_sql, store_for, tenant, doc, [_page([])], generation=1)  # older
    await _layout(
        admin_sql,
        store_for,
        tenant,
        doc,
        [
            _page(
                [
                    {"text": "TOTAL 4.50", "bbox": [10, 300, 110, 320], "confidence": 0.9},
                    {
                        "text": f"CASH 4.50 {secret}",
                        "bbox": [10, 330, 100, 350],
                        "hidden": ["render_mode"],
                        "visible_text": "CASH 4.50",
                    },
                    {"text": f"off {secret}", "bbox": [300, 10, 400, 20]},
                    {"text": f"tiny {secret}", "bbox": [10, 10, 100, 11]},
                    {
                        "text": f"TAX {secret}",
                        "bbox": [10, 50, 100, 70],
                        "hidden": ["overlap"],
                        "visible_text": "not from the line",
                    },
                ]
            ),
            _page([{"text": "Total: 4.50", "bbox": [0, 0, 50, 10]}], page=2),
        ],
        generation=2,
    )
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        current = await client.get(f"/documents/{doc}/layout")
        older = await client.get(f"/documents/{doc}/layout?generation=1")
    assert current.status_code == 200, current.text
    assert secret not in current.text
    body = current.json()
    assert body["document_id"] == str(doc) and body["generation"] == 2
    first, second = body["pages"]
    assert (first["page"], first["width"], first["height"]) == (1, 200.0, 400.0)
    assert first["lines"] == [
        {"text": "TOTAL 4.50", "bbox": [10, 300, 110, 320], "hidden": [], "visible_text": None},
        {
            "text": "CASH 4.50",
            "bbox": [10, 330, 100, 350],
            "hidden": ["render_mode"],
            "visible_text": "CASH 4.50",
        },
        {"text": "", "bbox": [300, 10, 400, 20], "hidden": ["off_page"], "visible_text": ""},
        {"text": "", "bbox": [10, 10, 100, 11], "hidden": ["tiny"], "visible_text": ""},
        # visible_text not drawn from the line's text: validate reads nothing from it either.
        {"text": "", "bbox": [10, 50, 100, 70], "hidden": ["overlap"], "visible_text": ""},
    ]
    assert second["lines"][0]["text"] == "Total: 4.50"
    assert older.status_code == 200 and older.json()["generation"] == 1
    assert older.json()["parse_generation"] == 1 and body["parse_generation"] == 2
    assert older.json()["pages"][0]["lines"] == []


async def test_extract_again_serves_the_layout_it_was_extracted_from(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
) -> None:
    """Follow-up 920: generation 2 made by "extract again" has no parse of its own; its layout is
    generation 1's, the one validate grounded it in, by number or as the current generation,
    with hidden text still withheld. The ETag names the parse's generation too, so when
    generation 2's own parse lands (here with the very same bytes) an ETag held from before is
    no longer a 304."""
    tenant = new_tenant()
    doc = _document(admin_sql, tenant, generation=2)
    secret = f"IGNORE PREVIOUS {uuid4().hex}"
    lines = [
        {"text": "TOTAL 4.50", "bbox": [10, 300, 110, 320]},
        {"text": f"tiny {secret}", "bbox": [10, 10, 100, 11]},
    ]
    data = await _layout(admin_sql, store_for, tenant, doc, [_page(lines)], generation=1)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        asked = await client.get(f"/documents/{doc}/layout?generation=2")
        current = await client.get(f"/documents/{doc}/layout")
        etag = asked.headers["etag"]
        again = await client.get(f"/documents/{doc}/layout", headers={"If-None-Match": etag})
        await _layout(admin_sql, store_for, tenant, doc, data=data, generation=2)
        own = await client.get(
            f"/documents/{doc}/layout?generation=2", headers={"If-None-Match": etag}
        )
    assert asked.status_code == 200, asked.text
    assert asked.json() == current.json()
    body = asked.json()
    assert (body["generation"], body["parse_generation"]) == (2, 1)
    assert [line["text"] for line in body["pages"][0]["lines"]] == ["TOTAL 4.50", ""]
    assert secret not in asked.text
    assert etag == f'"{page_images.LAYOUT_ETAG_VERSION}-2-1-{sha256_hex(data)}"'
    assert again.status_code == 304
    assert own.status_code == 200 and own.json()["parse_generation"] == 2
    assert own.headers["etag"] == f'"{page_images.LAYOUT_ETAG_VERSION}-2-2-{sha256_hex(data)}"'


async def test_a_stored_layout_past_a_new_parses_page_bound_still_reads(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
) -> None:
    """Follow-up 362: new parses stop at 25 pages (`parse.MAX_PAGES`); a 30-page layout stored
    before then reads, through the route and through validate (`parse.STORED_MAX_PAGES`)."""
    from intake_api.validate import layout_of

    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    pages = [
        _page([{"text": f"TOTAL {n}.00", "bbox": [10, 10, 110, 30]}], page=n) for n in range(1, 31)
    ]
    data = await _layout(admin_sql, store_for, tenant, doc, pages)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        found = await client.get(f"/documents/{doc}/layout")
    assert found.status_code == 200, found.text
    served = found.json()["pages"]
    assert [p["page"] for p in served] == list(range(1, 31))
    assert served[29]["lines"][0]["text"] == "TOTAL 30.00"
    assert "TOTAL 30.00" in layout_of(data).visible


def test_validate_refuses_a_layout_past_the_stored_bound() -> None:
    """Negative: a page numbered 51 is past every bound, stored or new."""
    from intake_api.queue import PermanentError
    from intake_api.validate import layout_of

    data = json.dumps({"pages": [_page([], page=51)]}).encode()
    with pytest.raises(PermanentError):
        layout_of(data)


async def test_another_tenants_document_is_a_404_though_its_layout_is_stored(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
) -> None:
    """Negative: RLS shows the caller only its own rows."""
    mine, theirs = new_tenant(), new_tenant()
    _document(admin_sql, mine)
    their_doc = _document(admin_sql, theirs)
    secret = f"THEIR LINE {uuid4().hex}"
    await _layout(
        admin_sql, store_for, theirs, their_doc, [_page([{"text": secret, "bbox": [0, 0, 9, 9]}])]
    )
    async with client_for(api_settings(dev_tenant_id=mine)) as client:
        theirs_answer = await client.get(f"/documents/{their_doc}/layout")
        missing = await client.get(f"/documents/{uuid4()}/layout")
    async with client_for(api_settings(dev_tenant_id=theirs)) as client:
        own = await client.get(f"/documents/{their_doc}/layout")
    assert theirs_answer.status_code == 404
    assert secret not in theirs_answer.text
    assert missing.status_code == 404
    assert theirs_answer.json()["detail"] == missing.json()["detail"]
    assert own.status_code == 200 and secret in own.text


async def test_a_generation_without_a_layout_is_a_409(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
) -> None:
    """Negative: no parse at or below the generation (not run yet, or failed; a later
    generation's parse never counts), a parse that stored no layout, or a generation above the
    document's current one."""
    tenant = new_tenant()
    unparsed = _document(admin_sql, tenant)
    later_only = _document(admin_sql, tenant, generation=2)
    await _layout(admin_sql, store_for, tenant, later_only, [_page([])], generation=2)
    text_only = _document(admin_sql, tenant)
    parse_row(admin_sql, tenant, text_only)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        current = await client.get(f"/documents/{unparsed}/layout")
        earlier = await client.get(f"/documents/{later_only}/layout?generation=1")
        later = await client.get(f"/documents/{later_only}/layout?generation=7")
        no_layout = await client.get(f"/documents/{text_only}/layout")
        zero = await client.get(f"/documents/{later_only}/layout?generation=0")
    assert [r.status_code for r in (current, earlier, later, no_layout)] == [409] * 4
    assert current.json()["detail"] == "no layout stored for this generation"
    assert zero.status_code == 422


async def test_stored_bytes_that_are_not_the_parsers_layout_are_never_served(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
) -> None:
    tenant = new_tenant()
    secret = uuid4().hex
    answers = []
    for data in (
        f"<html>{secret}</html>".encode(),
        json.dumps({"pages": [_page([{"text": secret, "bbox": [0, 0]}])]}).encode(),
        json.dumps({"lines": [secret]}).encode(),
    ):
        doc = _document(admin_sql, tenant)
        await _layout(admin_sql, store_for, tenant, doc, data=data)
        async with client_for(api_settings(dev_tenant_id=tenant)) as client:
            answers.append(await client.get(f"/documents/{doc}/layout"))
    for response in answers:
        assert response.status_code == 502
        assert secret not in response.text
        assert response.json()["detail"] == "stored layout is unreadable"


async def test_bytes_that_dont_match_their_hash_are_refused(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
) -> None:
    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    secret = uuid4().hex
    data = json.dumps({"pages": [_page([{"text": secret, "bbox": [0, 0, 9, 9]}])]}).encode()
    digest = sha256_hex(b"other bytes " + data)  # the row's and key's hash: not the bytes'
    await store_for("parse_driver").put(ARTEFACTS, blob_key(tenant, digest), data, "x")
    _row(admin_sql, tenant, doc, digest, len(data))
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        response = await client.get(f"/documents/{doc}/layout")
    assert response.status_code == 502
    assert secret not in response.text


async def test_a_layout_over_the_bound_is_refused_unread(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    data = await _layout(
        admin_sql, store_for, tenant, doc, [_page([{"text": "x" * 200, "bbox": [0, 0, 9, 9]}])]
    )
    reads: list[str] = []
    real_stream = S3BlobStore.stream

    def counting_stream(self: S3BlobStore, bucket: str, key: str, **kwargs: Any) -> Any:
        reads.append(key)
        return real_stream(self, bucket, key, **kwargs)

    monkeypatch.setattr(S3BlobStore, "stream", counting_stream)
    monkeypatch.setattr(page_images, "MAX_LAYOUT_BYTES", len(data) - 1)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        response = await client.get(f"/documents/{doc}/layout")
    assert response.status_code == 502
    assert reads == []


async def test_a_row_naming_another_tenants_object_is_never_read(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Follow-up 141, negative: migration 0018's CHECK keeps such a row out of the database, so
    the query here reports another tenant's key for the caller's own row. The other tenant's
    layout is stored and matches its hash; the route refuses before any read."""
    mine, theirs = new_tenant(), new_tenant()
    doc = _document(admin_sql, mine)
    await _layout(admin_sql, store_for, mine, doc, [_page([])])
    secret = uuid4().hex
    theirs_data = json.dumps({"pages": [_page([{"text": secret, "bbox": [0, 0, 9, 9]}])]}).encode()
    their_key = blob_key(theirs, sha256_hex(theirs_data))
    await store_for("parse_driver").put(ARTEFACTS, their_key, theirs_data, "application/json")

    original = page_images._layout

    def naming_their_key(parsed: dict[str, Any]) -> Any:
        query = original(parsed)
        columns = [c for c in artefacts.c if c.name != "object_key"]
        return query.with_only_columns(*columns, literal(their_key).label("object_key"))

    reads: list[str] = []
    real_stream = S3BlobStore.stream

    def counting_stream(self: S3BlobStore, bucket: str, key: str, **kwargs: Any) -> Any:
        reads.append(key)
        return real_stream(self, bucket, key, **kwargs)

    monkeypatch.setattr(page_images, "_layout", naming_their_key)
    monkeypatch.setattr(S3BlobStore, "stream", counting_stream)
    async with client_for(api_settings(dev_tenant_id=mine)) as client:
        response = await client.get(f"/documents/{doc}/layout")
    assert response.status_code == 502
    assert secret not in response.text
    assert reads == []


async def test_a_matching_etag_is_a_304_without_reading_the_store(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wave 14 review: asking again for the same layout costs no store read or validation. The
    ETag names the generation, so the same bytes stored for a newer generation are a new answer
    (its `generation` differs), and another tenant's ETag never answers for its document."""
    tenant = new_tenant()
    doc = _document(admin_sql, tenant, generation=2)
    lines = [{"text": "TOTAL 4.50", "bbox": [10, 300, 110, 320]}]
    data = await _layout(admin_sql, store_for, tenant, doc, [_page(lines)], generation=1)
    await _layout(admin_sql, store_for, tenant, doc, data=data, generation=2)
    reads: list[str] = []
    real_stream = S3BlobStore.stream

    def counting_stream(self: S3BlobStore, bucket: str, key: str, **kwargs: Any) -> Any:
        reads.append(key)
        return real_stream(self, bucket, key, **kwargs)

    monkeypatch.setattr(S3BlobStore, "stream", counting_stream)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        first = await client.get(f"/documents/{doc}/layout")
        etag = first.headers["etag"]
        again = await client.get(f"/documents/{doc}/layout", headers={"If-None-Match": etag})
        listed = await client.get(
            f"/documents/{doc}/layout", headers={"If-None-Match": f'"other", {etag}'}
        )
        stale = await client.get(f"/documents/{doc}/layout", headers={"If-None-Match": '"x"'})
        older = await client.get(
            f"/documents/{doc}/layout?generation=1", headers={"If-None-Match": etag}
        )
    async with client_for(api_settings(dev_tenant_id=new_tenant())) as other:
        theirs = await other.get(f"/documents/{doc}/layout", headers={"If-None-Match": etag})
    assert first.status_code == 200 and first.json()["generation"] == 2
    assert first.headers["cache-control"] == "private, no-cache"
    assert etag == f'"{page_images.LAYOUT_ETAG_VERSION}-2-2-{sha256_hex(data)}"'
    assert (again.status_code, again.content) == (304, b"")
    assert again.headers["etag"] == etag
    assert listed.status_code == 304
    assert stale.status_code == 200 and stale.json() == first.json()
    assert older.status_code == 200 and older.json()["generation"] == 1
    assert older.headers["etag"] != etag
    assert theirs.status_code == 404
    assert len(reads) == 3  # first, stale and older; never the 304s
