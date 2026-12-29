"""Object storage behind a small interface (ADR 0013).

Keys are `{tenant_id}/{sha256}`: content-addressed within a tenant, so identical uploads
deduplicate inside one tenant only, and a read can check the bytes against the key's hash.
`get` reads an object whole; `stream` hands it on in chunks and holds the last one back until
the hash is checked, so a reader that relays the chunks never relays all of a corrupt object
(follow-up 301).

`S3ObjectInventory` is the orphan sweep's view of a bucket (`maintenance.ObjectInventory`; ADR
0013 amendment of 2026-12-27): list in key order, look at one key again, delete. It is opened
with the maintenance service's keys only, which may list and delete but never read an object.

Each `S3BlobStore` call is a child span while tracing is on (`observability.store_span`, follow-up
234): named after the operation and bucket, never the key (it holds the tenant ID and the hash).
"""

import hashlib
import logging
import re
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Final, Protocol
from uuid import UUID

from aiobotocore.config import AioConfig
from aiobotocore.session import get_session
from botocore.exceptions import BotoCoreError, ClientError

from intake_api import observability
from intake_api.settings import Settings

if TYPE_CHECKING:
    # Type stubs only, a dev dependency: never imported at run time.
    from types_aiobotocore_s3 import S3Client

log = logging.getLogger(__name__)

UPLOADS: Final = "uploads"
ARTEFACTS: Final = "artefacts"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
# The key `ping` reads: not `{tenant}/{sha256}`, so no object is ever stored under it.
PING_KEY: Final = "intake-readiness-probe"
# The chunk `stream` reads at a time (a first value): a streamed read holds at most two chunks
# (the one read and the one held back).
STREAM_CHUNK_BYTES: Final = 64 * 1024


class BlobStoreError(Exception):
    """An object-store call failed. Only BlobUnavailableError is worth retrying."""


class BlobUnavailableError(BlobStoreError):
    """The store could not be reached, timed out or answered 5xx. Transient: retry later."""


class BlobNotFoundError(BlobStoreError):
    pass


class BlobAccessDeniedError(BlobStoreError):
    """This service's keys don't allow the call. Permanent: a configuration bug."""


class BlobCorruptError(BlobStoreError):
    """The stored bytes don't match the hash in their key. Permanent."""


class BlobTooLargeError(BlobStoreError):
    """The object is larger than the reader's bound. Permanent."""


def blob_key(tenant_id: UUID, sha256: str) -> str:
    if not _SHA256.fullmatch(sha256):
        raise ValueError("sha256 must be 64 lowercase hex characters")
    return f"{UUID(str(tenant_id))}/{sha256}"


def key_matches(object_key: str, tenant_id: UUID, sha256: str) -> bool:
    """Whether a row's object key is the one its tenant and hash name (`blob_key`). Readers check
    it before reading (follow-up 141), a second layer behind migration 0018's CHECK: a row naming
    another tenant's object is never read, even if that object's bytes would match the hash."""
    try:
        return object_key == blob_key(tenant_id, sha256)
    except ValueError:  # not a sha256: no key matches it
        return False


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class BlobStore(Protocol):
    async def put(self, bucket: str, key: str, data: bytes, content_type: str) -> None: ...

    async def get(self, bucket: str, key: str) -> bytes: ...

    def stream(
        self, bucket: str, key: str, *, max_bytes: int, chunk_bytes: int = STREAM_CHUNK_BYTES
    ) -> AsyncGenerator[bytes, None]: ...

    async def exists(self, bucket: str, key: str) -> bool: ...

    async def presign(self, bucket: str, key: str, expires_s: int) -> str: ...

    async def ping(self, bucket: str) -> None: ...


_UNAVAILABLE_CODES = frozenset(
    {"SlowDown", "ServiceUnavailable", "InternalError", "RequestTimeout", "503", "500"}
)


def _translate(exc: Exception, bucket: str, op: str) -> BlobStoreError:
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", ""))
        status = int(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) or 0)
        if code in {"404", "NoSuchKey", "NotFound"}:
            return BlobNotFoundError(f"{op} {bucket}: not found")
        if code in {"403", "AccessDenied", "SignatureDoesNotMatch", "InvalidAccessKeyId"}:
            return BlobAccessDeniedError(f"{op} {bucket}: {code}")
        if code in _UNAVAILABLE_CODES or status >= 500:
            return BlobUnavailableError(f"{op} {bucket}: {code or status}")
        # Anything else (NoSuchBucket, InvalidRequest, ...) is a request or setup problem.
        return BlobStoreError(f"{op} {bucket}: {code or 'error'}")
    # Connection refused, DNS, connect or read timeouts.
    return BlobUnavailableError(f"{op} {bucket}: {type(exc).__name__}")


class S3BlobStore:
    def __init__(self, client: "S3Client") -> None:
        self._client = client

    async def put(self, bucket: str, key: str, data: bytes, content_type: str) -> None:
        try:
            with observability.store_span("put", bucket):
                await self._client.put_object(
                    Bucket=bucket, Key=key, Body=data, ContentType=content_type
                )
        except (BotoCoreError, ClientError, OSError) as exc:
            raise _translate(exc, bucket, "put") from exc

    async def get(self, bucket: str, key: str) -> bytes:
        try:
            with observability.store_span("get", bucket):
                response = await self._client.get_object(Bucket=bucket, Key=key)
                async with response["Body"] as body:
                    data = await body.read()
        except (BotoCoreError, ClientError, OSError) as exc:
            raise _translate(exc, bucket, "get") from exc
        expected = key.rsplit("/", 1)[-1]
        if _SHA256.fullmatch(expected) and sha256_hex(data) != expected:
            log.error("blob hash mismatch", extra={"bucket": bucket, "key": key})
            raise BlobCorruptError(f"get {bucket}: content does not match its key")
        return data

    async def stream(
        self, bucket: str, key: str, *, max_bytes: int, chunk_bytes: int = STREAM_CHUNK_BYTES
    ) -> AsyncGenerator[bytes, None]:
        """The object's bytes in chunks of at most `chunk_bytes`, read from the store as they
        are consumed. Each chunk is handed on only once the next has been read, and the last
        only after the whole object matched its key's hash: bytes that don't match end the
        stream with `BlobCorruptError` before their last chunk, so a consumer never receives all
        of a corrupt object. More than `max_bytes` ends it with `BlobTooLargeError`. Errors the
        store answers before any byte (not found, unavailable) come with the first chunk."""
        expected = key.rsplit("/", 1)[-1]
        digest = hashlib.sha256()
        total = 0
        held: bytes | None = None
        try:
            # The span covers opening the read only (the time to the first byte): a span held
            # across this generator's yields would leak into its consumer's context.
            with observability.store_span("stream", bucket):
                response = await self._client.get_object(Bucket=bucket, Key=key)
            async with response["Body"] as body:
                while chunk := await body.read(chunk_bytes):
                    total += len(chunk)
                    if total > max_bytes:
                        log.error("blob larger than its reader allows", extra={"bucket": bucket})
                        raise BlobTooLargeError(f"get {bucket}: larger than {max_bytes} bytes")
                    digest.update(chunk)
                    if held is not None:
                        yield held
                    held = chunk
        except (BotoCoreError, ClientError, OSError) as exc:
            raise _translate(exc, bucket, "get") from exc
        if _SHA256.fullmatch(expected) and digest.hexdigest() != expected:
            log.error("blob hash mismatch", extra={"bucket": bucket, "key": key})
            raise BlobCorruptError(f"get {bucket}: content does not match its key")
        if held is not None:
            yield held

    async def exists(self, bucket: str, key: str) -> bool:
        try:
            with observability.store_span("head", bucket):
                await self._client.head_object(Bucket=bucket, Key=key)
        except (BotoCoreError, ClientError, OSError) as exc:
            error = _translate(exc, bucket, "head")
            if isinstance(error, BlobNotFoundError):
                return False
            raise error from exc
        return True

    async def ping(self, bucket: str) -> None:
        """The store answers, the bucket exists and these keys may read it: a GET of a key no
        object has (`PING_KEY`), answered `NoSuchKey`. A missing bucket answers `NoSuchBucket`
        and keys that may not read it `AccessDenied` (both errors that retrying can't fix).
        Not HeadBucket (follow-up 14): under the IAM policy the API's keys now have, SeaweedFS
        4.59 allows HeadBucket only with `s3:ListBucket`, which the API is not given, and a
        HEAD's bare 404 can't tell a missing bucket from a missing key.

        SeaweedFS-specific (ADR 0013 outcome note of 2026-12-30): AWS S3 answers a GET of a
        missing key with 403, not `NoSuchKey`, to keys without `s3:ListBucket`, so on AWS this
        probe would report refused keys. If an object exists under the probe key, it asks for
        one byte and closes the body unread (nothing of it is read into memory), and says so
        at WARNING: someone stored it, and the probe no longer proves the bucket's existence
        the same way."""
        try:
            with observability.store_span("get", bucket):
                response = await self._client.get_object(
                    Bucket=bucket, Key=PING_KEY, Range="bytes=0-0"
                )
                response["Body"].close()
        except ClientError as exc:
            if str(exc.response.get("Error", {}).get("Code", "")) == "NoSuchKey":
                return
            raise _translate(exc, bucket, "ping") from exc
        except (BotoCoreError, OSError) as exc:
            raise _translate(exc, bucket, "ping") from exc
        log.warning("object store ping: an object exists under the probe key in %s", bucket)

    async def presign(self, bucket: str, key: str, expires_s: int) -> str:
        # Signing is local (no request is made), so it succeeds even if the store is down.
        return await self._client.generate_presigned_url(
            "get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=expires_s
        )


@dataclass(frozen=True)
class StoredObject:
    key: str
    last_modified: datetime


class S3ObjectInventory:
    """A bucket's listing for the orphan sweep. Listing is all it reads: `last_modified` lists
    the one key again instead of a HEAD, so the keys need `List` and `Write` (delete) only."""

    MAX_KEYS: Final = 1000  # S3's page size cap for ListObjectsV2

    def __init__(self, client: "S3Client") -> None:
        self._client = client

    async def list_objects(
        self, bucket: str, *, start_after: str | None, limit: int
    ) -> Sequence[StoredObject]:
        """Up to `limit` objects after `start_after`, in key order (S3 lists in UTF-8 binary
        order), page by page."""
        found: list[StoredObject] = []
        token: str | None = None
        while len(found) < limit:
            params: dict[str, object] = {
                "Bucket": bucket,
                "MaxKeys": min(self.MAX_KEYS, limit - len(found)),
            }
            if token is not None:
                params["ContinuationToken"] = token
            elif start_after is not None:
                params["StartAfter"] = start_after
            try:
                page = await self._client.list_objects_v2(**params)  # type: ignore[arg-type]
            except (BotoCoreError, ClientError, OSError) as exc:
                raise _translate(exc, bucket, "list") from exc
            found += [
                StoredObject(item["Key"], item["LastModified"]) for item in page.get("Contents", [])
            ]
            token = page.get("NextContinuationToken")
            if not page.get("IsTruncated") or token is None:
                break
        return found[:limit]

    async def last_modified(self, bucket: str, key: str) -> datetime | None:
        """When `key` was last written, or None if it is gone."""
        try:
            page = await self._client.list_objects_v2(Bucket=bucket, Prefix=key, MaxKeys=1)
        except (BotoCoreError, ClientError, OSError) as exc:
            raise _translate(exc, bucket, "list") from exc
        for item in page.get("Contents", []):
            if item["Key"] == key:
                return item["LastModified"]
        return None

    async def delete(self, bucket: str, key: str) -> None:
        """Delete `key`; a missing key is no error (S3's DeleteObject is idempotent)."""
        try:
            await self._client.delete_object(Bucket=bucket, Key=key)
        except (BotoCoreError, ClientError, OSError) as exc:
            raise _translate(exc, bucket, "delete") from exc


@asynccontextmanager
async def open_inventory(settings: Settings) -> AsyncIterator[S3ObjectInventory]:
    """The orphan sweep's inventory, with these settings' keys (the maintenance service's)."""
    async with _s3_client(settings) as client:
        yield S3ObjectInventory(client)


@asynccontextmanager
async def open_s3(settings: Settings) -> AsyncIterator[S3BlobStore]:
    """An S3 client for the life of a process. Fails on first use, not here, if the store is
    down, so startup never blocks on it."""
    async with _s3_client(settings) as client:
        yield S3BlobStore(client)


@asynccontextmanager
async def _s3_client(settings: Settings) -> AsyncIterator["S3Client"]:
    if settings.s3_access_key_id is None or settings.s3_secret_access_key is None:
        raise RuntimeError(
            "object-store credentials are missing: run `uv run intake-dev credentials`"
            " or set INTAKE_S3_ACCESS_KEY_ID and INTAKE_S3_SECRET_ACCESS_KEY"
        )
    config = AioConfig(
        connect_timeout=settings.s3_timeout_s,
        read_timeout=settings.s3_timeout_s,
        # One retry layer only, the queue's (ADR 0015): the SDK's own retries are off.
        retries={"max_attempts": 1, "mode": "standard"},
        s3={"addressing_style": "path"},
        signature_version="s3v4",
        # Checksums only where S3 requires them: S3-compatible servers vary in support for the
        # newer default checksums. Integrity is checked on read against the key's hash instead.
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
    )
    session = get_session()
    async with session.create_client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        region_name=settings.s3_region,
        aws_access_key_id=settings.s3_access_key_id.get_secret_value(),
        aws_secret_access_key=settings.s3_secret_access_key.get_secret_value(),
        config=config,
    ) as client:
        yield client
