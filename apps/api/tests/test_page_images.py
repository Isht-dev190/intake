"""Page images through the API (U4), against real Postgres and the object store: the listing and
the image of a page are read after the tenant check only, typed by the artefact's kind (never by
the request), cached privately, and a document of another tenant is the same 404 as one that
doesn't exist, although its image is in the store.

Every tenant, document, artefact row and object here is made by the test."""

import json
from collections.abc import Callable
from uuid import UUID, uuid4

import psycopg
import pytest

from intake_api.blobstore import ARTEFACTS, S3BlobStore, blob_key, sha256_hex
from intake_api.page_images import PNG_SIGNATURE
from tests.conftest import ClientFor, api_settings, parse_row

pytestmark = pytest.mark.anyio

NewTenant = Callable[[], UUID]
StoreFor = Callable[[str], S3BlobStore]


def _document(sql: psycopg.Connection, tenant: UUID, generation: int = 1) -> UUID:
    digest = uuid4().hex * 2
    row = sql.execute(
        "INSERT INTO documents (tenant_id, source, filename, content_type, size_bytes, sha256,"
        " object_key, position, generation) VALUES"
        " (%s, 'upload', 'r.png', 'image/png', 10, %s, %s, 'needs_review', %s) RETURNING id",
        (tenant, digest, f"{tenant}/{digest}", generation),
    ).fetchone()
    assert row is not None
    return UUID(str(row[0]))


async def _page(
    sql: psycopg.Connection,
    store_for: StoreFor,
    tenant: UUID,
    doc: UUID,
    page: int,
    *,
    data: bytes | None = None,
    generation: int = 1,
) -> bytes:
    """Stores a page image as parse would (object first, then the row, with the generation's
    parsed text) and returns its bytes."""
    data = PNG_SIGNATURE + uuid4().bytes if data is None else data
    digest = sha256_hex(data)
    key = blob_key(tenant, digest)
    await store_for("parse_driver").put(ARTEFACTS, key, data, "image/png")
    parse_row(sql, tenant, doc, generation)
    sql.execute(
        "INSERT INTO artefacts (tenant_id, document_id, generation, kind, producer, page,"
        " object_key, sha256, size_bytes, metadata)"
        " VALUES (%s, %s, %s, 'page_image', 'test-parser-1', %s, %s, %s, %s, %s)",
        (
            tenant,
            doc,
            generation,
            page,
            key,
            digest,
            len(data),
            json.dumps({"width": 595.0, "height": 842.0}),
        ),
    )
    return data


async def test_lists_and_serves_the_pages_of_the_current_generation(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
) -> None:
    tenant = new_tenant()
    doc = _document(admin_sql, tenant, generation=2)
    await _page(admin_sql, store_for, tenant, doc, 1, generation=1)  # an older generation's
    second = await _page(admin_sql, store_for, tenant, doc, 2, generation=2)
    first = await _page(admin_sql, store_for, tenant, doc, 1, generation=2)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        listing = await client.get(f"/documents/{doc}/pages")
        image = await client.get(f"/documents/{doc}/pages/1/image", headers={"accept": "text/html"})
        two = await client.get(f"/documents/{doc}/pages/2/image")
        old = await client.get(f"/documents/{doc}/pages?generation=1")
    assert listing.status_code == 200, listing.text
    assert listing.json() == {
        "document_id": str(doc),
        "generation": 2,
        "parse_generation": 2,
        "pages": [
            {"page": 1, "width": 595.0, "height": 842.0, "content_type": "image/png"},
            {"page": 2, "width": 595.0, "height": 842.0, "content_type": "image/png"},
        ],
    }
    assert image.status_code == 200
    assert image.content == first and two.content == second
    # The type is the artefact's, whatever the client asked for; cached by the browser only.
    assert image.headers["content-type"] == "image/png"
    assert image.headers["cache-control"] == "private, max-age=300"
    assert image.headers["x-content-type-options"] == "nosniff"
    assert image.headers["content-disposition"] == "inline"
    assert image.headers["etag"] == f'"{sha256_hex(first)}"'
    # A full reparse: each generation has its own parse, and each shows its own.
    assert [p["page"] for p in old.json()["pages"]] == [1]
    assert old.json()["generation"] == old.json()["parse_generation"] == 1


async def test_extract_again_shows_the_pages_of_the_parse_it_was_extracted_from(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
) -> None:
    """Follow-up 920: "extract again" (a reprocess from `parsed`) makes generation 2 without a
    parse of its own; extract read generation 1's (`stages.current_artefact`), so the review of
    generation 2 shows generation 1's pages, asked for by number or as the current generation.
    Such an image is revalidated every time; when generation 2's own parse lands (a full
    reparse still running, say) the same URLs show it, under a new ETag."""
    tenant = new_tenant()
    doc = _document(admin_sql, tenant, generation=2)
    first = await _page(admin_sql, store_for, tenant, doc, 1, generation=1)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        listing = await client.get(f"/documents/{doc}/pages?generation=2")
        current = await client.get(f"/documents/{doc}/pages")
        image = await client.get(f"/documents/{doc}/pages/1/image?generation=2")
        default = await client.get(f"/documents/{doc}/pages/1/image")
        etag = image.headers["etag"]
        again = await client.get(
            f"/documents/{doc}/pages/1/image?generation=2", headers={"if-none-match": etag}
        )
        own_generation = await client.get(f"/documents/{doc}/pages/1/image?generation=1")
        own = await _page(admin_sql, store_for, tenant, doc, 1, generation=2)
        relisted = await client.get(f"/documents/{doc}/pages?generation=2")
        revalidated = await client.get(
            f"/documents/{doc}/pages/1/image?generation=2", headers={"if-none-match": etag}
        )
    assert listing.status_code == 200, listing.text
    assert listing.json() == current.json()
    assert listing.json() == {
        "document_id": str(doc),
        "generation": 2,
        "parse_generation": 1,
        "pages": [{"page": 1, "width": 595.0, "height": 842.0, "content_type": "image/png"}],
    }
    assert image.status_code == 200 and image.content == first and default.content == first
    assert etag == f'"{sha256_hex(first)}"'
    assert image.headers["cache-control"] == "private, no-cache"
    assert default.headers["cache-control"] == "private, no-cache"
    assert again.status_code == 304
    assert again.headers["cache-control"] == "private, no-cache"
    # Generation 1's own URL is its own parse: cached as before.
    assert own_generation.headers["cache-control"] == "private, max-age=300"
    # Generation 2's own parse landed: its pages, a new ETag, cached as any own parse's.
    assert relisted.json()["parse_generation"] == 2
    assert revalidated.status_code == 200 and revalidated.content == own
    assert revalidated.headers["etag"] == f'"{sha256_hex(own)}"' != etag
    assert revalidated.headers["cache-control"] == "private, max-age=300"


async def test_a_generation_with_no_parse_at_or_below_it_has_no_pages(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
) -> None:
    """Negative: a later generation's parse is never shown for an earlier one, and a generation
    above the document's current one has no parse yet."""
    tenant = new_tenant()
    doc = _document(admin_sql, tenant, generation=2)
    await _page(admin_sql, store_for, tenant, doc, 1, generation=2)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        earlier = await client.get(f"/documents/{doc}/pages?generation=1")
        earlier_image = await client.get(f"/documents/{doc}/pages/1/image?generation=1")
        ahead = await client.get(f"/documents/{doc}/pages?generation=3")
        ahead_image = await client.get(f"/documents/{doc}/pages/1/image?generation=3")
    assert earlier.status_code == 200 and ahead.status_code == 200
    assert earlier.json()["pages"] == [] and earlier.json()["parse_generation"] is None
    assert ahead.json()["pages"] == [] and ahead.json()["parse_generation"] is None
    assert ahead.json()["generation"] == 3
    assert earlier_image.status_code == 404 and ahead_image.status_code == 404


async def test_another_tenants_extract_again_is_a_404(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
) -> None:
    """Negative: the earlier generation's parse is found in the caller's tenant session only."""
    mine, theirs = new_tenant(), new_tenant()
    their_doc = _document(admin_sql, theirs, generation=2)
    data = await _page(admin_sql, store_for, theirs, their_doc, 1, generation=1)
    async with client_for(api_settings(dev_tenant_id=mine)) as client:
        listing = await client.get(f"/documents/{their_doc}/pages?generation=2")
        image = await client.get(f"/documents/{their_doc}/pages/1/image?generation=2")
        default = await client.get(f"/documents/{their_doc}/pages/1/image")
        layout = await client.get(f"/documents/{their_doc}/layout?generation=2")
    assert [r.status_code for r in (listing, image, default, layout)] == [404] * 4
    assert data not in image.content and data not in default.content
    assert "etag" not in image.headers


async def test_a_matching_etag_is_answered_without_the_bytes(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
) -> None:
    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    data = await _page(admin_sql, store_for, tenant, doc, 1)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        response = await client.get(
            f"/documents/{doc}/pages/1/image",
            headers={"if-none-match": f'"{sha256_hex(data)}"'},
        )
    assert response.status_code == 304
    assert response.content == b""


async def test_another_tenants_document_is_a_404_though_its_image_is_stored(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
) -> None:
    mine, theirs = new_tenant(), new_tenant()
    _document(admin_sql, mine)
    their_doc = _document(admin_sql, theirs)
    data = await _page(admin_sql, store_for, theirs, their_doc, 1)
    async with client_for(api_settings(dev_tenant_id=mine)) as client:
        image = await client.get(f"/documents/{their_doc}/pages/1/image")
        listing = await client.get(f"/documents/{their_doc}/pages")
        missing = await client.get(f"/documents/{uuid4()}/pages/1/image")
    assert image.status_code == 404 and listing.status_code == 404
    assert data not in image.content
    # The same answer as a document that doesn't exist: nothing tells the two apart.
    assert missing.status_code == 404
    assert image.json()["detail"] == missing.json()["detail"]
    assert "etag" not in image.headers


async def test_a_page_without_an_image_and_a_bad_page_number_are_refused(
    client_for: ClientFor, new_tenant: NewTenant, admin_sql: psycopg.Connection
) -> None:
    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        listing = await client.get(f"/documents/{doc}/pages")
        none = await client.get(f"/documents/{doc}/pages/1/image")
        zero = await client.get(f"/documents/{doc}/pages/0/image")
        bad_generation = await client.get(f"/documents/{doc}/pages/1/image?generation=0")
    assert listing.json()["pages"] == []
    assert none.status_code == 404
    assert zero.status_code == 422 and bad_generation.status_code == 422


async def test_page_numbers_stop_at_the_stored_bound_not_a_new_parses(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
) -> None:
    """Follow-up 362: new parses stop at 25 pages, but the route's bound is the stored one
    (`parse.STORED_MAX_PAGES`, 50), so page 30 of a document parsed before then is served, not
    a 422. Page 50 is looked up (404: no image there); page 51 is refused unread (422)."""
    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    data = await _page(admin_sql, store_for, tenant, doc, 30)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        thirtieth = await client.get(f"/documents/{doc}/pages/30/image")
        last = await client.get(f"/documents/{doc}/pages/50/image")
        past = await client.get(f"/documents/{doc}/pages/51/image")
    assert thirtieth.status_code == 200 and thirtieth.content == data
    assert last.status_code == 404
    assert past.status_code == 422


async def test_stored_bytes_that_are_not_a_png_are_never_served(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
) -> None:
    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    html = f"<html><script>alert({uuid4().int})</script></html>".encode()
    await _page(admin_sql, store_for, tenant, doc, 1, data=html)
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        response = await client.get(f"/documents/{doc}/pages/1/image")
    assert response.status_code == 502
    assert b"<script>" not in response.content
    assert response.headers["content-type"] == "application/json"


async def test_another_producers_pages_and_layout_are_never_served(
    client_for: ClientFor,
    new_tenant: NewTenant,
    admin_sql: psycopg.Connection,
    store_for: StoreFor,
) -> None:
    """Negative (follow-up 920): the routes serve only the images and layout written by the
    producer of the generation's parsed text (`stages.same_parse`), never a second producer's
    rows in the same generation."""
    tenant = new_tenant()
    doc = _document(admin_sql, tenant)
    parse_row(admin_sql, tenant, doc)
    data = PNG_SIGNATURE + uuid4().bytes
    digest = sha256_hex(data)
    key = blob_key(tenant, digest)
    await store_for("parse_driver").put(ARTEFACTS, key, data, "image/png")
    for kind, page in (("page_image", 1), ("layout", None)):
        admin_sql.execute(
            "INSERT INTO artefacts (tenant_id, document_id, generation, kind, producer, page,"
            " object_key, sha256, size_bytes, metadata)"
            " VALUES (%s, %s, 1, %s, 'other-parser-9', %s, %s, %s, %s, '{}'::jsonb)",
            (tenant, doc, kind, page, key, digest, len(data)),
        )
    async with client_for(api_settings(dev_tenant_id=tenant)) as client:
        listing = await client.get(f"/documents/{doc}/pages")
        image = await client.get(f"/documents/{doc}/pages/1/image")
        layout = await client.get(f"/documents/{doc}/layout")
    assert listing.status_code == 200, listing.text
    assert listing.json()["pages"] == [] and listing.json()["parse_generation"] == 1
    assert image.status_code == 404
    assert layout.status_code == 409
