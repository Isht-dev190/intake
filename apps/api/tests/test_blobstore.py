"""The object store against real SeaweedFS with each service's own keys (ADR 0013)."""

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from botocore.exceptions import ClientError

from intake_api.blobstore import (
    ARTEFACTS,
    PING_KEY,
    UPLOADS,
    BlobAccessDeniedError,
    BlobCorruptError,
    BlobNotFoundError,
    BlobStoreError,
    BlobUnavailableError,
    S3BlobStore,
    blob_key,
    open_s3,
    sha256_hex,
)
from tests.conftest import service_settings

StoreFor = Callable[[str], S3BlobStore]
_COMPOSE = Path(__file__).resolve().parents[3] / "compose.yaml"
SEAWEEDFS_IMAGE = next(
    line.split("image:", 1)[1].strip()
    for line in _COMPOSE.read_text(encoding="utf-8").splitlines()
    if "chrislusf/seaweedfs" in line
)


def _blob() -> tuple[bytes, str]:
    data = b"blob " + uuid4().bytes
    return data, blob_key(uuid4(), sha256_hex(data))


async def test_each_service_reaches_only_its_buckets(store_for: StoreFor) -> None:
    data, key = _blob()
    await store_for("api").put(UPLOADS, key, data, "application/pdf")
    await store_for("importer").put(UPLOADS, key, data, "application/pdf")
    await store_for("parse_driver").put(ARTEFACTS, key, data, "image/png")
    assert await store_for("parse_driver").get(UPLOADS, key) == data
    assert await store_for("extract").get(ARTEFACTS, key) == data
    assert await store_for("validate").get(ARTEFACTS, key) == data

    denied = [
        store_for("api").get(UPLOADS, key),
        store_for("api").put(ARTEFACTS, key, data, "image/png"),
        store_for("parse_driver").put(UPLOADS, key, data, "application/pdf"),
        store_for("extract").get(UPLOADS, key),
        store_for("extract").put(ARTEFACTS, key, data, "image/png"),
        store_for("validate").get(UPLOADS, key),
        store_for("validate").put(ARTEFACTS, key, data, "image/png"),
        # The importer stores what it imports and reads nothing (ADR 0017, devsetup).
        store_for("importer").get(UPLOADS, key),
        store_for("importer").get(ARTEFACTS, key),
        store_for("importer").put(ARTEFACTS, key, data, "image/png"),
    ]
    for call in denied:
        with pytest.raises(BlobAccessDeniedError):
            await call


async def test_listing_creating_buckets_and_anonymous_calls_are_refused(
    store_for: StoreFor,
) -> None:
    for service in ("api", "parse_driver", "extract", "validate", "importer"):
        client = store_for(service)._client
        for bucket in (UPLOADS, ARTEFACTS):
            with pytest.raises(ClientError, match="AccessDenied"):
                await client.list_objects_v2(Bucket=bucket, MaxKeys=1)
        with pytest.raises(ClientError, match="AccessDenied"):
            await client.create_bucket(Bucket=f"x{uuid4().hex[:12]}")
    with pytest.raises(ClientError, match="AccessDenied"):
        await store_for("parse_driver")._client.delete_object(Bucket=UPLOADS, Key="k")
    data, key = _blob()
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8333", timeout=5) as anon:
        for method, path in (
            ("PUT", f"/uploads/{key}"),
            ("DELETE", f"/uploads/{key}"),
            ("GET", "/uploads?list-type=2"),
            ("GET", "/"),
        ):
            response = await anon.request(method, path, content=data if method == "PUT" else None)
            assert response.status_code == 403, (method, path)


async def test_replaced_upload_is_caught_on_read(store_for: StoreFor) -> None:
    data, key = _blob()
    await store_for("api").put(UPLOADS, key, data, "image/png")
    # The API key's put-only policy (`s3:PutObject`, follow-up 14) still allows an overwrite:
    # S3 has no create-only right short of object lock. The content-hash key makes it
    # detectable.
    await store_for("api").put(UPLOADS, key, b"different bytes", "image/png")
    with pytest.raises(BlobCorruptError):
        await store_for("parse_driver").get(UPLOADS, key)


async def test_api_cannot_delete_uploads(store_for: StoreFor) -> None:
    """Follow-up 14: the API's `uploads` right is an IAM policy allowing `s3:PutObject` only
    (`devsetup.S3_POLICIES`), not SeaweedFS's `Write` action, which includes delete. Needs the
    identity file `intake-dev credentials` writes since then (restart `objects` and `s3`)."""
    data, key = _blob()
    await store_for("api").put(UPLOADS, key, data, "image/png")
    with pytest.raises(ClientError, match="AccessDenied"):
        await store_for("api")._client.delete_object(Bucket=UPLOADS, Key=key)
    # The object is still there for the parser, and the API still reads artefacts.
    assert await store_for("parse_driver").get(UPLOADS, key) == data
    await store_for("api").ping(ARTEFACTS)


def test_internal_ports_are_closed_to_other_containers() -> None:
    """Only the keyed S3 port answers a Compose peer; the filer, master, volume and admin ports
    (which take no keys) are bound to loopback inside the store's own namespace."""
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("docker CLI not available")
    ports = "8333 8888 18888 9333 19333 9340 19340 12535 23646 18334"
    script = f"for p in {ports}; do if nc -z -w 2 objects $p; then echo open $p; fi; done"
    result = subprocess.run(  # noqa: S603 (fixed arguments; the image comes from compose.yaml)
        [
            docker,
            "run",
            "--rm",
            "--network",
            "intake_default",
            "--entrypoint",
            "sh",
            SEAWEEDFS_IMAGE,
            "-c",
            script,
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    assert result.stdout.split() == ["open", "8333"]


async def test_exists_and_missing(store_for: StoreFor) -> None:
    data, key = _blob()
    reader = store_for("parse_driver")
    assert not await reader.exists(UPLOADS, key)
    with pytest.raises(BlobNotFoundError):
        await reader.get(UPLOADS, key)
    await store_for("api").put(UPLOADS, key, data, "application/pdf")
    assert await reader.exists(UPLOADS, key)


async def test_read_detects_content_that_does_not_match_its_key(store_for: StoreFor) -> None:
    data, _ = _blob()
    wrong_key = blob_key(uuid4(), sha256_hex(b"something else"))
    await store_for("parse_driver").put(ARTEFACTS, wrong_key, data, "image/png")
    with pytest.raises(BlobCorruptError):
        await store_for("extract").get(ARTEFACTS, wrong_key)


async def test_presigned_url_is_the_only_way_in_without_keys(store_for: StoreFor) -> None:
    data, key = _blob()
    await store_for("parse_driver").put(ARTEFACTS, key, data, "image/png")
    url = await store_for("api").presign(ARTEFACTS, key, 60)
    tampered = url.replace("X-Amz-Signature=", "X-Amz-Signature=0")
    anonymous = url.split("?", 1)[0]
    # The API can sign anything, but the store refuses a URL for a bucket it can't read.
    not_readable = await store_for("api").presign(UPLOADS, key, 60)
    async with httpx.AsyncClient(timeout=5) as http:
        response = await http.get(url)
        assert response.status_code == 200
        assert response.content == data
        for refused in (tampered, anonymous, not_readable):
            assert (await http.get(refused)).status_code == 403


async def test_unreachable_store_fails_fast_with_a_retryable_error() -> None:
    settings = service_settings("api", s3_endpoint_url="http://127.0.0.1:1", s3_timeout_s=1.0)
    data, key = _blob()
    async with open_s3(settings) as store:
        with pytest.raises(BlobUnavailableError):
            await store.put(UPLOADS, key, data, "application/pdf")
        with pytest.raises(BlobUnavailableError):
            await store.ping(ARTEFACTS)


async def test_errors_that_retrying_cannot_fix_are_not_unavailable(store_for: StoreFor) -> None:
    data, key = _blob()
    for call in (
        store_for("extract").put(ARTEFACTS, key, data, "image/png"),  # denied
        store_for("parse_driver").get(UPLOADS, key),  # missing
        store_for("api").ping("no-such-bucket"),
    ):
        with pytest.raises(BlobStoreError) as info:
            await call
        assert not isinstance(info.value, BlobUnavailableError)


def test_keys_are_tenant_prefixed_content_hashes() -> None:
    tenant = uuid4()
    digest = sha256_hex(b"x")
    assert blob_key(tenant, digest) == f"{tenant}/{digest}"
    for bad in ("../" + digest[3:], digest.upper(), digest[:-1]):
        with pytest.raises(ValueError):
            blob_key(tenant, bad)


async def test_the_ping_reads_no_body_and_warns_if_the_probe_key_exists(
    store_for: StoreFor, caplog: pytest.LogCaptureFixture
) -> None:
    """Review L4: the readiness probe's key is never a document's (`{tenant}/{sha256}`). If an
    object sits there anyway, the ping still answers (it asks for one byte and closes the body
    unread) and says so at WARNING; with none there, it is silent."""
    with caplog.at_level("WARNING", logger="intake_api.blobstore"):
        await store_for("api").ping(ARTEFACTS)
    assert "probe key" not in caplog.text
    await store_for("parse_driver").put(ARTEFACTS, PING_KEY, b"x" * 4096, "image/png")
    try:
        with caplog.at_level("WARNING", logger="intake_api.blobstore"):
            await store_for("api").ping(ARTEFACTS)
        assert "an object exists under the probe key in artefacts" in caplog.text
    finally:
        async with open_s3(service_settings("maintenance")) as sweeper:  # list and delete
            await sweeper._client.delete_object(Bucket=ARTEFACTS, Key=PING_KEY)
