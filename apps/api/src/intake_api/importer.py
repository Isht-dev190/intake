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
- One exception: a re-parse (`reparse=True`, CLI `--reparse`) sends bytes that are already there
  back to `received` as a new generation of their document, with its own parse job, so whatever
  parser runs now reads them (follow-up 327: it used to add a document each time). `importer`
  has no UPDATE on documents and the API can't act for `public-samples`, so it calls
  `intake_reparse_public_sample` (migration 0028), which does what
  `POST /documents/{id}/reprocess` from `received` does: raise the generation, close an older
  generation's open review task as `superseded`, cancel older generations' waiting jobs and
  enqueue parse, in one transaction. Older generations' artefacts are kept, never deleted. The
  newest document holding the bytes is the one re-parsed (only documents re-parsed before
  migration 0028 have a second one). Bytes not there yet are imported as usual. The eval's
  parse cache re-parses when a cache miss lands on an image imported before (follow-up 144).
- Public samples are held at `parsed` (follow-up 64): their parse runs, but no extract job is
  queued after it (`documents.hold_at_parsed`, migration 0028; checked in `queue.enqueue` and
  left alone by the sweeper), so an extract worker started in a model mode never calls the
  model on imported CORD documents. `extract=True` (CLI `--extract`) is the opt-in: the flag is
  recorded on the document when it is imported or re-parsed, and its parse then queues
  extract. A plain re-import changes nothing, so a held document is released with
  `--reparse --extract`.
- The dataset label (for example `cord-v2@<revision>`) is stored in `documents.source_label`
  (migration 0016; follow-up 62) and logged. A label that doesn't match `LABEL_PATTERN` refuses
  the import before anything is stored. A re-import and a re-parse keep the first import's
  label.
- A dead stage gets the operator retry the API gives other tenants (`retry_dead`; follow-up
  63): the API can't act for `public-samples` and `importer` can't update documents, so it
  calls `intake_retry_public_sample` (migration 0016), which clears the dead stage and enqueues
  it in one transaction.

CLI: `uv run intake-import [--label cord-v2@<revision>] [--reparse] [--extract] <files...>`, or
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
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from intake_api import logs
from intake_api.blobstore import UPLOADS, BlobStore, BlobStoreError, blob_key, open_s3, sha256_hex
from intake_api.db import create_engine
from intake_api.maintenance import SWEPT_WINDOW_S, is_swept_refusal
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
    # False: these bytes were already imported; nothing new was stored or queued. True: a new
    # document, or (a re-parse) a new generation of the existing one, with its parse job.
    created: bool
    # True: the document stops at `parsed` (no extract job; follow-up 64).
    hold_at_parsed: bool = True
    # True: an existing document was sent back to `received` (a re-parse; follow-up 327).
    reparsed: bool = False


@dataclass(frozen=True)
class DocumentState:
    position: str
    stage_status: str
    generation: int
    is_public_sample: bool
    hold_at_parsed: bool = True


async def _existing(session: AsyncSession, sha256: str, *, newest: bool = False) -> Imported | None:
    """The oldest document holding these bytes (what a plain re-import returns), or the newest
    (what a re-parse sends back: the one the export lists, `export_recorded.newest_per_file`)."""
    order = (
        (documents.c.created_at.desc(), documents.c.id.desc())
        if newest
        else (documents.c.created_at, documents.c.id)
    )
    row = (
        await session.execute(
            select(documents.c.id, documents.c.generation, documents.c.hold_at_parsed)
            .where(documents.c.sha256 == sha256)
            .order_by(*order)
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return None
    return Imported(
        row.id, sha256, row.generation, created=False, hold_at_parsed=row.hold_at_parsed
    )


_REPARSE = text(
    "SELECT intake_reparse_public_sample(CAST(:document_id AS uuid),"
    " CAST(:generation AS integer), CAST(:hold AS boolean))"
)


async def import_file(
    sessions: async_sessionmaker[AsyncSession],
    store: BlobStore,
    data: bytes,
    filename: str,
    *,
    max_bytes: int,
    label: str | None = None,
    reparse: bool = False,
    extract: bool = False,
) -> Imported:
    """Import one file into `public-samples`, or return the document that already holds it.
    With `reparse`, a document that holds the bytes goes back to `received` at a new generation
    with a new parse job. Without `extract`, a new or re-parsed document stops at `parsed`."""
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
    if not reparse:
        async with tenant_session(sessions, PUBLIC_SAMPLES_TENANT_ID) as session, session.begin():
            found = await _existing(session, sha256)
        if found is not None:
            return found

    # Stored before the row, as an upload is: a document never points at a missing file, and
    # the put is idempotent (the key is the content hash).
    key = blob_key(PUBLIC_SAMPLES_TENANT_ID, sha256)
    await store.put(UPLOADS, key, data, content_type)
    hold = not extract

    async with tenant_session(sessions, PUBLIC_SAMPLES_TENANT_ID) as session, session.begin():
        # Serialises concurrent imports of the same bytes; released at commit or rollback.
        await session.execute(
            select(func.pg_advisory_xact_lock(func.hashtextextended(_LOCK_KEY + sha256, 0)))
        )
        found = await _existing(session, sha256, newest=reparse)
        if found is not None and not reparse:
            return found
        if found is not None:
            result = await _reparse(session, found, hold)
            log.info(
                "document sent back for a re-parse",
                extra={
                    "document_id": str(found.document_id),
                    "generation": result.generation,
                    "dataset": label,
                },
            )
            return result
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
                    hold_at_parsed=hold,
                )
                .returning(documents.c.id, documents.c.generation)
            )
        ).one()
        # Same transaction: the document and its parse job exist together or not at all.
        await enqueue(session, "parse", row.id, row.generation)
    log.info(
        "document imported",
        extra={"document_id": str(row.id), "dataset": label, "hold_at_parsed": hold},
    )
    return Imported(row.id, sha256, row.generation, created=True, hold_at_parsed=hold)


async def _reparse(session: AsyncSession, found: Imported, hold: bool) -> Imported:
    """Send `found` back to `received` at a new generation, with its parse job, in the caller's
    transaction (which holds the hash's advisory lock)."""
    generation: int | None = await session.scalar(
        _REPARSE, {"document_id": found.document_id, "generation": found.generation, "hold": hold}
    )
    if generation is None:
        # Only another import changes a generation, and it waits on the same lock.
        raise RuntimeError(f"document {found.document_id} changed generation during a re-parse")
    return Imported(
        found.document_id, found.sha256, generation, True, hold_at_parsed=hold, reparsed=True
    )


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
                    documents.c.hold_at_parsed,
                ).where(documents.c.id == document_id)
            )
        ).one_or_none()
    if row is None:
        return None
    return DocumentState(
        row.position, row.stage_status, row.generation, row.is_public_sample, row.hold_at_parsed
    )


_RETRY = text(
    "SELECT intake_retry_public_sample(CAST(:document_id AS uuid), CAST(:generation AS integer))"
)


async def retry_dead(sessions: async_sessionmaker[AsyncSession], document_id: UUID) -> str | None:
    """Run a public-samples document's dead stage again, at its current generation: the stage
    enqueued, or None when the document has no dead stage (a `waiting` one resumes by itself),
    is held at `parsed` and dead at extract (migration 0029), or is not in public-samples
    (`no_retry_reason` says which)."""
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


def no_retry_reason(state: DocumentState | None) -> str:
    """Why `retry_dead` retried nothing, from the document's state read after it (follow-up
    470): not a public sample; held at `parsed` and dead at extract (migration 0029 leaves such a
    document dead: the way on is a re-parse with extraction); or no dead stage."""
    if state is None or not state.is_public_sample:
        return "not a public-samples document"
    if state.stage_status != "dead":
        return f"no dead stage (at {state.position}, {state.stage_status})"
    if state.position == "parsed" and state.hold_at_parsed:
        return (
            "dead at extract and held at parsed (a public sample stops at parsed, so its"
            " extract is not retried): to extract it, intake-import --reparse --extract <file>"
        )
    return f"dead at {state.position}, but its retry was refused (it changed meanwhile?)"


@dataclass(frozen=True)
class Importer:
    """The importer's database sessions and object store, for one process."""

    sessions: async_sessionmaker[AsyncSession]
    store: BlobStore
    max_bytes: int

    async def import_file(
        self,
        data: bytes,
        filename: str,
        label: str | None = None,
        *,
        reparse: bool = False,
        extract: bool = False,
    ) -> Imported:
        return await import_file(
            self.sessions,
            self.store,
            data,
            filename,
            max_bytes=self.max_bytes,
            label=label,
            reparse=reparse,
            extract=extract,
        )

    async def reparse_file(
        self, data: bytes, filename: str, label: str | None = None, *, extract: bool = False
    ) -> Imported:
        """A new parse of these bytes: the document that holds them goes back to `received` at a
        new generation (a new document only if they were never imported)."""
        return await self.import_file(data, filename, label, reparse=True, extract=extract)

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


def _db_failure(exc: DBAPIError) -> str:
    if is_swept_refusal(exc):
        return (
            "the orphan sweep removed this file's stored copy moments ago;"
            f" import it again in {SWEPT_WINDOW_S} s"
        )
    return f"database: {type(exc.orig).__name__}"


async def _run(
    paths: list[Path], label: str | None, retry: list[UUID], reparse: bool, extract: bool = False
) -> int:
    failures = 0
    async with open_importer() as importer:
        for document_id in retry:
            stage = await importer.retry(document_id)
            if stage is None:
                reason = no_retry_reason(await importer.state(document_id))
                print(f"no retry  {document_id}: {reason}")
                failures += 1
            else:
                print(f"retried   {document_id}  {stage}")
        for path in paths:
            try:
                result = await importer.import_file(
                    path.read_bytes(), path.name, label, reparse=reparse, extract=extract
                )
            except (OSError, ImportRefusedError) as exc:
                print(f"refused   {path.name}: {exc}")
                failures += 1
                continue
            except DBAPIError as exc:
                # One file's refusal (the orphan sweep's guard, a lost connection) fails that
                # file, not the batch; the class name only, never the statement or its values.
                print(f"failed    {path.name}: {_db_failure(exc)}")
                failures += 1
                continue
            except BlobStoreError as exc:
                print(f"failed    {path.name}: object store: {type(exc).__name__}")
                failures += 1
                continue
            verb = ("reparsed" if result.reparsed else "imported") if result.created else "exists  "
            # The document's setting: held, or extract follows its parse (`--extract`).
            held = "  held at parsed" if result.hold_at_parsed else "  not held"
            print(f"{verb}  {result.document_id}  {result.sha256[:12]}  {path.name}{held}")
            if extract and not result.created and result.hold_at_parsed:
                print(f"          {path.name}: already imported and held; --reparse --extract")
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
    parser.add_argument(
        "--reparse",
        action="store_true",
        help="parse the files again even if their bytes are there, so the parser running now"
        " reads them: their document goes back to received at a new generation",
    )
    parser.add_argument(
        "--extract",
        action="store_true",
        help="queue extract after parse for the new or re-parsed documents (a model call each"
        " when the extract worker runs in a model mode); without it they stop at parsed",
    )
    args = parser.parse_args()
    if args.reparse and not args.files:
        parser.error("--reparse needs files")
    if args.extract and not args.files:
        parser.error("--extract needs files")
    if not args.files and not args.retry:
        parser.error("give files to import, or --retry DOCUMENT_ID")
    # A command a person runs: plain lines, through the same redaction as every entry point.
    logs.configure(logging.WARNING, "text")
    # psycopg's async driver needs a selector loop on Windows (as in intake_api.worker).
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    sys.exit(
        asyncio.run(
            _run(args.files, args.label, args.retry, args.reparse, args.extract),
            loop_factory=loop_factory,
        )
    )


if __name__ == "__main__":
    main()
