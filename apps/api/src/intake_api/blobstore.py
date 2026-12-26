"""Object storage behind a small interface (ADR 0013).

Keys are `{tenant_id}/{sha256}`: content-addressed within a tenant, so identical uploads
deduplicate inside one tenant only, and a read can check the bytes against the key's hash.
"""

import hashlib
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Final, Protocol
from uuid import UUID

from aiobotocore.config import AioConfig
from aiobotocore.session import get_session
from botocore.exceptions import BotoCoreError, ClientError

from intake_api.settings import Settings

if TYPE_CHECKING:
    # Type stubs only, a dev dependency: never imported at run time.
    from types_aiobotocore_s3 import S3Client

log = logging.getLogger(__name__)

UPLOADS: Final = "uploads"
ARTEFACTS: Final = "artefacts"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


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
            await self._client.put_object(
                Bucket=bucket, Key=key, Body=data, ContentType=content_type
            )
        except (BotoCoreError, ClientError, OSError) as exc:
            raise _translate(exc, bucket, "put") from exc

    async def get(self, bucket: str, key: str) -> bytes:
        try:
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

    async def exists(self, bucket: str, key: str) -> bool:
        try:
            await self._client.head_object(Bucket=bucket, Key=key)
        except (BotoCoreError, ClientError, OSError) as exc:
            error = _translate(exc, bucket, "head")
            if isinstance(error, BlobNotFoundError):
                return False
            raise error from exc
        return True

    async def ping(self, bucket: str) -> None:
        """The store answers, the bucket exists and these keys may read it."""
        try:
            await self._client.head_bucket(Bucket=bucket)
        except (BotoCoreError, ClientError, OSError) as exc:
            raise _translate(exc, bucket, "head bucket") from exc

    async def presign(self, bucket: str, key: str, expires_s: int) -> str:
        # Signing is local (no request is made), so it succeeds even if the store is down.
        return await self._client.generate_presigned_url(
            "get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=expires_s
        )


@asynccontextmanager
async def open_s3(settings: Settings) -> AsyncIterator[S3BlobStore]:
    """An S3 client for the life of a process. Fails on first use, not here, if the store is
    down, so startup never blocks on it."""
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
        yield S3BlobStore(client)
