"""The dataset importer (ADR 0017): loads public dataset files (CORD) into the `public-samples`
tenant as the `importer` role.

- It connects with its own database login and object-store keys (`load_settings("importer")`;
  ADR 0013: `Write:uploads` only) and always acts for `public-samples`: there is no tenant
  argument. The database enforces the rest: only `importer` may create documents in that
  tenant (a restrictive INSERT policy), and `is_public_sample` is a generated column, true
  exactly for that tenant, so the provider data guard (ADR 0004) sees these documents as
  public without anyone writing the flag.
- Each file becomes a document with `source = 'dataset'` and its parse job, in one
  transaction, as an upload does (`intake_api.documents.upload`).
- Imports deduplicate by content: the same bytes imported again return the existing document
  and enqueue nothing. A transaction-scoped advisory lock on the hash makes the check and the
  insert one step for concurrent imports of the same file.
- The dataset label (for example `cord-v2@<revision>`) is stored in `documents.source_label`
  (migration 0016; follow-up 62) and logged. A label that doesn't match `LABEL_PATTERN` refuses
  the import before anything is stored. A re-import keeps the first import's label.
- A dead stage gets the operator retry the API gives other tenants (`retry_dead`; follow-up
  63): the API can't act for `public-samples` and `importer` can't update documents, so it
  calls `intake_retry_public_sample` (migration 0016), which clears the dead stage and enqueues
  it in one transaction.

CLI: `uv run intake-import [--label cord-v2@<revision>] <files...>`, or
`uv run intake-import --retry <document-id>` to run a dead document's stage again.
"""

import argparse
import asyncio
import logging
import re
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from uuid import UUID

from sqlalchemy import func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api import logs
from intake_api.blobstore import UPLOADS, BlobStore, blob_key, open_s3, sha256_hex
from intake_api.db import create_engine
from intake_api.queue import enqueue
from intake_api.schema import documents
from intake_api.settings import Settings, load_settings
from intake_api.tenancy import PUBLIC_SAMPLES_TENANT_ID, session_factory, tenant_session
from intake_api.uploads import ACCEPTED_TYPES, clean_filename, sniff_content_type

log = logging.getLogger(__name__)

SERVICE: Final = "importer"
SOURCE: Final = "dataset"
_LOCK_KEY: Final = "intake-import:"
# The same rule as the column's CHECK (migration 0016): a short, printable name and revision.
LABEL_PATTERN: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@/+-]{0,127}")


class ImportRefusedError(Exception):
    """The file can't be imported (empty, too large or not an accepted type). Nothing stored."""


@dataclass(frozen=True)
class Imported:
    document_id: UUID
    sha256: str
    generation: int
    created: bool  # False: these bytes were already imported; nothing new was stored or queued


@dataclass(frozen=True)
class DocumentState:
    position: str
    stage_status: str
    generation: int
    is_public_sample: bool


async def _existing(session: AsyncSession, sha256: str) -> Imported | None:
    row = (
        await session.execute(
            select(documents.c.id, documents.c.generation)
            .where(documents.c.sha256 == sha256)
            .order_by(documents.c.created_at, documents.c.id)
            .limit(1)
        )
    ).one_or_none()
    return None if row is None else Imported(row.id, sha256, row.generation, created=False)


async def import_file(
    sessions: async_sessionmaker[AsyncSession],
    store: BlobStore,
    data: bytes,
    filename: str,
    *,
    max_bytes: int,
    label: str | None = None,
) -> Imported:
    """Import one file into `public-samples`, or return the document that already holds it."""
    if label is not None and not LABEL_PATTERN.fullmatch(label):
        raise ImportRefusedError("dataset label must match " + LABEL_PATTERN.pattern)
    if not data:
        raise ImportRefusedError("file is empty")
    if len(data) > max_bytes:
        raise ImportRefusedError(f"file is larger than the {max_bytes}-byte cap")
    content_type = sniff_content_type(data)
    if content_type is None:
        raise ImportRefusedError(f"not an accepted type ({', '.join(sorted(ACCEPTED_TYPES))})")
    sha256 = sha256_hex(data)

    # A cheap check first, so a re-import stores nothing.
    async with tenant_session(sessions, PUBLIC_SAMPLES_TENANT_ID) as session, session.begin():
        found = await _existing(session, sha256)
    if found is not None:
        return found

    # Stored before the row, as an upload is: a document never points at a missing file, and
    # the put is idempotent (the key is the content hash).
    key = blob_key(PUBLIC_SAMPLES_TENANT_ID, sha256)
    await store.put(UPLOADS, key, data, content_type)

    async with tenant_session(sessions, PUBLIC_SAMPLES_TENANT_ID) as session, session.begin():
        # Serialises concurrent imports of the same bytes; released at commit or rollback.
        await session.execute(
            select(func.pg_advisory_xact_lock(func.hashtextextended(_LOCK_KEY + sha256, 0)))
        )
        found = await _existing(session, sha256)
        if found is not None:
            return found
        row = (
            await session.execute(
                insert(documents)
                .values(
                    tenant_id=PUBLIC_SAMPLES_TENANT_ID,
                    source=SOURCE,
                    filename=clean_filename(filename),
                    content_type=content_type,
                    size_bytes=len(data),
                    sha256=sha256,
                    object_key=key,
                    source_label=label,
                )
                .returning(documents.c.id, documents.c.generation)
            )
        ).one()
        # Same transaction: the document and its parse job exist together or not at all.
        await enqueue(session, "parse", row.id, row.generation)
    log.info("document imported", extra={"document_id": str(row.id), "dataset": label})
    return Imported(row.id, sha256, row.generation, created=True)


async def document_state(
    sessions: async_sessionmaker[AsyncSession], document_id: UUID
) -> DocumentState | None:
    """Where a public-samples document is in the pipeline; None if there is no such document
    in that tenant (RLS: another tenant's document is invisible, never an error)."""
    async with tenant_session(sessions, PUBLIC_SAMPLES_TENANT_ID) as session:
        row = (
            await session.execute(
                select(
                    documents.c.position,
                    documents.c.stage_status,
                    documents.c.generation,
                    documents.c.is_public_sample,
                ).where(documents.c.id == document_id)
            )
        ).one_or_none()
    if row is None:
        return None
    return DocumentState(row.position, row.stage_status, row.generation, row.is_public_sample)


_RETRY = text(
    "SELECT intake_retry_public_sample(CAST(:document_id AS uuid), CAST(:generation AS integer))"
)


async def retry_dead(sessions: async_sessionmaker[AsyncSession], document_id: UUID) -> str | None:
    """Run a public-samples document's dead stage again, at its current generation: the stage
    enqueued, or None when the document has no dead stage (a `waiting` one resumes by itself)
    or is not in public-samples."""
    async with tenant_session(sessions, PUBLIC_SAMPLES_TENANT_ID) as session, session.begin():
        generation = await session.scalar(
            select(documents.c.generation).where(documents.c.id == document_id)
        )
        if generation is None:
            return None
        stage: str | None = await session.scalar(
            _RETRY, {"document_id": document_id, "generation": generation}
        )
    if stage is not None:
        log.info(
            "stage retried by operator",
            extra={"document_id": str(document_id), "stage": stage, "generation": generation},
        )
    return stage


@dataclass(frozen=True)
class Importer:
    """The importer's database sessions and object store, for one process."""

    sessions: async_sessionmaker[AsyncSession]
    store: BlobStore
    max_bytes: int

    async def import_file(self, data: bytes, filename: str, label: str | None = None) -> Imported:
        return await import_file(
            self.sessions, self.store, data, filename, max_bytes=self.max_bytes, label=label
        )

    async def state(self, document_id: UUID) -> DocumentState | None:
        return await document_state(self.sessions, document_id)

    async def retry(self, document_id: UUID) -> str | None:
        return await retry_dead(self.sessions, document_id)


@asynccontextmanager
async def open_importer(settings: Settings | None = None) -> AsyncIterator[Importer]:
    """Connect as `importer` with its own keys (`load_settings("importer")` by default)."""
    settings = settings or load_settings(SERVICE)
    engine = create_engine(settings.database_url)
    try:
        async with open_s3(settings) as store:
            yield Importer(session_factory(engine), store, settings.upload_max_bytes)
    finally:
        await engine.dispose()


async def _run(paths: list[Path], label: str | None, retry: list[UUID]) -> int:
    failures = 0
    async with open_importer() as importer:
        for document_id in retry:
            stage = await importer.retry(document_id)
            if stage is None:
                print(f"no retry  {document_id}: no dead stage (or not a public sample)")
                failures += 1
            else:
                print(f"retried   {document_id}  {stage}")
        for path in paths:
            try:
                result = await importer.import_file(path.read_bytes(), path.name, label)
            except (OSError, ImportRefusedError) as exc:
                print(f"refused   {path.name}: {exc}")
                failures += 1
                continue
            verb = "imported" if result.created else "exists  "
            print(f"{verb}  {result.document_id}  {result.sha256[:12]}  {path.name}")
    if label:
        print(f"dataset label (stored on new documents): {label}")
    return 1 if failures else 0


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="intake-import", description="Import public dataset files into public-samples."
    )
    parser.add_argument("files", nargs="*", type=Path)
    parser.add_argument("--label", help="the dataset and revision, e.g. cord-v2@<revision>")
    parser.add_argument(
        "--retry",
        action="append",
        default=[],
        type=UUID,
        metavar="DOCUMENT_ID",
        help="run this document's dead stage again (repeatable)",
    )
    args = parser.parse_args()
    if not args.files and not args.retry:
        parser.error("give files to import, or --retry DOCUMENT_ID")
    # A command a person runs: plain lines, through the same redaction as every entry point.
    logs.configure(logging.WARNING, "text")
    # psycopg's async driver needs a selector loop on Windows (as in intake_api.worker).
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    sys.exit(asyncio.run(_run(args.files, args.label, args.retry), loop_factory=loop_factory))


if __name__ == "__main__":
    main()
