"""Upload and read documents through the API (1.2), against real Postgres and SeaweedFS."""

from collections.abc import Callable
from uuid import UUID, uuid4

import httpx
import pytest

from intake_api.blobstore import UPLOADS, S3BlobStore, blob_key, sha256_hex
from intake_api.uploads import clean_filename, sniff_content_type
from tests.conftest import TENANT_A, TENANT_B, ClientFor, api_settings, service_settings

PNG = b"\x89PNG\r\n\x1a\n"


def _png() -> bytes:
    return PNG + uuid4().bytes


async def _upload(
    client: httpx.AsyncClient, data: bytes, name: str = "r.png", ctype: str = "image/png"
) -> httpx.Response:
    return await client.post("/documents", files={"file": (name, data, ctype)})


async def _count(client: httpx.AsyncClient) -> int:
    return len((await client.get("/documents", params={"limit": 200})).json()["items"])


async def test_upload_stores_the_file_and_creates_a_received_document(
    client: httpx.AsyncClient, store_for: Callable[[str], S3BlobStore]
) -> None:
    data = _png()
    # The client's claimed type is ignored: the bytes say PNG.
    response = await _upload(client, data, name="../../tmp/receipt 1.png", ctype="application/pdf")
    assert response.status_code == 201, response.text
    body = response.json()
    assert response.headers["location"] == f"/documents/{body['id']}"
    assert body["filename"] == "receipt 1.png"
    assert body["content_type"] == "image/png"
    assert body["size_bytes"] == len(data)
    assert body["sha256"] == sha256_hex(data)
    assert (body["position"], body["stage_status"], body["generation"]) == ("received", "ok", 1)
    assert body["source"] == "upload"
    assert body["is_public_sample"] is False
    assert "object_key" not in body

    stored = await store_for("parse_driver").get(UPLOADS, blob_key(TENANT_A, body["sha256"]))
    assert stored == data
    fetched = await client.get(f"/documents/{body['id']}")
    assert fetched.status_code == 200
    assert fetched.json() == body


async def test_same_file_twice_is_two_documents_sharing_one_object(
    client: httpx.AsyncClient,
) -> None:
    data = _png()
    first, second = (await _upload(client, data)).json(), (await _upload(client, data)).json()
    assert first["id"] != second["id"]
    assert first["sha256"] == second["sha256"]


async def test_rejected_uploads_create_nothing(
    client_for: ClientFor, new_tenant: Callable[[], UUID]
) -> None:
    rejected = [
        (b"hello, not a receipt", 415),
        (b"MZ\x90\x00 an executable", 415),
        (b"<svg onload=alert(1)>", 415),
        (b"", 422),
    ]
    async with client_for(api_settings(dev_tenant_id=new_tenant())) as client:
        for data, status in rejected:
            response = await _upload(client, data, name="x.pdf", ctype="application/pdf")
            assert response.status_code == status, (data, response.text)
        assert await _count(client) == 0


async def test_upload_cap(client_for: ClientFor, new_tenant: Callable[[], UUID]) -> None:
    async with client_for(api_settings(dev_tenant_id=new_tenant(), upload_max_bytes=100)) as client:
        assert (await _upload(client, PNG + b"x" * 92)).status_code == 201  # exactly 100 bytes
        assert (await _upload(client, PNG + b"x" * 93)).status_code == 413
        # Far over the cap: refused from the header, before the body is parsed.
        huge = await client.post(
            "/documents",
            content=b"x",
            headers={
                "content-type": "multipart/form-data; boundary=b",
                "content-length": "9999999",
            },
        )
        assert huge.status_code == 413
        assert await _count(client) == 1


async def test_malformed_requests(client: httpx.AsyncClient) -> None:
    no_file = await client.post("/documents", files={"other": ("a.png", _png(), "image/png")})
    assert no_file.status_code == 422
    not_multipart = await client.post("/documents", content=_png())
    assert not_multipart.status_code == 415


async def test_object_store_down_means_503_and_no_document(
    client_for: ClientFor, new_tenant: Callable[[], UUID]
) -> None:
    tenant = new_tenant()
    down = api_settings(dev_tenant_id=tenant, s3_endpoint_url="http://127.0.0.1:1", s3_timeout_s=1)
    async with client_for(down) as client:
        response = await _upload(client, _png())
        assert response.status_code == 503
        assert "object store" in response.json()["detail"]
        assert await _count(client) == 0


async def test_database_down_means_503(client_for: ClientFor) -> None:
    down = api_settings(database_url="postgresql+psycopg://api@127.0.0.1:1/intake")
    async with client_for(down) as client:
        assert (await _upload(client, _png())).status_code == 503
        assert (await client.get("/documents")).status_code == 503


async def test_another_tenants_document_does_not_exist(
    client: httpx.AsyncClient, client_for: ClientFor
) -> None:
    doc = (await _upload(client, _png())).json()
    async with client_for(api_settings(dev_tenant_id=TENANT_B)) as other:
        assert (await other.get(f"/documents/{doc['id']}")).status_code == 404
        listed = (await other.get("/documents", params={"limit": 200})).json()["items"]
        assert doc["id"] not in {d["id"] for d in listed}
    assert (await client.get(f"/documents/{uuid4()}")).status_code == 404


async def test_dev_tenant_only_for_local_same_origin_callers(client_for: ClientFor) -> None:
    async with client_for(api_settings()) as client:
        # DNS rebinding: a page whose name now points at 127.0.0.1 sends its own Host.
        rebound = await client.get("/documents", headers={"host": "evil.example"})
        assert rebound.status_code == 400
        # Another site's form can POST here without a preflight, but the browser names it.
        cross = await _upload_with_headers(client, {"origin": "https://evil.example"})
        assert cross.status_code == 403
        same = await _upload_with_headers(client, {"origin": "http://localhost:3000"})
        assert same.status_code == 201
    async with client_for(api_settings(), client=("192.168.1.20", 40000)) as remote:
        assert (await remote.get("/documents")).status_code == 401


async def _upload_with_headers(
    client: httpx.AsyncClient, headers: dict[str, str]
) -> httpx.Response:
    files = {"file": ("r.png", _png(), "image/png")}
    return await client.post("/documents", files=files, headers=headers)


async def test_refusals_are_500_not_retry_later(
    client_for: ClientFor, new_tenant: Callable[[], UUID]
) -> None:
    # Keys that can't write uploads (a configuration bug): no row, and not a 503.
    tenant = new_tenant()
    wrong_keys = service_settings("extract", dev_tenant_id=tenant)
    async with client_for(wrong_keys) as client:
        response = await _upload(client, _png())
        assert response.status_code == 500, response.text
        assert await _count(client) == 0
    # A tenant with no row (setup not run): the insert is refused, also a 500.
    async with client_for(api_settings(dev_tenant_id=uuid4())) as client:
        assert (await _upload(client, _png())).status_code == 500


async def test_no_tenant_configured_is_401(client_for: ClientFor) -> None:
    async with client_for(api_settings(dev_tenant_id=None)) as client:
        assert (await client.get("/documents")).status_code == 401
        assert (await _upload(client, _png())).status_code == 401


async def test_inbox_pages_newest_first_without_gaps(
    client_for: ClientFor, new_tenant: Callable[[], UUID]
) -> None:
    async with client_for(api_settings(dev_tenant_id=new_tenant())) as client:
        ids = [(await _upload(client, _png())).json()["id"] for _ in range(5)]
        seen: list[str] = []
        cursor = None
        while True:
            params: dict[str, str | int] = {"limit": 2}
            if cursor:
                params["before"] = cursor
            page = (await client.get("/documents", params=params)).json()
            seen += [d["id"] for d in page["items"]]
            cursor = page["next_before"]
            if cursor is None:
                break
        assert seen == ids[::-1]
        assert (await client.get("/documents", params={"before": "nonsense"})).status_code == 422


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("receipt.pdf", "receipt.pdf"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\x\\scan.jpg", "scan.jpg"),
        ("evil\n\r\u202egnp.exe", "evilgnp.exe"),
        ("", "upload"),
        (None, "upload"),
        ("...", "upload"),
        ("a" * 500, "a" * 200),
    ],
)
def test_clean_filename(raw: str | None, clean: str) -> None:
    assert clean_filename(raw) == clean


@pytest.mark.parametrize(
    ("head", "ctype"),
    [
        (b"%PDF-1.7", "application/pdf"),
        (PNG, "image/png"),
        (b"\xff\xd8\xff\xe0", "image/jpeg"),
        (b"II*\x00", "image/tiff"),
        (b"MM\x00*", "image/tiff"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp"),
        (b"RIFF\x00\x00\x00\x00WAVE", None),
        (b"<svg xmlns=", None),
        (b"PK\x03\x04", None),
    ],
)
def test_sniff_content_type(head: bytes, ctype: str | None) -> None:
    assert sniff_content_type(head) == ctype


async def test_retry_and_reprocess_count_against_the_write_limit(
    client_for: ClientFor, new_tenant: Callable[[], UUID]
) -> None:
    """Each one queues a parse or an extract, as an upload does: a caller over its write limit
    gets a 429 from them too, and they share the upload's counter (an unknown document still
    counts, as a refused upload does)."""
    tenant = new_tenant()
    # The lowest caller limit the settings take (0 or at least 10, follow-up 281).
    settings = api_settings(
        dev_tenant_id=tenant, rate_limit_caller_writes=10, rate_limit_tenant_writes=0
    )
    reprocess = {"from_position": "received", "generation": 1}
    async with client_for(settings) as client:
        for _ in range(5):
            assert (
                await client.post(f"/documents/{uuid4()}/reprocess", json=reprocess)
            ).status_code == 404
            assert (
                await client.post(f"/documents/{uuid4()}/retry", json={"generation": 1})
            ).status_code == 404
        for path, body in (("reprocess", reprocess), ("retry", {"generation": 1})):
            refused = await client.post(f"/documents/{uuid4()}/{path}", json=body)
            assert refused.status_code == 429, refused.text
            assert "retry-after" in refused.headers
        assert (await _upload(client, _png())).status_code == 429  # the same counter
        assert (await client.get("/documents")).status_code == 200  # reads are not limited
